#!/bin/sh
# 微信登录/分辨率自愈：容器重启后微信常掉回登录页且分辨率回到 1024x768
# 已登录：存在宽度>=1200 的 wechat 窗口 -> 只校正分辨率
# 未登录：点击登录页「进入微信」按钮（免扫码），最多 3 次，失败仅告警不盲点
export DISPLAY=:1
LOG=/config/wxbot/var/login_guard.log
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

bigwin() {
  for w in $(xdotool search --class wechat 2>/dev/null); do
    xwininfo -id "$w" 2>/dev/null | awk -v id="$w" '/Width:/{w=$2}/Height:/{h=$2}END{if(w>=1200)print id" "w" "h}'
  done | head -1
}

cur=$(xrandr 2>/dev/null | grep '\*' | head -1 | awk '{print $1}')
if [ "$cur" != "1920x1080" ]; then
  xrandr --output VNC-0 --mode 1920x1080 >/dev/null 2>&1
  sleep 2
  log "res 1024? -> 1920x1080 (was ${cur:-unknown})"
fi

BIG=$(bigwin)
if [ -n "$BIG" ]; then
  exit 0
fi

log "wechat not logged in, try enter button"
for i in 1 2 3; do
  WID=$(xdotool search --name "微信" 2>/dev/null | head -1)
  [ -n "$WID" ] && xdotool windowactivate --sync "$WID" >/dev/null 2>&1
  xdotool mousemove 505 500 >/dev/null 2>&1
  sleep 0.4
  xdotool click 1 >/dev/null 2>&1
  sleep 12
  BIG=$(bigwin)
  if [ -n "$BIG" ]; then
    set -- $BIG
    xdotool windowsize "$1" 1920 1080 >/dev/null 2>&1
    xdotool windowmove "$1" 0 0 >/dev/null 2>&1
    sleep 2
    log "login ok win=$1 try=$i"
    exit 0
  fi
  sleep 6
done
log "ALERT login failed after 3 tries, need manual scan"
exit 1
