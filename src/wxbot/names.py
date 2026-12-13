#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""昵称解析：把 wxid 映射成群里看得懂的名字。

数据来自微信 contact.db（解密后只读查询），映射只放内存、不落盘。
统一优先用微信昵称（nick_name），不用备注（remark）；群成员场景优先群昵称；查不到时退回“群友xxxx”。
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
            nm = (_s(nk).strip() or _s(rm).strip())
            if nm:
                out[u] = nm
        db.close()
        _CACHE["map"] = out
        _CACHE["t"] = time.time()
    except Exception:
        pass
    return _CACHE["map"]


def _snap_path():
    return os.path.join(settings.ensure_var_dir(), "live_ct", "contact_snap.db")


def _fields(buf):
    """最小 protobuf 解析，返回 [(field_no, wire, value)]。"""
    i, n, out = 0, len(buf), []
    while i < n:
        key = shift = 0
        while i < n:
            b = buf[i]
            i += 1
            key |= (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                break
        f, w = key >> 3, key & 7
        if w == 0:
            v = shift = 0
            while i < n:
                b = buf[i]
                i += 1
                v |= (b & 0x7F) << shift
                shift += 7
                if not b & 0x80:
                    break
            out.append((f, 0, v))
        elif w == 2:
            ln = shift = 0
            while i < n:
                b = buf[i]
                i += 1
                ln |= (b & 0x7F) << shift
                shift += 7
                if not b & 0x80:
                    break
            out.append((f, 2, buf[i:i + ln]))
            i += ln
        elif w == 5:
            i += 4
        elif w == 1:
            i += 8
        else:
            break
    return out


def members(room_username):
    """群真实成员名单：[(wxid, 群里显示的昵称)]，来自 contact.db 的 chat_room.ext_buffer。"""
    room = (room_username or "").strip()
    if not room:
        return []
    build()
    try:
        db = sqlite3.connect("file:%s?mode=ro" % _snap_path(), uri=True)
        db.text_factory = bytes
        row = db.execute("select ext_buffer from chat_room where username=?",
                         (room.encode("utf-8"),)).fetchone()
        if not row and not room.startswith("wxid_"):
            row = db.execute("select ext_buffer from chat_room where username=?",
                             (room,)).fetchone()
        db.close()
        if not row or not row[0]:
            return []
        out = []
        for f, w, v in _fields(row[0]):
            if f != 1 or w != 2:
                continue
            sub = {}
            for f2, w2, v2 in _fields(v):
                if w2 == 2:
                    sub[f2] = v2.decode("utf-8", "replace").strip()
            u = sub.get(1) or ""
            if not u:
                continue
            out.append((u, sub.get(2) or ""))
        return out
    except Exception:
        return []


def member_names(room_username, include_self=True, self_wxid=""):
    """群成员可读名单，优先群昵称，其次备注/昵称。"""
    if not _CACHE["map"]:
        build()
    names, seen = [], set()
    for u, nick in members(room_username):
        if not include_self and self_wxid and u == self_wxid:
            continue
        nm = nick or _CACHE["map"].get(u) or ("群友" + (u[-4:] if len(u) > 4 else u))
        if nm and nm not in seen:
            seen.add(nm)
            names.append(nm)
    return names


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
