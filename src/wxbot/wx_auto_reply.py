#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微信群 @ 自动回复守护。

流程：轮询微信消息库（解密快照）→ 命中 @机器人 → 生成回复 → 发送。
监听群、机器人昵称、轮询间隔均在 config/config.json 配置。
启动与退出时向监听群广播在线状态（notify_on_start / notify_on_stop）。
"""
import hashlib
import json
import os
import signal
import sqlite3
import sys
import threading
import time

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    __package__ = "wxbot"

from . import notify, runtime, settings
from .wal_apply import build_snapshot

CFG = settings.load()
VAR = settings.ensure_var_dir()
KEY = CFG["db_key"]
DB_REL = "message/message_0.db"
LIVE = os.path.join(VAR, "live_msg")
SNAP = os.path.join(LIVE, "msg_snap.db")
STATE = os.path.join(VAR, "auto_reply_state.json")
LOG = os.path.join(VAR, "auto_reply.log")
SELF = CFG["self_wxid"]
BOT = CFG["bot_name"]
ROOMS = dict(CFG["reply_rooms"])
POLL = int(CFG["poll_seconds"])
AI_TIMEOUT = int(CFG["ai_timeout"])

_stop = threading.Event()


def log(*a):
    line = time.strftime("%F %T ") + " ".join(str(x) for x in a)
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def pull():
    n = runtime.pull_db(DB_REL, os.path.join(LIVE, "message_0.db"), suffixes=("", "-wal"), timeout=60)
    return n >= 1


def snapshot():
    base = os.path.join(LIVE, "message_0.db")
    try:
        with open(base, "rb") as f:
            salt = f.read(16)
        build_snapshot(base, base + "-wal", runtime.derive_key(salt, KEY), SNAP)
        return os.path.exists(SNAP)
    except Exception as e:
        log("snapshot fail", repr(e))
        return False


def load_state():
    try:
        return json.load(open(STATE))
    except Exception:
        return {"seen": {}, "replied": []}


def save_state(st):
    st["replied"] = st.get("replied", [])[-500:]
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, STATE)


def new_msgs(st):
    """返回 [(room, local_id, text, sender)]"""
    c = sqlite3.connect("file:%s?mode=ro" % SNAP, uri=True)
    c.text_factory = bytes
    out = []
    for room, uname in ROOMS.items():
        tbl = "Msg_" + hashlib.md5(uname.encode()).hexdigest()
        try:
            rows = list(c.execute("select local_id,local_type,real_sender_id,message_content,create_time "
                                  "from %s order by sort_seq desc limit 20" % tbl))
        except Exception as e:
            log("skip", room, e)
            continue
        if not rows:
            continue
        maxid = max(r[0] for r in rows)
        last = st["seen"].get(room)
        if last is None:
            st["seen"][room] = maxid
            log("init", room, "last_local_id=", maxid)
            continue
        cand = [r for r in rows if r[0] > last]
        st["seen"][room] = maxid
        cand.sort(key=lambda r: r[0])
        for lid, lt, rs, mc, ct in cand:
            if lt != 1:
                continue
            try:
                txt = mc.decode("utf-8", "replace") if isinstance(mc, bytes) else str(mc)
            except Exception:
                continue
            out.append((room, lid, txt, rs))
    c.close()
    return out


def sender_name(rid):
    try:
        c = sqlite3.connect("file:%s?mode=ro" % SNAP, uri=True)
        c.text_factory = bytes
        r = c.execute("select user_name from Name2Id where rowid=?", (rid,)).fetchone()
        c.close()
        return r[0].decode() if r and isinstance(r[0], bytes) else (r[0] if r else "")
    except Exception:
        return ""


_ai = None


def gen_reply(text):
    """优先生成 AI 回复（带联网工具），失败退回规则应答。"""
    body = text.split("\n", 1)[1] if "\n" in text else text
    body = body.replace("@" + BOT, "").strip()
    if not body:
        return "在，请说"
    global _ai
    if _ai is None:
        try:
            from . import ai_reply
            _ai = ai_reply
            log("ai_reply loaded")
        except Exception as e:
            log("ai import fail:", repr(e))
            _ai = False
    if _ai:
        box = {}

        def _run():
            try:
                box["r"] = _ai.make_reply(body)
            except Exception as e:
                box["e"] = e

        th = threading.Thread(target=_run, daemon=True)
        th.start()
        th.join(timeout=AI_TIMEOUT)
        if th.is_alive():
            log("ai timeout %.1fs, fallback rule" % AI_TIMEOUT)
        else:
            if box.get("e"):
                log("ai err:", repr(box["e"]))
            ok, r = (box.get("r") or (False, None))
            if ok and r:
                return str(r)[:900]
            log("ai no-answer ok=%s" % ok)
    return rule_reply(text)


def rule_reply(text):
    body = text
    if "\n" in body:
        body = body.split("\n", 1)[1]
    body = body.replace("@" + BOT, "").strip()
    if not body:
        return "我在，收到你的 @。"
    if "测试" in body or "在吗" in body or "在么" in body:
        return "在。收到你的消息，自动回复已生效。"
    if len(body) > 80:
        body = body[:80] + "…"
    return "收到：「%s」。这条是自动回复，具体内容我稍后看。" % body


_warm = {"room": None, "t": 0.0, "ok": False}


def prewarm(room):
    """并行预热：先把会话打开，省掉发送时的定位时间"""
    global _warm
    try:
        from . import fast_send as FS
        wid, w, h = FS.W.focus_main()
        if wid and FS.open_only(room, wid, (w, h)):
            _warm = {"room": room, "t": time.time(), "ok": True}
    except Exception as e:
        log("prewarm err", repr(e))


def send(room, text, at_all=False):
    try:
        from . import fast_send as FS
        pre = _warm.get("ok") and _warm.get("room") == room and (time.time() - _warm.get("t", 0)) < 8
        r = FS.fast_send(room, text, confirm=True, preopened=pre, at_all=at_all)
        if r.get("ok"):
            return json.dumps({"ok": True, "fast": 1, "verify": r.get("verify"),
                               "dedup": r.get("dedup"), "by": r.get("verified_by"),
                               "total_s": r.get("total_s"), "pre": bool(pre)}, ensure_ascii=False)
        if r.get("err") == "sent_but_unconfirmed":
            log("SEND-UNCONFIRMED", room, json.dumps(r, ensure_ascii=False)[:180])
            # 输入框已清空说明回车生效，只是消息库没回查到，绝不能重发
            if not r.get("input_still_has_text"):
                return json.dumps({"ok": True, "fast": 1, "unconfirmed": 1}, ensure_ascii=False)
        log("fast fail, fallback gui", json.dumps(r, ensure_ascii=False)[:180])
    except Exception as e:
        log("fast err", repr(e))
    import urllib.request
    data = json.dumps({"room": room, "text": text}, ensure_ascii=False).encode()
    req = urllib.request.Request(CFG["send_url"], data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return r.read().decode()
    except Exception as e:
        return "ERR %s" % e


def _on_signal(signum, frame):
    log("signal", signum, "-> shutdown")
    _stop.set()


def announce(kind):
    if kind == "start" and not CFG.get("notify_on_start"):
        return
    if kind == "stop":
        if not CFG.get("notify_on_stop"):
            return
        # ops.stop 已经广播过下线，这里不再重复发
        flag = os.path.join(VAR, "DAEMON_OFF")
        try:
            if os.path.exists(flag) and time.time() - os.path.getmtime(flag) < 120:
                return
        except Exception:
            pass
    try:
        res = notify.lifecycle(kind)
        log("NOTIFY", kind, json.dumps(res, ensure_ascii=False)[:220])
    except Exception as e:
        log("NOTIFY-ERR", kind, repr(e))


def main():
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    log("auto-reply start pid=%d rooms=%s bot=%s mode=%s"
        % (os.getpid(), list(ROOMS), BOT, CFG["mode"]))
    st = load_state()
    threading.Thread(target=announce, args=("start",), daemon=True).start()
    while not _stop.is_set():
        try:
            if pull() and snapshot():
                for room, lid, txt, rs in new_msgs(st):
                    if _stop.is_set():
                        break
                    who = sender_name(rs)
                    if who == SELF:
                        continue
                    if ("@" + BOT) not in txt and ("@%s " % BOT) not in txt and ("@%s\u2005" % BOT) not in txt:
                        continue
                    rid = "%s:%s" % (room, lid)
                    replied = st.setdefault("replied", [])
                    if rid in replied:
                        continue
                    # 先登记再发送：进程中途被杀也不会对同一条消息重复回复
                    replied.append(rid)
                    save_state(st)
                    th = threading.Thread(target=prewarm, args=(room,), daemon=True)
                    th.start()
                    reply = None
                    try:
                        from . import scheduler
                        reply = scheduler.handle_message(txt, room, send=send, log=log, who=who)
                    except Exception as e:
                        log("SCHED-CMD-ERR", repr(e))
                    if not reply:
                        reply = gen_reply(txt)
                    th.join(timeout=6)
                    log("HIT", room, lid, who, repr(txt[:60]))
                    res = send(room, reply)
                    log("SEND", room, res[:200])
                    if '"ok": true' not in res and '"ok":true' not in res:
                        try:
                            replied.remove(rid)
                        except ValueError:
                            pass
                        save_state(st)
                        log("RETRY-LATER", room, lid)
                save_state(st)
        except Exception as e:
            log("ERR", repr(e))
        try:
            from . import scheduler
            scheduler.tick(log=log, send=send)
        except Exception as e:
            log("SCHED-ERR", repr(e))
        _stop.wait(POLL)
    save_state(st)
    announce("stop")
    log("auto-reply stopped")


if __name__ == "__main__":
    main()
