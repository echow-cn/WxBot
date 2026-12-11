#!/bin/sh
# 微信窗口守卫：只保留真实客户端窗口(WM_CLASS="wechat","wechat")，
# 关闭一切 WeChatAppEx(XWeb) 弹出窗口，并清理孤儿的 WeChatAppEx browser 进程。
export DISPLAY=:1
LOG=/config/woc-hook/appex_watch.log
MAIN_APP=/config/wechat/opt/wechat/wechat

log() { echo "$(date '+%F %T') $*" >>"$LOG"; }

# 等 X 就绪
i=0
while [ $i -lt 120 ]; do
  xdotool getdisplaygeometry >/dev/null 2>&1 && break
  i=$((i+1)); sleep 1
done
log "watcher start pid=$$"

while :; do
  # 1) 关闭 WeChatAppEx / 伪“微信”窗口
  for w in $(xdotool search --name '' 2>/dev/null); do
    cls=$(xprop -id "$w" WM_CLASS 2>/dev/null)
    case "$cls" in
      *wechatappex*)
        case "$(xwininfo -id "$w" 2>/dev/null)" in
          *IsViewable*) : ;;
          *) continue ;;
        esac
        nm=$(xdotool getwindowname "$w" 2>/dev/null)
        log "close appex window $w [$nm]"
        xdotool windowclose "$w" 2>/dev/null
        sleep 3
        case "$(xwininfo -id "$w" 2>/dev/null)" in
          *IsViewable*) log "force kill appex window $w"
            xdotool windowkill "$w" 2>/dev/null ;;
        esac
        continue ;;
    esac
    nm=$(xdotool getwindowname "$w" 2>/dev/null)
    if [ "$nm" = "微信" ]; then
      case "$cls" in
        *'"wechat", "wechat"'*|*'"wechat","wechat"'*) : ;;
        *) log "close fake-wechat window $w [$cls]"
           xdotool windowkill "$w" 2>/dev/null ;;
      esac
    fi
  done

  # 2) 清理孤儿 WeChatAppEx browser 进程（父进程已死 / 非主程序子进程）
  ps -eo pid,ppid,args 2>/dev/null | grep -F '/WeChatAppEx' | grep -v -F 'crashpad' | grep -v -F -- '--type=' | while read -r pid ppid rest; do
    case "$pid" in ''|*[!0-9]*) continue;; esac
    [ "$ppid" = "1" ] || continue
    if ! tr '\0' ' ' </proc/"$ppid"/cmdline 2>/dev/null | grep -q "$MAIN_APP"; then
      log "kill orphan appex browser pid=$pid"
      kill -9 "$pid" 2>/dev/null
    fi
  done

  sleep 2
done
