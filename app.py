import csv
import datetime
import io
import logging
import math
import pytz
import sqlite3
import os
from flask import Flask, jsonify, render_template, request, Response

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, 'data')
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, 'data.db')
MAX_IMPORT_SIZE = 10 * 1024 * 1024
LOCAL_ZONE = pytz.timezone('Asia/Shanghai')
DEFAULT_DEVICE_LOCATION = '客厅'
MAX_DEVICE_LOCATION_LENGTH = 20

app = Flask(__name__)


@app.route('/favicon.ico')
def favicon():
    return app.send_static_file('favicon.ico')


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA busy_timeout=5000')
    conn.row_factory = sqlite3.Row
    return conn


def get_latest_reading():
    """获取最新的传感器读数"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM m1 ORDER BY id DESC LIMIT 1')
    row = cursor.fetchone()
    conn.close()
    return row


def get_config_value(key, default=None):
    """读取 config 表中的一项配置"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT value FROM config WHERE key = ?', (key,))
    row = cursor.fetchone()
    conn.close()
    return row['value'] if row else default


def set_config_value(key, value):
    """写入 config 表中的一项配置"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        'INSERT OR REPLACE INTO config(key, value) VALUES(?, ?)',
        (key, str(value))
    )
    conn.commit()
    conn.close()


def get_current_brightness():
    """获取当前亮度设置"""
    value = get_config_value('brightness', '50')
    return int(value)


def is_brightness_auto():
    """是否处于自动亮度模式"""
    return get_config_value('brightness_auto', '0') == '1'


def get_retention_days():
    """获取数据保留天数"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM config WHERE key = 'retention_days'")
    row = cursor.fetchone()
    conn.close()
    return int(row['value']) if row else 7


def get_device_location():
    """获取设备位置名称"""
    value = get_config_value('device_location', DEFAULT_DEVICE_LOCATION)
    value = (value or '').strip()
    return value or DEFAULT_DEVICE_LOCATION


def file_size(path):
    """返回文件大小，文件不存在时返回 0"""
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


@app.route('/settings')
def settings():
    return render_template('settings.html')


@app.route('/')
def index():
    row = get_latest_reading()
    location = get_device_location()
    if row is None:
        return render_template('index.html',
            info_time='--',
            info_humidity='--',
            info_temperature='--',
            info_pm25='--',
            info_hcho='--',
            info_brightness=50,
            info_brightness_auto=False,
            info_location=location)

    return render_template('index.html',
        info_time=timestamp2string(row['time']),
        info_humidity=row['humidity'],
        info_temperature=row['temperature'],
        info_pm25=row['pm25'],
        info_hcho=row['hcho'],
        info_brightness=get_current_brightness(),
        info_brightness_auto=is_brightness_auto(),
        info_location=location)


@app.route('/getdata')
def getdata():
    row = get_latest_reading()
    if row is None:
        return jsonify(
            info_time='--',
            info_humidity='--',
            info_temperature='--',
            info_pm25='--',
            info_hcho='--',
            success=False
        )

    return jsonify(
        info_time=timestamp2string(row['time']),
        info_humidity=str(row['humidity']),
        info_temperature=str(row['temperature']),
        info_pm25=str(row['pm25']),
        info_hcho=str(row['hcho']),
        success=True
    )


