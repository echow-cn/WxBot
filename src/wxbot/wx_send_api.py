#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微信发送接口服务 v2（带会话归属校验，杜绝错发）

对外：HTTP 协议调用
  POST /send  {"room": "群名", "text": "内容"}   -> {"ok": true, "verify": "draft@..."}
  POST /probe {"room": "群名"}
  GET  /health
内部：X11 XTEST 注入文本 → 读取 session.db 的 draft 字段校验"当前会话是否为目标会话"
     校验通过才按回车发送；不通过则清空重试，三次失败直接拒绝发送（绝不会发错群）。
"""
import base64
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import runtime, settings
from .wal_apply import build_snapshot

CFG = settings.load()
CT = CFG["container"]
DISP = CFG["display"]
ROOM = CFG.get("default_room") or next(iter(CFG["reply_rooms"]))
PORT = int(CFG["send_port"])
LOCK = threading.Lock()

KEY = CFG["db_key"]
DB_BASE = CFG["data_dir"] + "/"
DB_REL = "session/session.db"
LIVE = os.path.join(settings.ensure_var_dir(), "live_send")
WG = os.environ.get("WXBOT_WATCH_GROUPS") or os.path.join(settings.ROOT, "config", "watch_groups.json")
DEVNULL = subprocess.DEVNULL

FIXED_IDS = {"文件传输助手": "filehelper"}

# 禁发名单：默认空（全部放开），config.deny_rooms / 环境变量 WX_DENY_ROOMS=群名1,群名2
DENY_ROOMS = set(x.strip() for x in CFG.get("deny_rooms", []) if x.strip())


def room_denied(room):
    r = (room or "").strip()
    if r in DENY_ROOMS:
        return True
    for d in DENY_ROOMS:
        if d and (d in r or r in d):
            return True
    return False


def sh(script, timeout=45):
    return runtime.sh(script, timeout)


# ---------------- 窗口 ----------------

def pick_window():
    r = sh("xdotool search --onlyvisible --name '微信|Weixin' 2>/dev/null || true")
    ids = [int(x) for x in r.stdout.split() if x.strip().isdigit()]
    main_win = None
    for wid in ids:
        cls = sh("xprop -id %d WM_CLASS 2>/dev/null" % wid).stdout.lower()
        # 只认真实客户端窗口：WM_CLASS 必须含 wechat，且不是 WeChatAppEx 内嵌浏览器
        if "wechat" not in cls or "wechatappex" in cls:
            continue
        g = sh("xdotool getwindowgeometry --shell %d" % wid)
        w = h = 0
        for line in g.stdout.splitlines():
            if line.startswith("WIDTH="):
                w = int(line.split("=")[1])
            elif line.startswith("HEIGHT="):
                h = int(line.split("=")[1])
        if w > 500 and h > 400 and (main_win is None or w * h > main_win[1]):
            main_win = (wid, w * h, w, h)
    if main_win:
        return main_win[0], main_win[2], main_win[3]
    return None, 0, 0


def appex_windows():
    out = []
    r = sh("xdotool search --onlyvisible --name '微信|Weixin' 2>/dev/null || true")
    for x in r.stdout.split():
        if not x.strip().isdigit():
            continue
        wid = int(x)
        cls = sh("xprop -id %d WM_CLASS 2>/dev/null" % wid).stdout
        if "wechatappex" in cls.lower():
            out.append(wid)
    return out


def modal_dialog():
    """检测微信主窗口上的模态对话框（Openbox frame 内的袖珍 wechat 子窗口）。

    "退出登录确认""切换账号"等模态框会吞掉所有点击与键盘输入，让搜索定位和
    输入全部静默失效，最终把消息发到当前会话（错群）。返回窗口行描述或 None。
    """
    r = sh("xwininfo -root -tree 2>/dev/null")
    for line in (r.stdout or "").splitlines():
        if '("wechat"' not in line and '("com.tencent.wechat"' not in line:
            continue
        m = re.search(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", line)
        if not m:
            continue
        dw, dh = int(m.group(1)), int(m.group(2))
        if 100 <= dw <= 700 and 80 <= dh <= 500:
            return line.strip()
    return None


def dismiss_modal():
    """按 Esc 关闭模态框；返回是否已无模态框。"""
    for _ in range(2):
        if not modal_dialog():
            return True
        sh("xdotool key --clearmodifiers Escape; sleep 0.8")
    return modal_dialog() is None


def focus_main():
    for w in appex_windows():
        # 内嵌浏览器/小程序窗口在 Openbox 下 minimize 常无效，会盖住主窗口并抢焦点，
        # 必须 unmap 才真正让出屏幕；用户再点小程序时微信会重建该窗口。
        sh("xdotool windowunmap %d 2>/dev/null || true; xdotool windowminimize %d 2>/dev/null || true" % (w, w))
    # 同名但不是真实客户端的窗口（内嵌网页 WM_CLASS 可能为空）全部下沉/最小化
    keep, _w, _h = pick_window()
    if keep:
        r = sh("xdotool search --onlyvisible --name '微信|Weixin' 2>/dev/null || true")
        for x in r.stdout.split():
            if not x.strip().isdigit():
                continue
            wid = int(x)
            if wid == keep:
                continue
            cls = sh("xprop -id %d WM_CLASS 2>/dev/null" % wid).stdout.lower()
            if "wechat" in cls and "wechatappex" not in cls and wid != keep:
                continue
            sh("xdotool windowminimize %d 2>/dev/null || true" % wid)
    wid, w, h = pick_window()
    if wid:
        # windowactivate 只改 WM 的激活状态，X 层的输入焦点仍可能留在别的窗口，
        # 导致后续 ctrl+f / ctrl+v 等按键全部被丢弃（表现为"消息没发出去"）。
        # 必须显式 windowfocus 设置输入焦点。
        sh("xdotool windowraise %d; xdotool windowactivate --sync %d; "
           "xdotool windowfocus %d; sleep 0.3" % (wid, wid, wid))
    return wid, w, h


# ---------------- 输入 ----------------

def type_text(text, delay=35):
    """剪贴板粘贴输入：中文/表情比 xdotool type 稳定，速度也更快。

    实测：`printf | xclip -i` 前台管道会立刻 fork 出常驻进程后返回（约 5ms），
    若改用 setsid/后台 & 反而会被 subprocess 等待导致几十秒阻塞，故保持前台管道。
    """
    if not text:
        return
    b = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return sh("printf '%%s' '%s' | base64 -d | xclip -selection clipboard -i >/dev/null 2>&1; "
              "sleep 0.35; xdotool key --clearmodifiers ctrl+v; sleep 0.25" % b)


def type_multiline(text, delay=35):
    """整段一次性粘贴（微信输入框保留换行），避免逐行多次粘贴导致串行等待。"""
    if not text:
        return
    if "\n" not in text:
        return type_text(text, delay)
    lines = text.split("\n")
    # shift+Return 换行：只在单行之间需要；整段直接粘贴即可
    return type_text(text, delay)




def search_key(room):
    t = re.sub(r"[\[\]()（）【】《》<>{}、,，.。!！?？:：;；\s]+", "|", room or "")
    t = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]", "", t)
    parts = [x for x in t.split("|") if x.strip()]
    if not parts:
        return (room or "").strip()
    return max(parts, key=len)


# ---------------- 会话归属校验（session.db draft） ----------------

def room_ids():
    m = dict(FIXED_IDS)
    try:
        data = json.load(open(WG, encoding="utf-8"))
        items = data if isinstance(data, list) else (data.get("groups") or data.get("rooms") or [])
        for it in items:
            if isinstance(it, dict) and it.get("name") and it.get("id"):
                m[it["name"]] = it["id"]
    except Exception as e:
        print("watch_groups load fail:", e, flush=True)
    return m


def _draft_db():
    os.makedirs(LIVE, exist_ok=True)
    dst = os.path.join(LIVE, "session.db")
    runtime.pull_db(DB_REL, dst, suffixes=("", "-wal"))
    salt = open(dst, "rb").read(16)
    enc = runtime.derive_key(salt, KEY)
    snap = os.path.join(LIVE, "snap.db")
    build_snapshot(dst, dst + "-wal", enc, snap)
    return sqlite3.connect(snap)


def drafts():
    try:
        c = _draft_db()
        return {u: (d or "") for u, d in c.execute(
            "select username, draft from SessionTable where draft is not null and length(draft)>0")}
    except Exception as e:
        print("drafts fail:", type(e).__name__, e, flush=True)
        return None


def norm(s):
    return re.sub(r"\s+", "", s or "")


def verify_room(room, text, tries=3, delay=1.2):
    uid = room_ids().get(room)
    target = norm(text)
    for i in range(tries):
        if i:
            time.sleep(delay)
        d = drafts()
        if d is None:
            continue
        if not uid:
            return False, "unknown_room_id:%s" % room
        cur = norm(d.get(uid, ""))
        if cur and (cur == target or target in cur):
            return True, "draft@%s" % uid
    return False, "draft_mismatch"


# ---------------- 发送 ----------------

def input_xy(w, h):
    """输入框落点：靠右侧、贴近窗口底部（不同分辨率下比固定比例更稳）"""
    return int(w * 0.78), max(int(h * 0.955), h - 38)


def clear_input(w, h):
    """清空输入框：纯键盘操作（会话打开后输入框自带焦点）。

    不再点击 input_xy 坐标——坐标点不中会让焦点跑到聊天区，
    之后所有按键被丢弃，是"发了但没发出去"的常见诱因。
    """
    sh("xdotool key --clearmodifiers ctrl+a; sleep 0.12; "
       "xdotool key --clearmodifiers BackSpace; sleep 0.3")


SEARCH_X = 0.10
SEARCH_Y = 0.065


def _find_main():
    """优先选真正的微信客户端主窗口（排除 WeChatAppEx 内嵌浏览器）"""
    best = None
    r = sh("xdotool search --onlyvisible --name '微信|Weixin' 2>/dev/null || true")
    for x in r.stdout.split():
        if not x.strip().isdigit():
            continue
        wid = int(x)
        cls = sh("xprop -id %d WM_CLASS 2>/dev/null" % wid).stdout.lower()
        if "wechat" not in cls or "wechatappex" in cls:
            continue
        g = sh("xdotool getwindowgeometry --shell %d" % wid).stdout
        w = h = 0
        for line in g.splitlines():
            if line.startswith("WIDTH="):
                w = int(line.split("=")[1])
            elif line.startswith("HEIGHT="):
                h = int(line.split("=")[1])
        if w > 500 and h > 400:
            if best is None or w * h > best[1]:
                best = (wid, w * h, w, h)
    if best:
        return best[0], best[2], best[3]
    return None, 0, 0


def goto_room_by_search(room):
    """用全局搜索定位会话，返回 (wid, w, h)，失败返回 (None,0,0)。

    全键盘链路：windowfocus 拿焦点 → ctrl+f 唤起搜索 → 粘贴关键词 → Return 打开首条结果。
    不再使用 `xdotool key --window`（XSendEvent 合成事件微信/Qt 会直接丢弃）
    也不再点击搜索框/首条结果坐标（分辨率、弹窗、收藏页都会让坐标漂移点空）。
    关键词若误写进会话输入框，用 draft 守卫立即清掉，绝不误发。
    """
    key = search_key(room)
    wid, w, h = focus_main()
    if not wid:
        return None, 0, 0
    uid = room_ids().get(room)
    before = norm((drafts() or {}).get(uid, ""))
    sh("xdotool key --clearmodifiers ctrl+f; sleep 1.0")
    clear_input(w, h)
    type_text(key, 55)
    # 中文搜索命中要联网/查本地库，结果列表出现得比英文慢，等待不足时 Return 会落空
    time.sleep(3.5)
    now = norm((drafts() or {}).get(uid, ""))
    if now != before and norm(key) and norm(key) in now:
        # 搜索面板没打开，关键词落进了会话输入框，立即清掉避免误发
        print("goto_room_by_search: keyword fell into composer, aborted room=%r" % room, flush=True)
        clear_input(w, h)
        return None, 0, 0
    sh("xdotool key --clearmodifiers Down; sleep 0.4; "
       "xdotool key --clearmodifiers Return; sleep 2.5")
    return wid, w, h


def locate_room(room, probe, w, h):
    """用全局搜索定位会话 + draft 校验，确认当前会话就是目标会话。
    返回 (ok, None)。绝不依赖截图/OCR，也不依赖列表行坐标。"""
    for attempt in range(3):
        wid, w2, h2 = goto_room_by_search(room)
        if not wid:
            return False, None
        w, h = w2, h2
        clear_input(w, h)
        type_text(probe, 40)
        time.sleep(1.2)
        ok, why = verify_room(room, probe, tries=8, delay=2.0)
        if ok:
            return True, None
        clear_input(w, h)
        print("locate_room miss: room=%r attempt=%d" % (room, attempt + 1), flush=True)
        for x in appex_windows():
            sh("xdotool windowminimize %d 2>/dev/null || true" % x)
        time.sleep(0.4)
    return False, None


def open_room(room, tries=3):
    key = search_key(room)
    wid = w = h = None
    for _ in range(max(1, tries)):
        wid, w, h = focus_main()
        if not wid:
            return None, 0, 0
        sh("xdotool mousemove %d %d click 1; sleep 1.1" % (int(w * 0.10), int(h * 0.199)))
        sh("xdotool mousemove %d %d click 1; sleep 0.5" % (int(w * 0.10), int(h * 0.065)))
        sh("xdotool key --repeat 30 BackSpace; sleep 0.25")
        type_text(key, 45)
        sh("sleep 1.6; xdotool key Tab; sleep 0.6; xdotool key Return; sleep 2.0")
        if not appex_windows():
            return wid, w, h
        print("open_room retry: appex appeared, key=%r" % key, flush=True)
        sh("xdotool key Escape 2>/dev/null; sleep 0.3")
    return wid, w, h


def do_send(room, text, enter=True, switch=True):
    t0 = time.time()
    if room_denied(room):
        return {"ok": False, "err": "room_in_deny_list", "room": room}
    if not room_ids().get(room):
        return {"ok": False, "err": "room_id_unknown, refuse to send", "room": room}
    wid, w, h = focus_main()
    if not wid:
        return {"ok": False, "err": "微信窗口未找到"}
    probe = "zq%d" % (int(time.time()) % 100000)
    ok, row = locate_room(room, probe, w, h)
    if not ok:
        return {"ok": False, "err": "room not located, refused to send", "room": room,
                "ms": int((time.time() - t0) * 1000)}
    # 已确认在目标会话，替换为真实内容
    clear_input(w, h)
    type_multiline(text)
    time.sleep(1.5)
    ok2, why = verify_room(room, text, tries=8, delay=2.0)
    if not ok2:
        clear_input(w, h)
        return {"ok": False, "err": "text not verified, refused to send",
                "why": why, "room": room, "ms": int((time.time() - t0) * 1000)}
    if enter:
        sh("xdotool key Return; sleep 0.9")
    return {"ok": True, "win": wid, "geo": [w, h], "row": row, "verify": why,
            "ms": int((time.time() - t0) * 1000)}


def probe(room):
    t0 = time.time()
    if room_denied(room):
        return {"ok": False, "err": "room_in_deny_list", "room": room}
    wid, w, h = focus_main()
    if not wid:
        return {"ok": False, "err": "微信窗口未找到"}
    probe_txt = "zq%d" % (int(time.time()) % 100000)
    ok, row = locate_room(room, probe_txt, w, h)
    clear_input(w, h)
    return {"ok": bool(ok), "win": wid, "row": row, "in_room": ok,
            "ms": int((time.time() - t0) * 1000)}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.path.startswith("/health"):
            wid, w, h = pick_window()
            self._json({"ok": bool(wid), "win": wid, "geo": [w, h], "room": ROOM,
                        "rooms": [r for r in room_ids().keys() if not room_denied(r)],
                        "denied": sorted(DENY_ROOMS)})
        else:
            self._json({"ok": False, "err": "not found"}, 404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            payload = {}
        room = (payload.get("room") or ROOM).strip()
        try:
            if self.path.startswith("/send"):
                text = payload.get("text") or ""
                if not text.strip():
                    self._json({"ok": False, "err": "empty text"}, 400)
                    return
                with LOCK:
                    res = do_send(room, text, bool(payload.get("enter", True)),
                                  bool(payload.get("switch", True)))
                self._json(res)
            elif self.path.startswith("/probe"):
                with LOCK:
                    self._json(probe(room))
            else:
                self._json({"ok": False, "err": "not found"}, 404)
        except Exception as e:
            self._json({"ok": False, "err": "%s: %s" % (type(e).__name__, e)}, 500)


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print("wx_send_api v2 listening 127.0.0.1:%d ct=%s rooms=%s"
          % (PORT, CT, list(room_ids().keys())), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
