#!/bin/sh
# 把 WxBot 安装进已有的微信容器（不重建容器、不影响微信登录态）
# 用法：./deploy/install.sh [容器名]
set -eu

CT=${1:-${WX_CT:-woc-wx-a2dc896f02}}
ROOT=$(cd "$(dirname "$0")/.." && pwd)
HOST_PY=${WXBOT_HOST_PYTHON:-python3}

echo "== 目标容器: $CT"

# 1. 代码
docker exec "$CT" sh -c 'rm -rf /config/wxbot/src /config/wxbot/deploy /config/wxbot/config/config; mkdir -p /config/wxbot/config'
docker cp "$ROOT/src" "$CT":/config/wxbot/src
# 用 "目录/." 只覆盖内容，避免 docker cp 在已存在目录下套一层 config/config
docker cp "$ROOT/config/." "$CT":/config/wxbot/config/
# 容器内独有配置（如 watch_groups.json）不在仓库里，这里只同步仓库已有文件
docker exec "$CT" mkdir -p /config/wxbot/deploy
docker cp "$ROOT/deploy/wxbot-init.sh" "$CT":/config/wxbot/deploy/wxbot-init.sh

# 2. pycryptodome（容器内 python3.11 与宿主 cp311 兼容）
SP=$("$HOST_PY" -c 'import Crypto,os;print(os.path.dirname(os.path.dirname(Crypto.__file__)))')
docker exec "$CT" mkdir -p /config/wxbot/vendor
docker cp "$SP/Crypto" "$CT":/config/wxbot/vendor/Crypto

# 3. 容器内配置改为 local 模式
docker exec -i "$CT" python3 - <<'PY'
import json, os
p = "/config/wxbot/config/config.json"
c = json.load(open(p, encoding="utf-8"))
c["mode"] = "local"
json.dump(c, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("mode=local, rooms=%s" % list(c["reply_rooms"]))
PY

# 4. 开机自启钩子
docker exec "$CT" sh -c 'mkdir -p /custom-cont-init.d && cp /config/wxbot/deploy/wxbot-init.sh /custom-cont-init.d/07-wxbot && chmod +x /custom-cont-init.d/07-wxbot'

# 4.5 向量检索运行时（P2，缺失才装）
if ! docker exec "$CT" test -s /config/wxbot/models/bge-small-zh-v1.5/onnx/model_quantized.onnx; then
  "$ROOT/deploy/vendor.sh" "$CT"
fi

# 5. 目录权限
docker exec "$CT" sh -c 'mkdir -p /config/wxbot/var && chown -R abc:abc /config/wxbot'

echo "== 安装完成。启动：python3 -m wxbot start（或 ./deploy/ctl.sh start）"