@app.route('/api/history')
def api_history():
    """获取历史数据
    参数: hours - 查询最近N小时的数据, 默认24
    """
    try:
        hours = request.args.get('hours', 24, type=int)
    except (ValueError, TypeError):
        hours = 24
    if hours < 1:
        hours = 24
    # 限制最大查询范围,防止异常大值触发全表聚合
    if hours > 720:
        hours = 720

    now = int(datetime.datetime.now().timestamp())
    since = now - (hours * 3600)

    # 降采样：按时间范围选择聚合桶大小，避免一次返回过多数据
    if hours <= 6:
        bucket = 60      # 1~6小时: 1分钟/点，最多360点
    elif hours <= 24:
        bucket = 300     # 24小时: 5分钟/点，约288点
    elif hours <= 72:
        bucket = 300     # 3天: 5分钟/点，约864点
    else:
        bucket = 1200    # 7天: 20分钟/点，约504点

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        '''SELECT (time / ?) * ? AS bucket_time,
                  AVG(humidity) AS humidity,
                  AVG(temperature) AS temperature,
                  AVG(pm25) AS pm25,
                  AVG(hcho) AS hcho
           FROM m1
           WHERE time >= ?
           GROUP BY bucket_time
           ORDER BY bucket_time ASC''',
        (bucket, bucket, since)
    )
    rows = cursor.fetchall()
    conn.close()

    data = []
    for row in rows:
        data.append({
            'time': row['bucket_time'],
            'time_str': timestamp2string(row['bucket_time']),
            'humidity': round(row['humidity'], 1),
            'temperature': round(row['temperature'], 1),
            'pm25': round(row['pm25'], 1),
            'hcho': round(row['hcho'], 2),
        })

    return jsonify(success=True, count=len(data), data=data)


@app.route('/api/brightness', methods=['GET'])
def api_brightness_get():
    """获取当前亮度和自动模式状态"""
    return jsonify(success=True,
                   brightness=get_current_brightness(),
                   auto=is_brightness_auto())


@app.route('/api/brightness', methods=['POST'])
def api_brightness_post():
    """设置亮度
    请求体: {"value": 50} 或 {"value": "auto"}
    固定档位: 0 (关), 25 (暗), 50 (标准); 选择固定档位即退出自动模式
    "auto": 启用自动模式(北京时间 21:00 切暗, 06:00 切标准)
    """
    data = request.get_json(force=True)
    value = data.get('value', 50)

    if value == 'auto':
        set_config_value('brightness_auto', '1')
        return jsonify(success=True, auto=True, brightness=get_current_brightness())

    if value not in (0, 25, 50):
        return jsonify(success=False, error='Invalid brightness value. Must be 0, 25, 50, or "auto".'), 400

    # 选择固定档位:写入亮度并关闭自动模式
    set_config_value('brightness', value)
    set_config_value('brightness_auto', '0')

    return jsonify(success=True, auto=False, brightness=value)


@app.route('/api/config', methods=['GET'])
def api_config_get():
    """获取系统配置"""
    brightness = get_current_brightness()
    retention_days = get_retention_days()
    return jsonify(
        success=True,
        brightness=brightness,
        retention_days=retention_days,
        device_location=get_device_location(),
    )


@app.route('/api/config', methods=['POST'])
def api_config_post():
    """更新系统配置
    请求体: {"retention_days": 7, "device_location": "客厅"}
    """
    data = request.get_json(force=True)
    updates = []

    if 'retention_days' in data:
        days = data['retention_days']
        if not isinstance(days, int) or days < 1 or days > 365:
            return jsonify(success=False, error='retention_days must be an integer between 1 and 365.'), 400
        updates.append(('retention_days', str(days)))

    if 'brightness' in data:
        value = data['brightness']
        if value not in (0, 25, 50):
            return jsonify(success=False, error='brightness must be 0, 25, or 50.'), 400
        updates.append(('brightness', str(value)))

    if 'device_location' in data:
        location = data['device_location']
        if not isinstance(location, str):
            return jsonify(success=False, error='device_location must be a string.'), 400
        location = location.strip()
        if not location or len(location) > MAX_DEVICE_LOCATION_LENGTH:
            return jsonify(
                success=False,
                error=f'device_location must be 1-{MAX_DEVICE_LOCATION_LENGTH} characters.'
            ), 400
        updates.append(('device_location', location))

    if not updates:
        return jsonify(success=False, error='No valid config keys provided.'), 400

    conn = get_db()
    cursor = conn.cursor()
    for key, value in updates:
        cursor.execute(
            "INSERT OR REPLACE INTO config(key, value) VALUES(?, ?)",
            (key, value)
        )
    conn.commit()
    conn.close()

    return jsonify(success=True)


