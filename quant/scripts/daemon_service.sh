#!/bin/bash
# 把模拟盘守护进程（paper_daemon.py，账本 main）交给 macOS 的 launchd 管理：
# 登录后自动运行；进程被意外结束时自动重新拉起（两次启动至少间隔 60 秒）。
#
# 用法（在 quant/ 目录）：
#   scripts/daemon_service.sh install     安装并启动（已安装则先停掉再装）
#   scripts/daemon_service.sh status      是否在运行、进程号、最近的日志
#   scripts/daemon_service.sh restart     重启（改了代码后用）
#   scripts/daemon_service.sh log         持续查看守护日志（Ctrl-C 只是退出查看，不影响运行）
#   scripts/daemon_service.sh uninstall   停止并移除，登录后不再自动运行
#
# 结构：launchd → ~/Applications/WebullPaperDaemon.app（scripts/service_launcher.c 编译的小启动器）
#       → 本脚本的 run → paper_daemon.py。仪表盘是另一个独立服务（scripts/dashboard_service.sh），互不影响。
# 启动器的作用是拿到"文稿"文件夹的访问授权，见 service_launcher.c 开头的说明。
# GEMINI_API_KEY 在 ~/.zshrc 里：每次启动时临时运行一次 zsh 读出来，不写进任何文件。

set -euo pipefail
LABEL="local.webull-lab.paper-daemon"
QUANT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SCRIPT="$QUANT_DIR/scripts/daemon_service.sh"
SRC="$QUANT_DIR/scripts/service_launcher.c"
APP="$HOME/Applications/WebullPaperDaemon.app"
BIN="$APP/Contents/MacOS/paper-daemon"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
SERVICE_LOG="$HOME/Library/Logs/webull-lab-paper-daemon.log"
DAEMON_LOG="$QUANT_DIR/paper/main/logs/daemon.log"
DOMAIN="gui/$(id -u)"

build_app() {
  # 只在启动器不存在或源码更新过时重新编译：重新编译后 macOS 会把它当成新程序，要再点一次"允许"
  if [ -x "$BIN" ] && [ "$BIN" -nt "$SRC" ]; then return; fi
  mkdir -p "$APP/Contents/MacOS"
  cat > "$APP/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key><string>$LABEL</string>
  <key>CFBundleName</key><string>Webull 模拟盘守护</string>
  <key>CFBundleDisplayName</key><string>Webull 模拟盘守护</string>
  <key>CFBundleExecutable</key><string>paper-daemon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSBackgroundOnly</key><true/>
  <key>NSDocumentsFolderUsageDescription</key>
  <string>模拟盘守护进程要读写 文稿/code/webull-lab 里的程序、模拟账本和日志。只用于模拟盘，不下真实订单。</string>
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
  <key>ThrottleInterval</key><integer>60</integer>
  <key>ExitTimeOut</key><integer>90</integer>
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
    if loaded; then launchctl bootout "$DOMAIN/$LABEL" || true; sleep 3; fi
    # 不归 launchd 管、手动启动的守护进程也停掉，避免同时跑两个
    if pkill -TERM -f "scripts/paper_daemon.py --book main"; then echo "已停止手动启动的守护进程"; sleep 3; fi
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
    echo "已停止并移除，登录后不会再自动运行。（启动器 $APP 保留，重新安装时不用再授权）"
    ;;
  restart)
    echo "重启中（launchd 两次启动至少间隔 60 秒，最长等约 1 分钟）…"
    launchctl kickstart -k "$DOMAIN/$LABEL"
    sleep 5
    "$0" status
    ;;
  status)
    if loaded; then
      launchctl print "$DOMAIN/$LABEL" | grep -E '^[[:space:]]+(state|pid|runs|last exit code) =' \
        | sed 's/^[[:space:]]*/  /' | awk '!seen[$0]++' || true
    else
      echo "  没有安装（scripts/daemon_service.sh install 安装）"
    fi
    echo "--- 守护日志（最后 5 行）"
    tail -5 "$DAEMON_LOG" 2>/dev/null || true
    if [ -s "$SERVICE_LOG" ]; then
      echo "--- 服务日志（最后 5 行）"
      tail -5 "$SERVICE_LOG"
      if tail -20 "$SERVICE_LOG" | grep -q "Operation not permitted"; then
        echo "  → 启动器没有访问\"文稿\"的权限：系统设置 → 隐私与安全性 → 文件与文件夹 → Webull 模拟盘守护 → 打开\"文稿\"，"
        echo "    然后运行 scripts/daemon_service.sh restart"
      fi
    fi
    ;;
  log)
    tail -f "$DAEMON_LOG"
    ;;
  run)  # 由启动器调用，不要手动运行
    v=$(/bin/zsh -ic 'printf "\n__GK__%s" "$GEMINI_API_KEY"' 2>/dev/null </dev/null || true)
    case "$v" in
      *__GK__?*) export GEMINI_API_KEY="${v##*__GK__}" ;;
      *) unset GEMINI_API_KEY ;;
    esac
    mkdir -p "$(dirname "$DAEMON_LOG")"
    cd "$QUANT_DIR"
    exec .venv/bin/python -u scripts/paper_daemon.py --book main >> "$DAEMON_LOG" 2>&1
    ;;
  *)
    echo "用法：$0 install|status|restart|log|uninstall"; exit 2
    ;;
esac
