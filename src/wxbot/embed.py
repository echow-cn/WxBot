#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地语义向量：bge-small-zh-v1.5（int8 ONNX）+ tokenizers，纯 CPU 推理。

设计原则：
1. 懒加载：首次调用才建 session，避免守护进程启动变慢。
2. 永不抛错：模型或依赖缺失时 embed() 返回 None，调用方自动降级为关键词检索。
3. 输出 float32 原始字节（已 L2 归一化），直接存 SQLite blob，余弦即点积。
"""
import os
import threading

from . import settings

# 模型优先级：base 区分度更好，small 作为轻量兜底
_MODELS = ("bge-base-zh-v1.5", "bge-small-zh-v1.5")
_CANDIDATES = ("onnx/model_quantized.onnx", "onnx/model_int8.onnx", "onnx/model.onnx")

# bge 检索推荐：query 侧加指令前缀，passage 侧不加，可显著拉开相关/不相关的间距
INSTRUCTION = "为这个句子生成表示以用于检索相关文章："

_state = {"tried": False, "sess": None, "tok": None, "err": "", "dim": 0}
_lock = threading.Lock()


def model_path():
    """返回 (模型目录, onnx 路径)，按 _MODELS 优先级取第一个可用的。"""
    for name in _MODELS:
        d = os.path.join(settings.ROOT, "models", name)
        for rel in _CANDIDATES:
            p = os.path.join(d, rel)
            try:
                if os.path.exists(p) and os.path.getsize(p) > 1024 * 1024:
                    return d, p
            except Exception:
                continue
    return "", ""


def tokenizer_path():
    d, _p = model_path()
    return os.path.join(d, "tokenizer.json") if d else ""


def status():
    """不触发加载，仅报告可用性线索。"""
    d, p = model_path()
    tp = tokenizer_path()
    return {
        "model": "%s/%s" % (os.path.basename(d), os.path.basename(p)) if p else "",
        "tokenizer": bool(tp) and os.path.exists(tp),
        "loaded": bool(_state["sess"]),
        "err": _state["err"],
        "dim": _state["dim"],
    }


def _load():
    if _state["tried"]:
        return _state["sess"]
    with _lock:
        if _state["tried"]:
            return _state["sess"]
        _state["tried"] = True
        _d, p = model_path()
        tp = tokenizer_path()
        if not p or not tp or not os.path.exists(tp):
            _state["err"] = "model/tokenizer missing"
            return None
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer

            tk = Tokenizer.from_file(tp)
            tk.enable_truncation(max_length=192)
            try:
                tk.enable_padding(pad_id=0, pad_token="[PAD]")
            except Exception:
                pass
            so = ort.SessionOptions()
            so.intra_op_num_threads = 2
            so.inter_op_num_threads = 1
            so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            sess = ort.InferenceSession(p, so, providers=["CPUExecutionProvider"])
            _state["tok"] = tk
            _state["sess"] = sess
            _state["dim"] = int(sess.get_outputs()[0].shape[-1] or 0)
        except Exception as e:  # 依赖缺失 / 模型损坏
            _state["err"] = repr(e)[:200]
            _state["sess"] = None
            _state["tok"] = None
        return _state["sess"]


def available():
    return _load() is not None


def dim():
    _load()
    return _state["dim"]


def embed(texts, batch=8, query=False):
    """把文本列表编码成 float32 归一化向量字节列表；不可用返回 None。

    query=True 表示这是检索问句，会加 bge 指令前缀。
    """
    sess = _load()
    if sess is None:
        return None
    import numpy as np

    tok = _state["tok"]
    names = [i.name for i in sess.get_inputs()]
    items = [str(t or "").strip()[:800] or "空" for t in texts]
    if query:
        items = [INSTRUCTION + t for t in items]
    out = []
    for i in range(0, len(items), max(1, batch)):
        chunk = items[i:i + batch]
        encs = tok.encode_batch(chunk)
        feeds = {
            "input_ids": np.array([e.ids for e in encs], dtype=np.int64),
            "attention_mask": np.array([e.attention_mask for e in encs], dtype=np.int64),
            "token_type_ids": np.array([e.type_ids for e in encs], dtype=np.int64),
        }
        feeds = {k: v for k, v in feeds.items() if k in names}
        try:
            raw = sess.run(None, feeds)[0]
        except Exception as e:
            _state["err"] = repr(e)[:200]
            return None
        v = np.asarray(raw)[:, 0, :].astype(np.float32)  # CLS pooling
        n = np.linalg.norm(v, axis=1, keepdims=True)
        n[n == 0] = 1.0
        v = v / n
        for row in v:
            out.append(row.tobytes())
    return out


def stack(vecs):
    """把归一化向量字节列表堆成 numpy 矩阵（float32，-1 x d）；失败返回 None。"""
    if not vecs:
        return None
    try:
        import numpy as np
        d = len(np.frombuffer(vecs[0], dtype=np.float32))
        if d <= 0:
            return None
        m = np.frombuffer(b"".join(vecs), dtype=np.float32)
        if m.size % d:
            return None
        return m.reshape(-1, d)
    except Exception:
        return None


def cos_matrix(qvec, vecs):
    """qvec 与向量（字节列表，或 stack() 得到的矩阵）的余弦分数。不可用返回 None。"""
    if vecs is None:
        return None
    if not isinstance(vecs, (list, tuple)):
        try:
            import numpy as np
            q = np.frombuffer(qvec, dtype=np.float32)
            if q.size != vecs.shape[1]:
                return None
            return [float(x) for x in (vecs @ q)]
        except Exception:
            return None
    if not vecs:
        return []
    try:
        import numpy as np
        m = np.frombuffer(b"".join(vecs), dtype=np.float32)
        if not qvec:
            return None
        d = len(np.frombuffer(qvec, dtype=np.float32))
        if d <= 0 or m.size % d:
            return None
        m = m.reshape(-1, d)
        q = np.frombuffer(qvec, dtype=np.float32)
        return [float(x) for x in (m @ q)]
    except Exception:
        return None
