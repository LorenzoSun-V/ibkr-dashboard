#!/bin/bash
# 用 launchd 让 dashboard 开机自启、退出后自动重启，并每天备份两次。可以重复运行（更新代码、移动目录后再跑一次）。
#
#   deploy/install-macos.sh            安装或重新加载
#   deploy/install-macos.sh uninstall  停止并取消自启和备份（数据和备份都不动）
#
# 备份时间默认每天 12:40 和 23:40（Mac 关机时错过的不补跑），可以这样改：
#   BACKUP_HOUR_1=11 BACKUP_HOUR_2=22 deploy/install-macos.sh
# 备份到哪里、留几份写在 .env 的 BACKUP_DIRS、BACKUP_KEEP。
#
# 日志写在内置硬盘的 ~/Library/Logs/ibkr-dashboard/server.log：项目放在外接硬盘（/Volumes/...）上时，
# launchd 打不开硬盘上的日志文件，服务会启动失败（launchctl 里显示 78: EX_CONFIG）。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="com.ibkr-dashboard.server"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
BACKUP_LABEL="com.ibkr-dashboard.backup"
BACKUP_PLIST="$HOME/Library/LaunchAgents/$BACKUP_LABEL.plist"
BACKUP_HOUR_1="${BACKUP_HOUR_1:-12}"
BACKUP_HOUR_2="${BACKUP_HOUR_2:-23}"
LOGS="$HOME/Library/Logs/ibkr-dashboard"
DOMAIN="gui/$(id -u)"

# bootout 是异步的：服务还没完全卸掉就 bootstrap，会报「Bootstrap failed: 5: Input/output error」。
# 所以卸掉后等它从 launchd 里消失，登记时失败了也稍等再试几次。
unload() {
  launchctl bootout "$DOMAIN/$1" 2>/dev/null || true
  for _ in $(seq 1 20); do
    launchctl print "$DOMAIN/$1" >/dev/null 2>&1 || return 0
    sleep 0.5
  done
  echo "警告：$1 过了 10 秒还没从 launchd 里卸掉，继续尝试登记"
}
load() {
  for i in 1 2 3 4 5; do
    launchctl bootstrap "$DOMAIN" "$1" && return 0
    [ "$i" -lt 5 ] && { echo "登记 $1 失败，2 秒后重试（$i/5）"; sleep 2; }
  done
  echo "登记 $1 一直失败。看看：launchctl print $DOMAIN/$2；或者稍等一会儿再运行一次 deploy/install-macos.sh"
  return 1
}

unload "$LABEL"
unload "$BACKUP_LABEL"
if [ "${1:-}" = "uninstall" ]; then
  rm -f "$PLIST" "$BACKUP_PLIST"
  echo "已停止并取消自启和备份"
  exit 0
fi

PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || { echo "找不到 ${PY}：先按 README「二、安装」建好虚拟环境"; exit 1; }
mkdir -p "$LOGS" "$HOME/Library/LaunchAgents" "$ROOT/backups"  # backups/：默认的本机备份目的地

# 硬盘没挂载时不启动，挂上后再启动；退出后 30 秒再拉起，避免反复失败刷日志
cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>$PY</string><string>-m</string><string>app.server</string>
  </array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>PathState</key><dict><key>$ROOT</key><true/></dict></dict>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$LOGS/server.log</string>
  <key>StandardErrorPath</key><string>$LOGS/server.log</string>
</dict></plist>
PLIST
plutil -lint "$PLIST" >/dev/null
load "$PLIST" "$LABEL"

# 每天两次备份 data/ibkr.db 和 data/raw，目的地见 .env 的 BACKUP_DIRS（app/backup.py）
cat > "$BACKUP_PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$BACKUP_LABEL</string>
  <key>ProgramArguments</key><array>
    <string>$PY</string><string>-m</string><string>app.backup</string>
  </array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>StartCalendarInterval</key><array>
    <dict><key>Hour</key><integer>$BACKUP_HOUR_1</integer><key>Minute</key><integer>40</integer></dict>
    <dict><key>Hour</key><integer>$BACKUP_HOUR_2</integer><key>Minute</key><integer>40</integer></dict>
  </array>
  <key>StandardOutPath</key><string>$LOGS/backup.log</string>
  <key>StandardErrorPath</key><string>$LOGS/backup.log</string>
</dict></plist>
PLIST
plutil -lint "$BACKUP_PLIST" >/dev/null
load "$BACKUP_PLIST" "$BACKUP_LABEL"

echo "已安装：$PLIST"
echo "备份：每天 $BACKUP_HOUR_1:40 和 $BACKUP_HOUR_2:40（${BACKUP_PLIST}）"
echo "日志：$LOGS/server.log、$LOGS/backup.log"
case "$ROOT" in
  /Volumes/*|"$HOME/Documents"*|"$HOME/Desktop"*|"$HOME/Downloads"*)
    REAL="$("$PY" -c 'import os, sys; print(os.path.realpath(sys.executable))')"
    echo
    echo "项目在外接硬盘或受保护的目录里，后台服务要有「完全磁盘访问权限」才能读："
    echo "  系统设置 → 隐私与安全性 → 完全磁盘访问权限 → 点「＋」→ 按 ⌘⇧G 粘贴下面的路径 → 打开开关"
    echo "  $REAL"
    echo "然后再运行一次 deploy/install-macos.sh"
    ;;
esac
sleep 3
if launchctl print "$DOMAIN/$LABEL" 2>/dev/null | grep -q "state = running"; then
  echo "服务在运行"
else
  echo "服务还没起来，看日志：tail -20 $LOGS/server.log"
  echo "和状态：launchctl print $DOMAIN/$LABEL | grep -iE 'state|last exit'"
fi
