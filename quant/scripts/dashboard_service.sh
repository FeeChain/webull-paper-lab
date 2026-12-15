#!/bin/bash
# 模拟盘仪表盘（scripts/dashboard.py，只读网页 http://127.0.0.1:8780）的独立系统服务。
# 和模拟盘守护进程（daemon_service.sh）是两个互不相干的 launchd 服务：
#   - 仪表盘出问题、重启、卸载，都不会碰到模拟盘；
#   - 仪表盘默认不连 Webull（不读 key、不用 token），只读模拟盘写下的文件；
#   - 以低优先级运行（后台进程、nice 10），不和模拟盘抢 CPU。
#
# 用法（在 quant/ 目录）：
#   scripts/dashboard_service.sh install     安装并启动
#   scripts/dashboard_service.sh status      是否在运行
#   scripts/dashboard_service.sh restart     重启（改了 dashboard.py 后用；改 dashboard.html 只要刷新网页）
#   scripts/dashboard_service.sh log         持续查看日志
#   scripts/dashboard_service.sh uninstall   停止并移除
#
# 结构：launchd → ~/Applications/WebullDashboard.app（与守护进程同一份 service_launcher.c，单独编译）
#       → 本脚本的 run → dashboard.py。

set -euo pipefail
LABEL="local.webull-lab.dashboard"
QUANT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SCRIPT="$QUANT_DIR/scripts/dashboard_service.sh"
SRC="$QUANT_DIR/scripts/service_launcher.c"
APP="$HOME/Applications/WebullDashboard.app"
BIN="$APP/Contents/MacOS/dashboard"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
SERVICE_LOG="$HOME/Library/Logs/webull-lab-dashboard.log"
DASH_LOG="$QUANT_DIR/paper/main/logs/dashboard.log"
PORT=8780
DOMAIN="gui/$(id -u)"

build_app() {
  if [ -x "$BIN" ] && [ "$BIN" -nt "$SRC" ]; then return; fi
  mkdir -p "$APP/Contents/MacOS"
  cat > "$APP/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key><string>$LABEL</string>
  <key>CFBundleName</key><string>Webull 模拟盘仪表盘</string>
  <key>CFBundleDisplayName</key><string>Webull 模拟盘仪表盘</string>
  <key>CFBundleExecutable</key><string>dashboard</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSBackgroundOnly</key><true/>
  <key>NSDocumentsFolderUsageDescription</key>
  <string>仪表盘要读取 文稿/code/webull-lab 里的模拟账本和日志，只读，不下任何订单。</string>
</dict>
</plist>
EOF
  clang -O2 -Wall -Wno-incompatible-pointer-types-discards-qualifiers \
    -DSERVICE_SCRIPT="\"$SCRIPT\"" -o "$BIN" "$SRC"
  codesign --force --sign - --identifier "$LABEL" "$APP" 2>/dev/null
  echo "已编译启动器：$APP"
}

write_plist() {
  mkdir -p "$(dirname "$PLIST")" "$(dirname "$SERVICE_LOG")"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$BIN</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>ExitTimeOut</key><integer>10</integer>
  <key>ProcessType</key><string>Background</string>
  <key>Nice</key><integer>10</integer>
  <key>StandardOutPath</key><string>$SERVICE_LOG</string>
  <key>StandardErrorPath</key><string>$SERVICE_LOG</string>
</dict>
</plist>
EOF
  plutil -lint "$PLIST" >/dev/null
}

loaded() { launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; }

case "${1:-status}" in
  install)
    if loaded; then launchctl bootout "$DOMAIN/$LABEL" || true; sleep 2; fi
    # 停掉手动启动、占着端口的旧仪表盘（只认仪表盘自己的命令行，不碰模拟盘）
    if pkill -TERM -f "scripts/dashboard.py --book main --port $PORT"; then echo "已停止旧的仪表盘进程"; sleep 2; fi
    build_app
    write_plist
    : > "$SERVICE_LOG"
    launchctl bootstrap "$DOMAIN" "$PLIST"
    echo "已安装：$PLIST"
    sleep 5
    "$0" status
    ;;
  uninstall)
    if loaded; then launchctl bootout "$DOMAIN/$LABEL" || true; fi
    rm -f "$PLIST"
    echo "仪表盘服务已停止并移除（模拟盘不受影响）。"
    ;;
  restart)
    launchctl kickstart -k "$DOMAIN/$LABEL"
    sleep 5
    "$0" status
    ;;
  status)
    if loaded; then
      launchctl print "$DOMAIN/$LABEL" | grep -E '^[[:space:]]+(state|pid|runs|last exit code) =' \
        | sed 's/^[[:space:]]*/  /' | awk '!seen[$0]++' || true
    else
      echo "  没有安装（scripts/dashboard_service.sh install 安装）"
    fi
    if curl -s -o /dev/null --max-time 3 "http://127.0.0.1:$PORT/"; then echo "  仪表盘：http://127.0.0.1:$PORT"; else echo "  仪表盘：没有响应"; fi
    tail -3 "$DASH_LOG" 2>/dev/null || true
    if [ -s "$SERVICE_LOG" ] && tail -20 "$SERVICE_LOG" | grep -q "Operation not permitted"; then
      echo "  → 启动器没有访问\"文稿\"的权限：系统设置 → 隐私与安全性 → 文件与文件夹 → Webull 模拟盘仪表盘 → 打开\"文稿\""
    fi
    ;;
  log)
    tail -f "$DASH_LOG"
    ;;
  run)  # 由启动器调用，不要手动运行
    mkdir -p "$(dirname "$DASH_LOG")"
    cd "$QUANT_DIR"
    exec .venv/bin/python -u scripts/dashboard.py --book main --port "$PORT" >> "$DASH_LOG" 2>&1
    ;;
  *)
    echo "用法：$0 {install|status|restart|log|uninstall}"; exit 2
    ;;
esac
