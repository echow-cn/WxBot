#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""昵称解析：把 wxid 映射成群里看得懂的名字。

数据来自微信 contact.db（解密后只读查询），映射只放内存、不落盘。
优先用备注（remark），其次昵称（nick_name）；查不到时退回“群友xxxx”。
解密一次约 0.2 秒，缓存 6 小时。
"""
import os
import sqlite3
import time

from . import runtime, settings
from .wal_apply import build_snapshot

_CACHE = {"t": 0.0, "map": {}}
TTL = 6 * 3600


def _s(v):
    return v.decode("utf-8", "replace") if isinstance(v, bytes) else (v or "")


def build(force=False):
    if not force and _CACHE["map"] and time.time() - _CACHE["t"] < TTL:
        return _CACHE["map"]
    cfg = settings.load()
    var = settings.ensure_var_dir()
    live = os.path.join(var, "live_ct")
    os.makedirs(live, exist_ok=True)
    raw = os.path.join(live, "contact_raw.db")
    snap = os.path.join(live, "contact_snap.db")
    try:
        if runtime.pull_db("contact/contact.db", raw) < 1:
            return _CACHE["map"]
        with open(raw, "rb") as f:
            salt = f.read(16)
        build_snapshot(raw, raw + "-wal", runtime.derive_key(salt, cfg["db_key"]), snap)
        db = sqlite3.connect("file:%s?mode=ro" % snap, uri=True)
        db.text_factory = bytes
        out = {}
        for u, rm, nk in db.execute("select username,remark,nick_name from contact"):
            u = _s(u).strip()
            if not u:
                continue
            nm = (_s(rm).strip() or _s(nk).strip())
            if nm:
                out[u] = nm
        db.close()
        _CACHE["map"] = out
        _CACHE["t"] = time.time()
    except Exception:
        pass
    return _CACHE["map"]


def display(wxid, bot_wxid="", bot_name=""):
    """wxid -> 可读名字。"""
    w = (wxid or "").strip()
    if not w:
        return "群友"
    if bot_wxid and w == bot_wxid and bot_name:
        return bot_name
    if not _CACHE["map"]:
        build()
    nm = _CACHE["map"].get(w)
    if nm:
        return nm
    tail = w[-4:] if len(w) > 4 else w
    return "群友" + tail