@app.route('/api/health')
def api_health():
    """健康检查端点"""
    try:
        conn = get_db()
        conn.execute('SELECT 1')
        conn.close()
        return jsonify(status='healthy', database='ok')
    except Exception as e:
        return jsonify(status='unhealthy', error=str(e)), 500


@app.route('/api/database/info')
def api_database_info():
    """获取数据库信息"""
    try:
        conn = get_db()
        try:
            cursor = conn.cursor()
            record_count = cursor.execute('SELECT COUNT(*) FROM m1').fetchone()[0]
            config_count = cursor.execute('SELECT COUNT(*) FROM config').fetchone()[0]
            time_range = cursor.execute(
                'SELECT MIN(time) AS earliest, MAX(time) AS latest FROM m1'
            ).fetchone()
            retention_row = cursor.execute(
                "SELECT value FROM config WHERE key = 'retention_days'"
            ).fetchone()
        finally:
            conn.close()
    except Exception as e:
        return jsonify(success=False, error=str(e)), 500

    earliest = time_range['earliest'] if time_range else None
    latest = time_range['latest'] if time_range else None
    retention_days = int(retention_row['value']) if retention_row else 7
    db_size = file_size(DB_PATH)
    wal_size = file_size(DB_PATH + '-wal')

    return jsonify(
        success=True,
        db_path=DB_PATH,
        db_size=db_size,
        wal_size=wal_size,
        total_size=db_size + wal_size,
        record_count=record_count,
        config_count=config_count,
        earliest_time=earliest,
        earliest_time_str=timestamp2string(earliest) if earliest is not None else None,
        latest_time=latest,
        latest_time_str=timestamp2string(latest) if latest is not None else None,
        retention_days=retention_days,
    )


@app.route('/api/database/clear', methods=['POST'])
def api_database_clear():
    """清空 m1 历史数据并回收磁盘空间，保留 config 表配置"""
    try:
        conn = get_db()
        try:
            cursor = conn.cursor()
            cursor.execute('DELETE FROM m1')
            deleted = cursor.rowcount
            conn.commit()
            conn.execute('VACUUM')
        finally:
            conn.close()
    except Exception as e:
        return jsonify(success=False, error=str(e)), 500
    return jsonify(success=True, deleted=deleted)


@app.route('/api/database/export')
def api_database_export():
    """导出 m1 历史数据为 CSV 备份"""
    try:
        conn = get_db()
        try:
            rows = conn.execute(
                'SELECT time, humidity, temperature, pm25, hcho FROM m1 ORDER BY time ASC, id ASC'
            ).fetchall()
        finally:
            conn.close()

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(['time', 'datetime', 'humidity', 'temperature', 'pm25', 'hcho'])
        for row in rows:
            timestamp = row['time']
            writer.writerow([
                timestamp,
                timestamp2string(timestamp) if timestamp is not None else '',
                row['humidity'],
                row['temperature'],
                row['pm25'],
                row['hcho'],
            ])

        filename = datetime.datetime.now(LOCAL_ZONE).strftime('m1_backup_%Y%m%d_%H%M%S.csv')
        response = Response('\ufeff' + output.getvalue(), content_type='text/csv; charset=utf-8')
        response.headers['Content-Disposition'] = f'attachment; filename={filename}'
        response.headers['Cache-Control'] = 'no-store'
        return response
    except Exception as e:
        return jsonify(success=False, error=str(e)), 500


