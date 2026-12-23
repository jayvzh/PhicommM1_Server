import socket
import threading
import time
import sys
import json
import re
import sqlite3
import datetime
import logging
from logging.handlers import RotatingFileHandler
import os

# SQLite数据库文件路径
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, 'data')
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, 'data.db')
# 是否写入到SQLite数据库,True写入,False不写入
isSql = True
# 每隔多少秒与设备交互一次(心跳/接收数据),用于维持长连接
time_sleep = 5
# 每隔多少秒写入一条数据到SQLite(存储降频,展示层1分钟精度足够)
store_interval = 60
# 数据保留天数(默认7天)
DEFAULT_RETENTION_DAYS = 7

# 全局亮度状态(0=关, 25=暗, 50=标准)
_brightness = 50
# 自动亮度开关:开启后按北京时间 21:00 切暗(25)、06:00 切标准(50)
_brightness_auto = False
_brightness_lock = threading.Lock()

# 自动模式的切换时间(北京时间,24小时制)
AUTO_NIGHT_HOUR = 21   # 21:00 -> 暗
AUTO_DAY_HOUR = 6      # 06:00 -> 标准
AUTO_NIGHT_VALUE = 25
AUTO_DAY_VALUE = 50


def get_db():
    """获取数据库连接,启用WAL模式以支持并发读写"""
    conn = sqlite3.connect(DB_PATH)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA busy_timeout=5000')
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    """初始化数据库,创建所需表结构"""
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS m1(
            id integer primary key autoincrement,
            time integer,
            humidity real,
            temperature real,
            pm25 real,
            hcho real
        )
    ''')

    # 历史查询(WHERE time >= ?)与定时清理(WHERE time < ?)都按 time 过滤,加索引避免全表扫描
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_m1_time ON m1(time)')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS config(
            key TEXT PRIMARY KEY,
            value TEXT
        )
    ''')

    # 设置默认配置
    defaults = {
        'brightness': '50',
        'brightness_auto': '0',
        'retention_days': str(DEFAULT_RETENTION_DAYS),
        'device_location': '客厅',
    }
    for key, value in defaults.items():
        cursor.execute('SELECT COUNT(*) FROM config WHERE key = ?', (key,))
        if cursor.fetchone()[0] == 0:
            cursor.execute('INSERT INTO config(key, value) VALUES(?, ?)', (key, value))

    conn.commit()
    conn.close()
    _log('Database initialized successfully.', 0)


def load_brightness():
    """从数据库加载当前亮度设置和自动模式开关"""
    global _brightness, _brightness_auto
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT key, value FROM config WHERE key IN ('brightness', 'brightness_auto')")
        rows = {r['key']: r['value'] for r in cursor.fetchall()}
        conn.close()
        with _brightness_lock:
            if 'brightness' in rows:
                _brightness = int(rows['brightness'])
            _brightness_auto = rows.get('brightness_auto', '0') == '1'
    except Exception as e:
        _log(f'Failed to load brightness: {e}', 2)


def get_brightness():
    """获取当前亮度值"""
    with _brightness_lock:
        return _brightness


def is_brightness_auto():
    """是否处于自动亮度模式"""
    with _brightness_lock:
        return _brightness_auto


def auto_brightness_target():
    """根据北京时间计算自动模式下应有的亮度
    21:00(含) 至次日 06:00 前为夜间 -> 暗(25),其余时段 -> 标准(50)
    """
    hour = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).hour
    if AUTO_NIGHT_HOUR <= hour or hour < AUTO_DAY_HOUR:
        return AUTO_NIGHT_VALUE
    return AUTO_DAY_VALUE


