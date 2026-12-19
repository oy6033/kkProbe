# kkProbe

## Dashboard Preview

![kkProbe dashboard](docs/dashboard.png)

轻量级 VPS 延迟探针面板（v2.1）。中心 VPS 负责聚合展示与统一管理，其它 VPS 可以只部署纯探针节点，不需要前端页面。

## 功能特性

- **双部署模式**：支持中心面板（`DASHBOARD_ENABLED=true`）与纯探针节点（`DASHBOARD_ENABLED=false`）
- **多协议并发探测**：支持 ICMP、HTTP、TCP 目标，线程池并发探测，可按节点灵活分配探测目标
- **重构后的运维大盘 UI**：
  - 顶部单行状态栏 + 4 张核心 KPI 卡片（在线节点/总速率、中位延迟 P50、高分位 P95/P99/峰值、丢包率与异常尖峰数）
  - 主图表置顶，内置目标快捷切换胶囊条、`1h / 4h / 8h / 12h / 24h` 滚动窗口切换
  - **后端原始分布「去尖峰」模式（`trim_peaks=1`）**：基于全量原始样本计算 `P50 / P95 / P99 / peak_cutoff`，开启后先剔除异常高延迟/TCP 重传尖峰再做分桶均值平滑，避免降采样导致去尖峰失效
  - 图外可点击图例（单独显隐曲线、自动重算纵轴量程）与离屏缓存零卡顿悬停十字准星浮窗
  - 下方双栏管理区：节点卡片内嵌 `当前 / P50 / P95 / 丢包` 指标表与实时/累计流量，目标列表一键聚焦与分配
- **高性能与低资源占用**：
  - 后端采用紧凑 `deque` 元组存储、gzip 压缩、`ETag/304` 静态缓存、服务端 Min-Max / 均值降采样、短 TTL 快照缓存，以及 `?history=0` 轻量 3 秒实时轮询
  - 支持每 15 分钟及 `SIGTERM/SIGINT` 退出时自动持久化压缩历史快照 `state.json.gz`，重启服务不丢失 24 小时历史数据
  - systemd 内置 `PYTHONDONTWRITEBYTECODE=1`、`MemoryMax=128M`、journald `50M / 7day` 上限以及每日定时清理脚本 `cleanup.sh`
- **管理安全**：支持 Admin Token 登录态管理，选中目标同步保存到后端配置

## 文件结构

```text
app.py                             # 后端 API、中心聚合、原始分布统计与探针引擎 (v2.1)
static/index.html                  # 重构版中心面板前端（单文件零外部依赖）
config.example.json                # 配置模板，不包含真实 token
install.sh                         # 一键安装/升级脚本（含内存与日志上限配置）
cleanup.sh                         # 定时清理字节码、临时文件、旧备份及 journald 日志
vps-latency-probe.service          # 主服务 systemd 模板
vps-latency-probe-cleanup.service  # 定时清理 systemd 服务模板
vps-latency-probe-cleanup.timer    # 每日 04:00 定时清理 timer 模板
tests/                             # 静态与核心逻辑自动化测试
```

运行时配置与压缩历史位于：

```bash
/opt/vps-latency-probe/config.json
/opt/vps-latency-probe/state.json.gz
```

`config.json` 包含管理 token，不要提交到 GitHub。

## 中心面板安装 / 升级

有 git 的 VPS：

```bash
apt update
apt install -y git python3 iputils-ping
git clone https://github.com/oy6033/kkProbe.git
cd kkProbe
bash install.sh
```

没有 git 的 VPS：

```bash
apt update
apt install -y wget unzip python3 iputils-ping
wget -O kkProbe.zip https://github.com/oy6033/kkProbe/archive/refs/heads/main.zip
unzip kkProbe.zip
cd kkProbe-main
bash install.sh
```

安装完成后会输出面板地址、Admin token、安装目录与 systemd 服务名。打开 `http://中心VPS-IP:8099/` 并使用 Admin token 登录即可。

## 纯探针安装

其它 VPS 只需要部署探针，不需要前端：

```bash
apt update
apt install -y wget unzip python3 iputils-ping
wget -O kkProbe.zip https://github.com/oy6033/kkProbe/archive/refs/heads/main.zip
unzip kkProbe.zip
cd kkProbe-main
DASHBOARD_ENABLED=false NODE_NAME="JP VPS" LOCATION="Japan / JP" bash install.sh
```

纯探针模式下：

- `http://探针IP:8099/` 返回 404
- `http://探针IP:8099/api/local` 正常返回探针数据与原始统计
- 安装输出的 Admin token 用作中心面板添加节点时的 Remote Admin Token

## 添加探针到中心面板

在中心面板点击 `+ 添加节点`：

```text
节点地址 (URL): http://探针IP:8099
名称: JP VPS
地区: Japan / JP
远程 Admin Token: 纯探针安装时输出的 token
```

保存后，中心面板会并行聚合该节点的 `/api/local` 数据。

## 管理探测目标

在中心面板点击 `+ 添加目标` 添加目标。每个目标可以选择分配到指定 VPS 节点，未分配的节点不会执行探测。

常见目标类型：

```text
协议类型: ICMP | 名称: Cloudflare DNS | 主机 / URL: 1.1.1.1
协议类型: HTTP | 名称: Website        | 主机 / URL: https://example.com
协议类型: TCP  | 名称: HTTPS Port     | 主机 / URL: example.com | TCP 端口: 443
```

## 常用环境变量

```bash
NODE_NAME="JP VPS"
LOCATION="Japan / JP"
PORT=8099
INSTALL_DIR="/opt/vps-latency-probe"
DASHBOARD_ENABLED=false
```

## 服务管理

```bash
systemctl status vps-latency-probe
systemctl restart vps-latency-probe
systemctl list-timers vps-latency-probe-cleanup.timer
journalctl -u vps-latency-probe -f
```

## API 检查

```bash
curl http://127.0.0.1:8099/api/health
curl "http://127.0.0.1:8099/api/local?hours=24&max_points=1000&trim_peaks=1"
curl "http://127.0.0.1:8099/api/snapshot?history=0"
curl "http://127.0.0.1:8099/api/snapshot?hours=24&max_points=1000&trim_peaks=1"
```
