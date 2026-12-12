#!/bin/sh
# 在微信容器内准备向量检索运行时（P2）：numpy + onnxruntime + tokenizers + bge 中文向量模型(int8)
# 用法：./deploy/vendor.sh [容器名]
# 说明：依赖装到 /config/wxbot/vendor（随 /config 持久化，重建代码不影响），模型放 /config/wxbot/models
set -eu

CT=${1:-${WX_CT:-woc-wx-a2dc896f02}}
echo "== 目标容器: $CT"

docker exec -i "$CT" sh -s <<'EOF'
set -eu
VENDOR=/config/wxbot/vendor
MODEL=/config/wxbot/models/bge-base-zh-v1.5
TMP=/config/wxbot/var/tmp
mkdir -p "$VENDOR" "$MODEL/onnx" "$TMP"
# 兼容早期 small 模型目录（embed 会优先用 base）
SMALL=/config/wxbot/models/bge-small-zh-v1.5
mkdir -p "$SMALL/onnx"

# 1) pip（容器无 pip，用 get-pip 装到 vendor/pipboot）
if [ ! -d "$VENDOR/pipboot/pip" ]; then
  echo "-- 安装 pip"
  cd "$TMP"
  [ -s get-pip.py ] || curl -sSL -C - -m 300 -o get-pip.py https://bootstrap.pypa.io/get-pip.py
  python3 get-pip.py --target "$VENDOR/pipboot" --no-warn-script-location >/dev/null
fi

# 2) 运行时依赖
if ! PYTHONPATH="$VENDOR" python3 -c "import numpy, onnxruntime, tokenizers" 2>/dev/null; then
  echo "-- 安装 numpy / onnxruntime / tokenizers"
  PYTHONPATH="$VENDOR/pipboot" python3 -m pip install --no-cache-dir --root-user-action=ignore \
    --target "$VENDOR" numpy==1.26.4 onnxruntime==1.19.2 tokenizers==0.20.3
fi

# 3) 模型（int8 ONNX + tokenizer）
BASE="https://www.modelscope.cn/models/Xenova/bge-base-zh-v1.5/resolve/master"
if [ ! -s "$MODEL/onnx/model_quantized.onnx" ]; then
  echo "-- 下载模型 model_quantized.onnx（约 98MB）"
  curl -sSL -C - -m 1800 -o "$MODEL/onnx/model_quantized.onnx" "$BASE/onnx/model_quantized.onnx"
  # 大小校验，防止半包
  SZ=$(wc -c < "$MODEL/onnx/model_quantized.onnx" 2>/dev/null || echo 0)
  if [ "$SZ" -lt 90000000 ]; then
    echo "!! 模型下载不完整（$SZ 字节），重试" >&2
    curl -sSL -C - -m 1800 -o "$MODEL/onnx/model_quantized.onnx" "$BASE/onnx/model_quantized.onnx"
  fi
fi
[ -s "$MODEL/tokenizer.json" ] || curl -sSL -m 300 -o "$MODEL/tokenizer.json" "$BASE/tokenizer.json"
[ -s "$MODEL/config.json" ] || curl -sSL -m 120 -o "$MODEL/config.json" "$BASE/config.json"

chown -R abc:abc "$VENDOR" "$MODEL" "$SMALL" 2>/dev/null || true
echo "-- 自检"
PYTHONPATH="$VENDOR" python3 -c "
import numpy, onnxruntime, tokenizers
print('numpy', numpy.__version__, '| onnxruntime', onnxruntime.__version__, '| tokenizers', tokenizers.__version__)
"
EOF

echo "== 完成。校验：./deploy/ctl.sh memory vec all && ./deploy/ctl.sh memory layers"