def set_db_config(key, value):
    """更新 config 表中的一项配置"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'INSERT OR REPLACE INTO config(key, value) VALUES(?, ?)',
        (key, str(value))
    )
    conn.commit()
    conn.close()


def auto_brightness_scheduler():
    """自动亮度定时线程:每30秒检查一次,到点(或启动时)把亮度写入数据库"""
    _log('Auto brightness scheduler started (21:00 -> dim, 06:00 -> standard, Beijing time).', 3)
    while True:
        try:
            load_brightness()
            if is_brightness_auto():
                target = auto_brightness_target()
                if get_brightness() != target:
                    set_db_config('brightness', target)
                    _log(f'Auto brightness: set to {target}', 0)
        except Exception as e:
            _log(f'Auto brightness scheduler error: {e}', 2)
        time.sleep(30)


def cleanup_old_data():
    """清理过期的历史数据"""
    try:
        conn = get_db()
        cursor = conn.cursor()

        cursor.execute("SELECT value FROM config WHERE key = 'retention_days'")
        row = cursor.fetchone()
        days = int(row['value']) if row else DEFAULT_RETENTION_DAYS

        cutoff_time = int(time.time()) - (days * 86400)
        cursor.execute('DELETE FROM m1 WHERE time < ?', (cutoff_time,))
        deleted = cursor.rowcount
        conn.commit()
        conn.close()

        if deleted > 0:
            _log(f'Cleaned up {deleted} old records (older than {days} days).', 0)
    except Exception as e:
        _log(f'Failed to cleanup old data: {e}', 2)


def migrate_to_minute_data():
    """将旧版5秒级高频数据按分钟去重,每个分钟桶只保留最早一条
    幂等:60秒级新数据各自独占一个分钟桶,再次执行不会误删
    """
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute('SELECT COUNT(*) FROM m1')
        total = cursor.fetchone()[0]
        if total == 0:
            conn.close()
            return
        cursor.execute('''
            DELETE FROM m1
            WHERE id NOT IN (
                SELECT MIN(id) FROM m1 GROUP BY (time / 60) * 60
            )
        ''')
        deleted = cursor.rowcount
        conn.commit()
        conn.close()

        if deleted > 0:
            _log(f'Migrated old data: removed {deleted} high-frequency records, kept {total - deleted} (one per minute).', 0)
            # 回收删除后的磁盘空间
            conn = get_db()
            conn.execute('VACUUM')
            conn.close()
    except Exception as e:
        _log(f'Failed to migrate old data: {e}', 2)


def cleanup_scheduler():
    """定时清理线程,每小时执行一次"""
    _log('Cleanup scheduler started (runs every hour).', 3)
    while True:
        time.sleep(3600)
        cleanup_old_data()


# 心跳包(type=5),与参考实现 EasyPhicommM1 一致,用于维持设备长连接
HEARTBEAT_MSG = b'\xaaO\x01%F\x119\x8f\x0b\x00\x00\x00\x00\x00\x00\x00\x00\xb0\xf8\x93\x11dR\x007\x00\x00\x02{"type":5,"status":1}\xff#END#'


def build_brightness_msg(brightness):
    """构建亮度控制消息(type=2)
    亮度值: 0=关, 25=暗, 50=标准
    """
    return (
        b'\xaaO\x01\xf2E\x119\x8f\x0b\x00\x00\x00\x00\x00\x00\x00\x00\xb0\xf8\x93\x11T/\x007\x00\x00\x02'
        + f'{{"brightness":"{brightness}","type":2}}'.encode()
        + b'\xff#END#'
    )


# 并发客户端连接上限,防止连接风暴(设备异常重连/端口扫描)拖垮进程
MAX_CLIENTS = 16
_client_slots = threading.BoundedSemaphore(MAX_CLIENTS)


def socket_service():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(('0.0.0.0', 9000))
        s.listen(10)
    except socket.error as msg:
        _log(f'Socket bind failed: {msg}', 2)
        sys.exit(1)
    _log('Waiting connection on port 9000...', 0)

    while True:
        try:
            conn, addr = s.accept()
        except Exception as e:
            # 必须退避,否则异常时(如 fd 耗尽)此循环会全速自旋疯狂写日志
            _log(f'Accept error: {e}', 2)
            time.sleep(1)
            continue

        if not _client_slots.acquire(blocking=False):
            _log(f'Too many clients (max {MAX_CLIENTS}), rejecting {addr}', 1)
            try:
                conn.close()
            except Exception:
                pass
            continue

        _log(f'New connection from {addr}', 0)
        t = threading.Thread(target=handle_client, args=(conn, addr), daemon=True)
        t.start()


def handle_client(conn, addr):
    """处理单个M1设备连接"""
    _log(f'Client thread started for {addr}', 3)
    # 设置socket超时,防止设备断开不发送FIN包时recv永久阻塞
    conn.settimeout(time_sleep * 2)
    # last_brightness 记录最近一次已下发的亮度,None 表示连接后尚未同步过
    last_brightness = None
    # last_store_ts 上次入库时间戳,按 store_interval 节流入库(每连接独立)
    last_store_ts = 0
    try:
        while True:
            # 心跳包:维持长连接,与参考实现一致
            conn.sendall(HEARTBEAT_MSG)

            # 每轮从数据库刷新亮度,网页修改后最长 time_sleep 秒内同步到设备
            load_brightness()
            brightness = get_brightness()

            # 亮度变化时(或连接后首次)下发亮度控制包
            if brightness != last_brightness:
                conn.sendall(build_brightness_msg(brightness))
                last_brightness = brightness
                _log(f'Brightness set to {brightness} for {addr}', 0)

            try:
                data = conn.recv(1024)
            except socket.timeout:
                _log(f'Client {addr} recv timeout', 1)
                break
            except ConnectionResetError:
                _log(f'Client {addr} connection reset', 1)
                break

            if not data:
                _log(f'Client {addr} disconnected', 1)
                break

            jsonData = parseJsonData(data)
            _log(f'Get M1 data: {jsonData}', 3)

            if jsonData is not None:
                try:
                    info_Humidity = cut(float(jsonData['humidity']), 1)
                    info_Temperature = cut(float(jsonData['temperature']), 1)
                    info_PM25 = jsonData['value']
                    info_HCHO = cut(float(jsonData['hcho']) / 1000, 2)
                except (KeyError, ValueError, TypeError):
                    # 字段缺失或非法不入库,防止垃圾连接污染数据库
                    _log(f'Invalid data from {addr}, skipped: {jsonData}', 1)
                else:
                    if isSql:
                        now_ts = timestamp2()
                        # 距上次入库不足 store_interval 秒则跳过,只保留最新数据
                        if now_ts - last_store_ts >= store_interval:
                            last_store_ts = now_ts
                            sqlite_insert(now_ts, info_Humidity, info_Temperature, info_PM25, info_HCHO)

            time.sleep(time_sleep)
    except Exception as e:
        _log(f'Client {addr} error: {e}', 2)
    finally:
        _client_slots.release()
        try:
            conn.close()
        except Exception:
            pass
        _log(f'Client {addr} disconnected.', 0)


def sqlite_insert(timestamp, humidity, temperature, pm25, hcho):
    """插入一条传感器数据"""
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute(
            'INSERT INTO m1(time, humidity, temperature, pm25, hcho) VALUES (?, ?, ?, ?, ?)',
            (timestamp, humidity, temperature, pm25, hcho)
        )
        conn.commit()
        conn.close()
    except Exception as e:
        _log(f'SQLite insert failed: {e}', 2)


def parseJsonData(data):
    pattern = r"(\{.*?\})"
    jsonStr = re.findall(pattern, str(data), re.M)
    if len(jsonStr) > 0:
        return json.loads(jsonStr[-1])
    return None


def timestamp2():
    return int(time.time())


def timestamp2string(timeStamp):
    d = datetime.datetime.fromtimestamp(timeStamp)
    return d.strftime("%Y-%m-%d %H:%M:%S")


def cut(num, c):
    str_num = str(num)
    return str(str_num[:str_num.index('.') + 1 + c])


# ---------- 日志配置 ----------
#   LOG_LEVEL: 日志级别(DEBUG/INFO/WARNING/ERROR), 默认 INFO(高频报文日志为 DEBUG, 默认不输出)
#   单个日志文件上限 5MB, 最多保留 3 个历史文件, 硬上限约 20MB, 不会撑爆磁盘
LOG_LEVEL = os.environ.get('LOG_LEVEL', 'INFO').upper()
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3

logger = logging.getLogger('PhicommM1 Server')
logger.setLevel(logging.DEBUG)
_log_formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s : %(message)s')

_ls = logging.StreamHandler()
_ls.setLevel(getattr(logging, LOG_LEVEL, logging.INFO))
_ls.setFormatter(_log_formatter)
logger.addHandler(_ls)

_logdir = os.path.join(BASE_DIR, 'logs')
os.makedirs(_logdir, exist_ok=True)
_lf = RotatingFileHandler(
    filename=os.path.join(_logdir, 'm1-server.log'),
    maxBytes=LOG_MAX_BYTES,
    backupCount=LOG_BACKUP_COUNT,
    encoding='utf8',
)
_lf.setLevel(getattr(logging, LOG_LEVEL, logging.INFO))
_lf.setFormatter(_log_formatter)
logger.addHandler(_lf)


def _log(str, level):
    if level == 0:
        logger.info(str)
    elif level == 1:
        logger.warning(str)
    elif level == 2:
        logger.error(str)
    elif level == 3:
        logger.debug(str)


if __name__ == '__main__':
    _log('Starting Phicomm M1 Server...', 0)
    init_db()
    migrate_to_minute_data()
    load_brightness()

    # 启动数据清理后台线程
    cleanup_thread = threading.Thread(target=cleanup_scheduler, daemon=True)
    cleanup_thread.start()

    # 启动自动亮度调度线程
    auto_thread = threading.Thread(target=auto_brightness_scheduler, daemon=True)
    auto_thread.start()

    socket_service()