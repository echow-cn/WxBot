#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""消息内容解码工具。

微信 4.x 对部分消息（长文本等）会把 message_content 以 zstd 帧存储，
直接按 UTF-8 解码会得到乱码，导致 @ 命中判断、记忆入库、发送回查全部失效。
这里统一做一次透明解码：zstd 帧则先解压，其余按 UTF-8 处理。
"""
import ctypes
import ctypes.util

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_UNKNOWN = 0xFFFFFFFFFFFFFFFF

_lib = None
_loaded = False


def _zstd():
    global _lib, _loaded
    if _loaded:
        return _lib
    _loaded = True
    try:
        lib = ctypes.CDLL(ctypes.util.find_library("zstd") or "libzstd.so.1")
        lib.ZSTD_getFrameContentSize.restype = ctypes.c_ulonglong
        lib.ZSTD_getFrameContentSize.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
        lib.ZSTD_decompress.restype = ctypes.c_size_t
        lib.ZSTD_decompress.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t]
        lib.ZSTD_isError.restype = ctypes.c_uint
        lib.ZSTD_isError.argtypes = [ctypes.c_size_t]
        _lib = lib
    except Exception:
        _lib = None
    return _lib


def _unzstd(raw):
    lib = _zstd()
    if not lib:
        return None
    try:
        size = lib.ZSTD_getFrameContentSize(raw, len(raw))
        if size == _UNKNOWN or size > 8 * 1024 * 1024:
            return None
        buf = ctypes.create_string_buffer(int(size) or 1)
        n = lib.ZSTD_decompress(buf, int(size), raw, len(raw))
        if lib.ZSTD_isError(n):
            return None
        return buf.raw[:n]
    except Exception:
        return None


def decode(mc):
    """把 message_content 解成文本；无法识别时返回 UTF-8 宽松解码结果。"""
    if mc is None:
        return ""
    if not isinstance(mc, (bytes, bytearray)):
        return str(mc)
    raw = bytes(mc)
    if raw[:4] == ZSTD_MAGIC:
        out = _unzstd(raw)
        if out is not None:
            return out.decode("utf-8", "replace")
    return raw.decode("utf-8", "replace")
