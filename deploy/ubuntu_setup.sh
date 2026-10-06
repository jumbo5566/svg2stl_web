#!/usr/bin/env bash
# =============================================================================
# svg2stl-web Ubuntu 一键部署脚本
#
# 用法（在本项目目录下执行）:
#   sudo bash deploy/ubuntu_setup.sh              # 安装到 /opt/svg2stl
#   sudo APP_DIR=/srv/svg2stl PORT=8080 bash deploy/ubuntu_setup.sh
#
# 功能:
#   1. 安装系统依赖（python3-venv、libcairo2 等）
#   2. 复制 webapp 到目标目录并创建独立系统用户
#   3. 创建 Python 虚拟环境并安装依赖
#   4. 注册 systemd 服务 svg2stl-web 并启动（开机自启、崩溃自动重启）
#
# 卸载:
#   sudo systemctl disable --now svg2stl-web
#   sudo rm -f /etc/systemd/system/svg2stl-web.service
#   sudo rm -rf "$APP_DIR" && sudo userdel svg2stl
# =============================================================================
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/svg2stl}"
PORT="${PORT:-5000}"
SERVICE_NAME="svg2stl-web"
SERVICE_USER="svg2stl"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# 兼容两种目录布局：webapp/deploy/ubuntu_setup.sh 或 <项目根>/deploy/ubuntu_setup.sh
if [[ -f "$SCRIPT_DIR/../app.py" ]]; then
  SRC_DIR="$(dirname "$SCRIPT_DIR")"
elif [[ -f "$SCRIPT_DIR/../../webapp/app.py" ]]; then
  SRC_DIR="$SCRIPT_DIR/../webapp"
else
  echo "未找到 app.py：脚本应位于 webapp/deploy/ 或项目根目录的 deploy/ 下" >&2
  exit 1
fi

if [[ $EUID -ne 0 ]]; then
  echo "请用 sudo 运行: sudo bash $0" >&2
  exit 1
fi

echo "==> 1/5 安装系统依赖 (python3, venv, cairo)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip libcairo2 >/dev/null

echo "==> 2/5 复制文件到 $APP_DIR"
mkdir -p "$APP_DIR"
cp -r "$SRC_DIR/." "$APP_DIR/"
# 清理 Windows 端的运行时产物与测试缓存（如有）
rm -rf "$APP_DIR/uploads" "$APP_DIR/jobs" "$APP_DIR/__pycache__" \
       "$APP_DIR/tests/__pycache__" "$APP_DIR/node_modules" "$APP_DIR/package.json"

if ! id "$SERVICE_USER" &>/dev/null; then
  echo "==> 创建系统用户 $SERVICE_USER"
  useradd --system --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi
mkdir -p "$APP_DIR/uploads" "$APP_DIR/jobs"
chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR"

echo "==> 3/5 创建虚拟环境并安装依赖"
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --quiet --upgrade pip
"$APP_DIR/venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"

echo "==> 4/5 注册 systemd 服务 $SERVICE_NAME (端口 $PORT)"
cat > "/etc/systemd/system/$SERVICE_NAME.service" <<EOF
[Unit]
Description=Gerber -> STL/PWMB conversion web service
After=network.target

[Service]
Type=simple
User=$SERVICE_USER
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/python app.py --port $PORT
Restart=always
RestartSec=3
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable "$SERVICE_NAME" >/dev/null

echo "==> 5/5 启动服务"
systemctl restart "$SERVICE_NAME"
sleep 2
systemctl --no-pager --lines=5 status "$SERVICE_NAME" || true

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
[[ -n "$IP" ]] || IP="<服务器IP>"
echo ""
echo "部署完成: http://$IP:$PORT  （本机访问 http://127.0.0.1:$PORT）"
echo ""
echo "常用命令:"
echo "  systemctl status $SERVICE_NAME     # 查看状态"
echo "  systemctl restart $SERVICE_NAME    # 重启"
echo "  journalctl -u $SERVICE_NAME -f     # 查看日志"
echo ""
echo "如启用了 ufw 防火墙，放行端口: sudo ufw allow $PORT/tcp"