def parse_import_row(row):
    """解析并校验单行导入数据，返回 (time, humidity, temperature, pm25, hcho)"""
    def parse_measurement(name):
        value = row.get(name, '')
        if value == '':
            raise ValueError(f'{name} 为空')
        try:
            number = float(value)
        except ValueError:
            raise ValueError(f'{name} 不是有效数字')
        if not math.isfinite(number):
            raise ValueError(f'{name} 不是有限数值')
        return number

    time_value = row.get('time', '')
    if time_value:
        try:
            time_float = float(time_value)
        except ValueError:
            raise ValueError('time 不是有效时间戳')
        if not math.isfinite(time_float) or time_float <= 0:
            raise ValueError('time 必须为正数时间戳')
        timestamp = int(time_float)
    else:
        datetime_value = row.get('datetime', '')
        if not datetime_value:
            raise ValueError('缺少 time 或 datetime')
        try:
            dt = datetime.datetime.strptime(datetime_value, '%Y-%m-%d %H:%M:%S')
        except ValueError:
            raise ValueError('datetime 格式应为 YYYY-MM-DD HH:MM:SS')
        timestamp = int(LOCAL_ZONE.localize(dt).timestamp())

    return (
        timestamp,
        parse_measurement('humidity'),
        parse_measurement('temperature'),
        parse_measurement('pm25'),
        parse_measurement('hcho'),
    )


@app.route('/api/database/import', methods=['POST'])
def api_database_import():
    """导入 CSV 备份：整批校验，按时间戳去重后增量写入"""
    uploaded = request.files.get('file')
    if uploaded is None:
        return jsonify(success=False, error='请选择要导入的 CSV 文件。'), 400

    raw = uploaded.read(MAX_IMPORT_SIZE + 1)
    if len(raw) > MAX_IMPORT_SIZE:
        return jsonify(success=False, error='CSV 文件不能超过 10 MB。'), 400
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return jsonify(success=False, error='请使用 UTF-8 编码的 CSV 文件。'), 400

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return jsonify(success=False, error='CSV 文件为空或缺少表头。'), 400

    normalized_fields = {}
    for field in reader.fieldnames:
        if field is not None:
            normalized_fields[field.strip().lower()] = field
    missing = [
        field for field in ('humidity', 'temperature', 'pm25', 'hcho')
        if field not in normalized_fields
    ]
    if 'time' not in normalized_fields and 'datetime' not in normalized_fields:
        missing.append('time 或 datetime')
    if missing:
        return jsonify(success=False, error='CSV 缺少必需列: ' + ', '.join(missing)), 400

    records = []
    errors = []
    for line_no, raw_row in enumerate(reader, start=2):
        row = {}
        for field in reader.fieldnames:
            if field is None:
                continue
            key = field.strip().lower()
            value = raw_row.get(field)
            row[key] = value.strip() if isinstance(value, str) else ''
        if not any(row.values()):
            continue
        try:
            records.append(parse_import_row(row))
        except (ValueError, OverflowError) as e:
            if len(errors) < 5:
                errors.append(f'第 {line_no} 行: {e}')

    if errors:
        message = 'CSV 数据校验失败: ' + '；'.join(errors)
        if len(errors) == 5:
            message += '（仅显示前 5 条错误）'
        return jsonify(success=False, error=message), 400
    if not records:
        return jsonify(success=False, error='CSV 中没有可导入的数据。'), 400

    try:
        conn = get_db()
        try:
            cursor = conn.cursor()
            existing = {r[0] for r in cursor.execute('SELECT time FROM m1').fetchall()}
            new_rows = []
            skipped = 0
            for record in records:
                timestamp = record[0]
                if timestamp in existing:
                    skipped += 1
                    continue
                existing.add(timestamp)
                new_rows.append(record)
            if new_rows:
                cursor.executemany(
                    'INSERT INTO m1(time, humidity, temperature, pm25, hcho) VALUES (?, ?, ?, ?, ?)',
                    new_rows
                )
                conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    except Exception as e:
        return jsonify(success=False, error=f'导入失败: {e}'), 500

    return jsonify(success=True, total=len(records), inserted=len(new_rows), skipped=skipped)


def timestamp2string(timestamp):
    d = datetime.datetime.fromtimestamp(timestamp, LOCAL_ZONE)
    return d.strftime("%Y-%m-%d %H:%M:%S")


if __name__ == '__main__':
    # 前端每5秒轮询 /getdata, 关闭 werkzeug 每请求访问日志, 防止容器 stdout 日志无限增长
    logging.getLogger('werkzeug').setLevel(logging.WARNING)
    app.run(debug=False, host='0.0.0.0', port=5000)