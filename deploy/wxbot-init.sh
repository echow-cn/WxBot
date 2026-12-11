#!/bin/sh
# WxBot 容器内注入口（部署到 /custom-cont-init.d/07-wxbot）
# 作用：微信容器启动后，以 abc 身份拉起 WxBot 守护（发送 API + @ 自动回复）。
set -u
APP=/config/wxbot
[ -d "$APP/src" ] || exit 0

mkdir -p "$APP/var"
chown -R abc:abc "$APP/var" 2>/dev/null || true
chown -R abc:abc "$APP" 2>/dev/null || true

# 防止重复启动
if pgrep -f "wxbot supervisor" >/dev/null 2>&1; then
  exit 0
fi

su abc -s /bin/sh -c "cd $APP && PYTHONPATH=$APP/src:$APP/vendor WX_MODE=local nohup python3 -m wxbot supervisor >> $APP/var/supervisor.log 2>&1 &"
echo "[wxbot] supervisor started"
