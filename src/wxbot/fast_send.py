#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""快速发送模块：搜索点击 + 即时发送 + 消息库事后确认（不做草稿等待）

对比旧链路（locate_room 两次 draft 校验 ≈ 37s），本模块目标 < 6s。
安全策略：
  1. 会话定位用"全局搜索关键词 + 点击首条结果"，群名须在 room_ids 中登记（未知群拒发）
  2. 发送后用 message 库回查目标群新增消息，内容匹配才算成功；不匹配立即报告
  3. 禁发名单沿用 WX_DENY_ROOMS
"""
import os
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from . import runtime, settings
from . import wx_send_api as W
from .wal_apply import build_snapshot

CFG = settings.load()
MSG_DB_REL = "message/message_0.db"
MSG_LIVE = os.path.join(settings.ensure_var_dir(), "live_fast")
SEARCH_BOX = (0.12, 0.072)
FIRST_RESULT = (0.10, 0.208)


def _msg_snapshot():
    os.makedirs(MSG_LIVE, exist_ok=True)
    base = os.path.join(MSG_LIVE, "message_0.db")
    runtime.pull_db(MSG_DB_REL, base, suffixes=("", "-wal"), timeout=60)
    snap = os.path.join(MSG_LIVE, "snap.db")
    try:
        with open(base, "rb") as f:
            salt = f.read(16)
        build_snapshot(base, base + "-wal", runtime.derive_key(salt, W.KEY), snap)
        return snap
    except Exception:
        return None


def _table(room_id):
    return "Msg_" + hashlib.md5(room_id.encode()).hexdigest()


def _last_ids(room_ids_map):
    snap = _msg_snapshot()
    if not snap:
        return {}
    c = sqlite3.connect("file:%s?mode=ro" % snap, uri=True)
    out = {}
    for room, rid in room_ids_map.items():
        try:
            r = c.execute("select max(local_id) from %s" % _table(rid)).fetchone()
            out[room] = r[0] or 0
        except Exception:
            out[room] = 0
    c.close()
    return out


def _check_new(room, rid, since_id, text, tries=6, delay=0.5):
    key = re.sub(r"\s+", "", text)[:16]
    for _ in range(tries):
        snap = _msg_snapshot()
        if snap:
            try:
                c = sqlite3.connect("file:%s?mode=ro" % snap, uri=True)
                c.text_factory = bytes
                rows = c.execute(
                    "select local_id,local_type,message_content from %s where local_id>? order by local_id" % _table(rid),
                    (since_id,)).fetchall()
                c.close()
                for lid, lt, mc in rows:
                    if lt != 1:
                        continue
                    t = mc.decode("utf-8", "replace") if isinstance(mc, bytes) else str(mc)
                    if re.sub(r"\s+", "", t).startswith(key):
                        return True, lid
            except Exception:
                pass
        time.sleep(delay)
    return False, None


def open_only(room, wid=None, geo=None):
    """只打开会话（供预热/并行使用）"""
    if not wid:
        wid, w, h = W.focus_main()
        if not wid:
            return False
        geo = (w, h)
    w, h = geo
    focus_and_search(room, w, h)
    return True


def _txt(v):
    if v is None:
        return ""
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    if hasattr(v, "stdout"):
        v = v.stdout
        return v.decode("utf-8", "replace") if isinstance(v, bytes) else (v or "")
    return str(v)


def _hit_is_wechat(x, y):
    """检查坐标处的窗口是不是微信自己的窗口：返回 (ok, 窗口id, 类名)。"""
    out = _txt(W.sh("xdotool mousemove %d %d; sleep 0.05; xdotool getmouselocation --shell" % (x, y)))
    m = re.search(r"WINDOW=(\d+)", out)
    if not m:
        return False, None, ""
    win = int(m.group(1))
    info = _txt(W.sh("xwininfo -root 2>/dev/null | grep -m1 'Window id'"))
    m = re.search(r"Window id: (0x[0-9a-f]+)", info)
    root_id = int(m.group(1), 16) if m else 0
    if win == root_id:
        return False, win, "root"   # 点在 root 上说明微信根本没被点到
    cls = _txt(W.sh("xprop -id %d WM_CLASS 2>/dev/null" % win))
    low = cls.lower()
    if "wechat" in low and "wechatappex" not in low:
        return True, win, cls.strip()
    # 命中的可能是窗口管理器给微信加的 frame（frame 没有 WM_CLASS），看子树里有没有 wechat
    tree = _txt(W.sh("xwininfo -id %d -tree 2>/dev/null | grep -i -m1 wechat" % win))
    return bool(tree.strip()), win, (cls.strip() or tree.strip())[:80]


def _ensure_foreground(wid, x, y, tries=2):
    """把微信提到前台并确认点击点真的落在微信窗口上。

    之前踩过的坑：一个无名的全屏窗口（openbox frame）覆盖在微信上，
    所有点击/键入都被它吞掉，表现为"发了但没发出去"。
    """
    for i in range(tries + 1):
        W.sh("xdotool windowraise %d; xdotool windowactivate --sync %d; sleep 0.3" % (wid, wid))
        ok, win, cls = _hit_is_wechat(x, y)
        if ok:
            return True, win
        if i == 0:
            # 兜底：重新让 openbox 管理窗口（会重排/重新映射被隐藏的窗口）
            try:
                W.sh("openbox --restart >/dev/null 2>&1; sleep 2.0")
            except Exception:
                pass
    return False, win


def focus_and_search(room, w, h, key=None):
    key = key or W.search_key(room)
    wid, _w, _h = W.focus_main()
    sx, sy = int(w * SEARCH_BOX[0]), int(h * SEARCH_BOX[1])
    ok, _win = _ensure_foreground(wid, sx, sy)
    if not ok:
        raise RuntimeError("gui_occluded: 搜索框位置被其它窗口遮挡")
    W.sh("xdotool mousemove %d %d click 1; sleep 0.35; xdotool key ctrl+a; xdotool key BackSpace; sleep 0.15" % (sx, sy))
    W.type_text(key, 20)
    W.sh("sleep 1.55; xdotool mousemove %d %d click 1; sleep 0.9"
         % (int(w * FIRST_RESULT[0]), int(h * FIRST_RESULT[1])))


def fast_send(room, text, confirm=True, enter=True, preopened=False, retry=1):
    """retry: 发送后消息库未确认时，重发次数（0 表示不重发）。"""
    t0 = time.time()
    mark = {}
    if W.room_denied(room):
        return {"ok": False, "err": "room_in_deny_list", "room": room}
    rids = W.room_ids()
    rid = rids.get(room)
    if not rid:
        return {"ok": False, "err": "room_id_unknown, refuse to send", "room": room}
    wid, w, h = W.focus_main()
    if not wid:
        return {"ok": False, "err": "微信窗口未找到"}
    t_win = time.time()
    if confirm:
        before = _last_ids({room: rid}).get(room, 0)
    if not preopened:
        try:
            focus_and_search(room, w, h)
        except Exception as e:
            return {"ok": False, "err": str(e), "room": room}
    t_open = time.time()
    W.clear_input(w, h)
    W.type_multiline(text, delay=30)
    t_type = time.time()
    time.sleep(0.25)
    if enter:
        W.sh("xdotool key Return; sleep 0.5")
    t_send = time.time()
    res = {"ok": True, "room": room, "win": wid, "geo": [w, h],
           "ms": int((time.time() - t0) * 1000),
           "stage": {"focus": round(t_win - t0, 2), "open": round(t_open - t_win, 2),
                     "type": round(t_type - t_open, 2), "send": round(t_send - t_type, 2)}}
    if confirm:
        ok, lid = _check_new(room, rid, before, text)
        res["verify"] = lid if ok else None
        res["confirm_s"] = round(time.time() - t_send, 2)
        res["total_s"] = round(time.time() - t0, 2)
        if not ok and retry > 0:
            # 复核一次：快照可能滞后
            ok, lid = _check_new(room, rid, before, text, tries=3, delay=0.7)
        if not ok and retry > 0:
            # 窗口被遮挡等偶发情况：重新定位会话后重发一次（此前已复核约 5s 未见入库）
            wid, w, h = W.focus_main()
            focus_and_search(room, w, h)
            W.clear_input(w, h)
            W.type_multiline(text, delay=30)
            time.sleep(0.3)
            W.sh("xdotool key Return; sleep 0.5")
            ok, lid = _check_new(room, rid, before, text, tries=8, delay=0.6)
            res["retried"] = True
            res["verify"] = lid if ok else None
            res["total_s"] = round(time.time() - t0, 2)
        if not ok:
            res["ok"] = False
            res["err"] = "sent_but_unconfirmed"
    return res


def fast_probe(room, text="zq"):
    t0 = time.time()
    wid, w, h = W.focus_main()
    if not wid:
        return {"ok": False, "err": "no_window"}
    focus_and_search(room, w, h)
    W.clear_input(w, h)
    W.type_text(text, 20)
    ok, why = W.verify_room(room, text, tries=1, delay=0)
    W.clear_input(w, h)
    return {"ok": ok, "why": why, "ms": int((time.time() - t0) * 1000)}


if __name__ == "__main__":
    room = sys.argv[1] if len(sys.argv) > 1 else "文件传输助手"
    text = sys.argv[2] if len(sys.argv) > 2 else "测速 %s" % int(time.time() % 10000)
    print(json.dumps(fast_send(room, text), ensure_ascii=False), flush=True)
