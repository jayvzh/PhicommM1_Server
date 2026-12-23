# Phicomm 悟空 M1 私有服务器

替代已停运的官方服务器，支持数据采集、历史记录、图表展示和亮度控制。

## 功能特性

- 📡 **数据采集**：TCP 服务监听 M1 设备实时数据（温度、湿度、PM2.5、甲醛）
- 💾 **历史记录**：SQLite 持久化存储，自动清理过期数据
- 📊 **图表展示**：支持温度、湿度、PM2.5、甲醛多指标切换，时间范围可选（1h/6h/24h/7d）
- 💡 **亮度控制**：支持设备屏幕亮度调节（关/暗/标准三档）
- 🐳 **多种部署**：支持飞牛 fnOS 应用中心（FPK）与 Docker Compose 一键部署

## 架构

```
M1 设备 --TCP:9000--> PhicommM1Server.py --> SQLite (data/data.db)
                                              |
Flask 前端 (端口5000) <------ app.py ----------+
```

## 快速开始

### 方式一：飞牛 fnOS（FPK 安装包）

仓库已包含 fnOS 打包工程（`packaging/fnos/`），构建产物位于 `dist/fpk/fn-phicomm-m1-<版本>-fnos-all.fpk`。

1. 确认 NAS 的 **TCP 9000** 端口未被占用，并在飞牛防火墙或路由器中放行；该端口固定用于 M1 设备连接，无法修改。
2. 打开飞牛「应用中心 → 手动安装」，选择 `.fpk` 安装包，按向导设置：
   - **Web 访问端口**：默认 `5000`，如被占用可改为其他端口（不能填 9000）
   - **时区**：默认 `Asia/Shanghai`
3. 安装完成后，在路由器自定义 Hosts/DNS 中把 `aircat.phicomm.com` 指向本 NAS 的局域网 IP。
4. 首次使用先让 M1 设备通过 EasyLink 连接 WiFi，设备随后会自动连接本服务的 TCP 9000 端口。
5. 从飞牛桌面打开「悟空M1」查看数据。

应用数据（SQLite 数据库、亮度与保留天数配置、日志）保存在应用数据目录；修改端口或时区后容器会自动重建生效；卸载时可选择保留或删除数据。

> 如果路由器不支持自定义 Hosts，可在局域网内运行 DNS 服务（如 AdGuard Home / dnsmasq）把 `aircat.phicomm.com` 解析到本 NAS 的局域网 IP。

### 方式二：Docker Compose

#### 1. 修改路由器 Hosts

将 `aircat.phicomm.com` 指向服务器 IP：

```
<服务器IP>    aircat.phicomm.com
```

#### 2. 创建 docker-compose.yml

在任意目录创建 `docker-compose.yml`：

```yaml
services:
  m1-server:
    image: jayvzh/phicomm-m1:latest
    container_name: phicomm-m1
    ports:
      - "5000:5000"   # Web前端
      - "9000:9000"   # M1设备TCP
    volumes:
      - /opt/phicomm-m1/data:/app/data       # 持久化数据库
      - /opt/phicomm-m1/logs:/app/logs       # 持久化日志
    restart: unless-stopped
    environment:
      - TZ=Asia/Shanghai
```

#### 3. 启动服务

```bash
docker compose up -d
```

#### 4. 访问

- 前端页面：`http://<服务器IP>:5000`
- 健康检查：`http://<服务器IP>:5000/api/health`

## 从源码构建

如需自行构建镜像：

```bash
git clone https://github.com/jayvzh/PhicommM1_Server.git
cd PhicommM1_Server
docker compose up -d --build
```

## 配置说明

### 数据保留

默认保留最近 7 天的历史数据，超过期限的数据会自动清理。可通过 API 修改：

```bash
curl -X POST http://localhost:5000/api/config \
  -H "Content-Type: application/json" \
  -d '{"retention_days": 30}'
```

### 亮度控制

设备支持三档亮度：`0`（关闭）、`25`（暗）、`50`（标准）。

通过前端页面按钮或 API 控制：

```bash
curl -X POST http://localhost:5000/api/brightness \
  -H "Content-Type: application/json" \
  -d '{"value": 25}'
```

## 注意事项

- 端口 9000 必须对外开放，M1 设备通过 TCP 连接此端口
- `data/` 和 `logs/` 目录需持久化挂载，避免容器重启丢失数据
- 首次使用需让 M1 设备连接 WiFi（参考 EasyLink 教程）
- 确保路由器 Hosts 正确配置，将 `aircat.phicomm.com` 指向本服务器

## 感谢
- [fenggenet / PhicommM1_Server](https://github.com/fenggenet/PhicommM1_Server)
- [DreamNya / EasyPhicommM1](https://github.com/DreamNya/EasyPhicommM1)

## License

[GPL-3.0](./LICENSE)