#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微信群 @ 自动回复守护。

流程：轮询微信消息库（解密快照）→ 命中 @机器人 → 生成回复 → 发送。
监听群、机器人昵称、轮询间隔均在 config/config.json 配置。
启动与退出时向监听群广播在线状态（notify_on_start / notify_on_stop）。
"""
import fcntl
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

from . import content, memory, names, notify, runtime, settings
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
    """返回 [(room, local_id, text, sender, create_time)]"""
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
            # 冷启动：把最近 20 条当作记忆底料入库，不触发回复
            for lid, lt, rs, mc, ct in sorted(rows, key=lambda r: r[0]):
                if lt != 1:
                    continue
                try:
                    t0 = content.strip_prefix(content.decode(mc))
                except Exception:
                    continue
                nm = sender_name(rs)
                memory.record(room, lid, nm, names.display(nm, SELF, BOT), t0, ct)
            continue
        cand = [r for r in rows if r[0] > last]
        st["seen"][room] = maxid
        cand.sort(key=lambda r: r[0])
        for lid, lt, rs, mc, ct in cand:
            if lt != 1:
                continue
            try:
                txt = content.strip_prefix(content.decode(mc))
            except Exception:
                continue
            out.append((room, lid, txt, rs, ct))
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


def gen_reply(text, room=""):
    """优先生成 AI 回复（带联网工具 + 群记忆上下文），失败退回规则应答。"""
    body = text.split("\n", 1)[1] if "\n" in text else text
    body = body.replace("@" + BOT, "").strip()
    if not body:
        return "在，请说"
    ctx = ""
    if room:
        try:
            from . import recall
            ctx = recall.build_context(room, body)
        except Exception as e:
            log("mem-ctx fail", repr(e))
            try:
                ctx = memory.build_context(room, body)
            except Exception:
                ctx = ""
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
                box["r"] = _ai.make_reply(body, chat_log=ctx)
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
    """已停用：并行打开会话会与发送流程抢同一套 GUI 坐标。

    历史故障（2026-12-15 11:14）：prewarm 打开的会话与 fast_send 实际所在会话不一致，
    消息被发进另一个群（43188849635@chatroom），日志却记为发送成功。
    现在统一由 fast_send.ensure_target_room() 串行定位并用 draft 归属强校验。
    """
    global _warm
    _warm = {"room": None, "t": 0.0, "ok": False}


def _mem_bot(room, text):
    """把机器人自己的发言也写进记忆，便于后续追问时衔接。"""
    try:
        memory.record(room, -(int(time.time() * 1000) % 1000000000), SELF, BOT, text, is_bot=True)
    except Exception:
        pass


def backfill(limit=200):
    """把快照里最近的消息补进记忆库（只新增，不改动已有记录），返回各群新增条数。"""
    out = {}
    try:
        c = sqlite3.connect("file:%s?mode=ro" % SNAP, uri=True)
        c.text_factory = bytes
        nmap = {}
        try:
            for rid, un in c.execute("select rowid,user_name from Name2Id"):
                nmap[rid] = un.decode("utf-8", "replace") if isinstance(un, bytes) else str(un)
        except Exception:
            pass
        for room, uname in ROOMS.items():
            tbl = "Msg_" + hashlib.md5(uname.encode()).hexdigest()
            try:
                rows = list(c.execute(
                    "select local_id,local_type,real_sender_id,message_content,create_time "
                    "from %s order by sort_seq desc limit ?" % tbl, (int(limit),)))
            except Exception as e:
                log("backfill skip", room, e)
                continue
            n = 0
            for lid, lt, rs, mc, ct in sorted(rows, key=lambda r: r[0]):
                if lt != 1:
                    continue
                try:
                    txt = content.strip_prefix(content.decode(mc))
                except Exception:
                    continue
                nm = nmap.get(rs, "")
                if memory.record(room, lid, nm, names.display(nm, SELF, BOT), txt, ct):
                    n += 1
            out[room] = n
        c.close()
    except Exception as e:
        log("backfill err", repr(e))
    return out


def send(room, text, at_all=False, at_names=None):
    try:
        from . import fast_send as FS
        pre = False  # 预热快路径已停用，必须每次强校验会话归属
        r = FS.fast_send(room, text, confirm=True, preopened=pre, at_all=at_all, at_names=at_names)
        if r.get("ok"):
            _mem_bot(room, text)
            return json.dumps({"ok": True, "fast": 1, "verify": r.get("verify"),
                               "dedup": r.get("dedup"), "by": r.get("verified_by"),
                               "total_s": r.get("total_s"), "pre": bool(pre),
                               "at": r.get("at")}, ensure_ascii=False)
        if r.get("err") == "sent_but_unconfirmed":
            log("SEND-UNCONFIRMED", room, json.dumps(r, ensure_ascii=False)[:180])
            # 输入框已清空说明回车生效，只是消息库没回查到，绝不能重发
            if not r.get("input_still_has_text"):
                _mem_bot(room, text)
                return json.dumps({"ok": True, "fast": 1, "unconfirmed": 1}, ensure_ascii=False)
        if str(r.get("err", "")).startswith(("misrouted", "room_not_located",
                                             "modal_dialog_blocking", "gui_occluded")):
            # 这类失败是"没发到目标群"，绝不能再走旧 GUI 链路重发（会重复错发）
            log("SEND-ABORT", room, json.dumps(r, ensure_ascii=False)[:200])
            return json.dumps({"ok": False, "err": r.get("err"),
                               "misrouted_to": r.get("misrouted_to")}, ensure_ascii=False)
        log("fast fail, fallback gui", json.dumps(r, ensure_ascii=False)[:180])
    except Exception as e:
        log("fast err", repr(e))
    import urllib.request
    data = json.dumps({"room": room, "text": text}, ensure_ascii=False).encode()
    req = urllib.request.Request(CFG["send_url"], data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            out = r.read().decode()
        if '"ok"' in out:
            _mem_bot(room, text)
        return out
    except Exception as e:
        return "ERR %s" % e


_con = {"t": 0.0, "busy": False}


def maybe_summarize():
    """后台巩固：增量切段抽事实；凌晨 3 点那一轮全量追平。失败静默。"""
    if _con["busy"] or time.time() - _con["t"] < 600:
        return
    _con["busy"] = True
    _con["t"] = time.time()
    deep = time.localtime().tm_hour == 3

    def _run():
        try:
            from . import ai_reply, recall
            for room in list(ROOMS):
                try:
                    for _ in range(8 if deep else 1):
                        n = recall.consolidate(room, ai_reply.extract, log=log, budget=120)
                        if n == 0:
                            break
                except Exception as e:
                    log("mem-con fail", room, repr(e))
        finally:
            _con["busy"] = False

    threading.Thread(target=_run, daemon=True).start()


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
    # 单实例锁：supervisor、init 脚本、手工启动可能各拉一份，双进程会互相推进 seen 游标
    # 并抢 GUI 坐标，导致"消息被另一个进程吞掉"、"重复回复"。拿不到锁直接退出。
    lock_path = os.path.join(VAR, ".auto_reply.lock")
    _lk = open(lock_path, "w")
    try:
        fcntl.flock(_lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another auto-reply alive (pid=%d), exit" % os.getpid())
        return
    _lk.write(str(os.getpid()))
    _lk.flush()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    log("auto-reply start pid=%d rooms=%s bot=%s mode=%s"
        % (os.getpid(), list(ROOMS), BOT, CFG["mode"]))
    st = load_state()
    threading.Thread(target=names.build, daemon=True).start()
    threading.Thread(target=announce, args=("start",), daemon=True).start()
    while not _stop.is_set():
        try:
            if pull() and snapshot():
                for room, lid, txt, rs, ct in new_msgs(st):
                    if _stop.is_set():
                        break
                    who = sender_name(rs)
                    if who == SELF:
                        continue
                    # 所有群消息先入记忆库（不只是 @ 机器人的），供后续按需检索
                    try:
                        memory.record(room, lid, who, names.display(who, SELF, BOT), txt, ct)
                    except Exception as e:
                        log("mem-rec fail", repr(e))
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
                        reply = gen_reply(txt, room)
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
        try:
            maybe_summarize()
        except Exception as e:
            log("MEM-ERR", repr(e))
        _stop.wait(POLL)
    save_state(st)
    announce("stop")
    log("auto-reply stopped")


if __name__ == "__main__":
    main()
