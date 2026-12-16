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
from . import content, runtime, settings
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


def norm_text(s):
    """归一化：去空白、去 @ 与零宽字符，用于宽松比对入库消息。"""
    s = s or ""
    s = s.replace("\u2005", "").replace("\u200b", "").replace("\ufeff", "")
    s = s.replace("＠", "@")
    s = re.sub(r"\s+", "", s)
    return s


def _text_match(inbox, text):
    """入库文本与待发文本是否指同一条消息。

    微信入库时可能改写首部（@提及、群昵称前缀、换行），故双向包含比对，
    取 24 字指纹，避免只比开头造成误判。
    """
    a = norm_text(inbox).replace("@", "")
    b = norm_text(text).replace("@", "")
    if not a or not b:
        return False
    if b in a or a in b:
        return True
    k = b[:24]
    return bool(k) and k in a


def _check_new(room, rid, since_id, text, tries=6, delay=2.0):
    """消息库确认：微信 4.x 落库有 8~12 秒延迟，必须按秒级重试才可能拿到 local_id。"""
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
                    t = content.decode(mc)
                    if _text_match(t, text):
                        return True, lid
            except Exception:
                pass
        time.sleep(delay)
    return False, None


INPUT_POS = (0.654, 0.903)

FP_PATH = os.path.join(settings.ensure_var_dir(), "send_fp.json")
FP_WINDOW = 60


def _fp_key(room, text):
    return hashlib.md5((room + "|" + norm_text(text)).encode()).hexdigest()


def _fp_load():
    try:
        with open(FP_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _fp_check(room, text):
    """同群同内容短窗口内是否已发过，用于拦截重试/多实例造成的重复。"""
    hit = _fp_load().get(_fp_key(room, text))
    if hit and time.time() - hit < FP_WINDOW:
        # 注意不能返回 0.0：调用方按真假判断，刚发过的 0.0 会被当成"没发过"
        return max(round(time.time() - hit, 1), 0.1)
    return 0


def _fp_remember(room, text):
    now = time.time()
    d = {k: v for k, v in _fp_load().items() if now - v < 600}
    d[_fp_key(room, text)] = now
    tmp = FP_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f)
        os.replace(tmp, FP_PATH)
    except Exception:
        pass


def input_text(w, h):
    """读取输入框当前内容（全选→复制→读剪贴板）。

    不点击输入框坐标：点空会让焦点离开输入框，ctrl+a 变成全选聊天记录，
    后续读取和"输入框已空"判定都会误判。会话打开后输入框自带焦点。
    """
    try:
        W.sh("printf '' | timeout 2 xclip -selection clipboard -i >/dev/null 2>&1 || true; sleep 0.05",
             timeout=8)
        W.sh("xdotool key --clearmodifiers ctrl+a; sleep 0.1; "
             "xdotool key --clearmodifiers ctrl+c; sleep 0.25", timeout=8)
        out = _txt(W.sh("timeout 2 xclip -selection clipboard -o 2>/dev/null || true", timeout=8))
        # 取消全选状态，避免影响后续输入
        W.sh("xdotool key --clearmodifiers Right; sleep 0.05", timeout=8)
        return out.strip()
    except Exception:
        return ""


def input_empty(w, h):
    """发送后输入框为空，是"回车已生效"最可靠的本地证据。"""
    return input_text(w, h) == ""


def select_all(w, h):
    """在群输入框里选中"所有人"。

    键盘敲 @ 会弹出成员面板，回车选首项；选中后输入框里应出现"所有人"。
    校验不通过就清空重来，退回纯文本，避免 @ 错人。
    """
    try:
        W.clear_input(w, h)
        W.sh("xdotool key at; sleep 1.2")
        W.sh("xdotool key Return; sleep 0.6")
        cur = input_text(w, h)
        if "所有人" in cur:
            return True
        W.clear_input(w, h)
    except Exception:
        pass
    return False


def select_members(w, h, names):
    """在群输入框里逐个 @ 指定成员，返回成功选中的名单。

    做法：敲 @ 唤出成员面板 → 粘贴昵称过滤 → 回车选中 →
    复制输入框内容校验昵称确实变成了 @ 提及。失败的项会把残留文字清掉。
    """
    picked = []
    for nm in names or []:
        nm = (nm or "").strip()
        if not nm:
            continue
        try:
            W.sh("xdotool key --clearmodifiers at; sleep 0.9")
            # 昵称多为中文，xdotool type 在 us keymap 下打不出中文，必须走剪贴板粘贴
            W.type_text(nm, 60)
            W.sh("sleep 1.1; xdotool key --clearmodifiers Return; sleep 0.7")
            cur = input_text(w, h)
            if nm in cur:
                picked.append(nm)
            else:
                W.sh("xdotool key --clearmodifiers ctrl+a; "
                     "xdotool key --clearmodifiers BackSpace; sleep 0.2")
        except Exception:
            pass
    return picked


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
    """定位并打开目标会话：走全键盘 ctrl+f 搜索链路（见 W.goto_room_by_search）。

    旧实现点击搜索框 + 首条结果坐标，GUI 一旦切到收藏页/弹窗/分辨率被改，
    坐标全部点空且不报错，随后消息落进当前会话造成错群。
    """
    wid, w2, h2 = W.goto_room_by_search(room)
    if not wid:
        raise RuntimeError("room_not_located: search panel unavailable")
    return wid, w2, h2


def ensure_target_room(room, w, h, quick=False, tries=2):
    """确认当前打开的会话就是目标群，否则重新定位。

    历史故障：GUI 有模态框/切到收藏页时，点击搜索框与首条结果全部静默失效，
    消息被发进当前会话（错群），而事后确认只看"输入框已空"就误判成功。
    这里用唯一探针做双重校验：
      1) 输入框回读（主）：剪贴板回读能读到探针，说明输入框活着且文字确实进了文本框；
      2) session draft 归属（辅）：session.db 的 draft 有落盘延迟，未落盘不等于发不出去，
         但一旦落盘且不在目标群，就是错群铁证。
    """
    def _probe():
        """写探针，只用于抓"错群"这一种致命情形。

        session.db 的 draft 写入有延迟，读不到 draft 不能判定失败（否则会把
        正常能发的情况全拦下），所以这里只做否定判定：探针出现在别的群 = 定位
        错了，立刻拒发；探针没落盘则放行，由发送后的消息库确认兜底。
        """
        W.clear_input(w, h)
        probe = "zq%d" % (int(time.time() * 10) % 100000)
        W.type_text(probe, 15)
        time.sleep(1.0)
        d = W.drafts() or {}
        uid = W.room_ids().get(room)
        probe_n = norm_text(probe)
        wrong = [k for k, v in d.items() if k != uid and probe_n in norm_text(v)]
        W.clear_input(w, h)
        if wrong:
            return False, "draft_in_other_room"
        if uid and probe_n in norm_text(d.get(uid, "")):
            return True, "draft"
        return True, "unverified"

    if quick:
        ok, why = _probe()
        if ok:
            return True, why
    last = "draft_mismatch"
    for _ in range(max(1, tries)):
        try:
            focus_and_search(room, w, h)
        except Exception as e:
            return False, str(e)
        ok, why = _probe()
        if ok:
            return True, why
        last = why
    return False, "room_not_located:%s" % last


def _find_sent_elsewhere(text, since_ts, exclude_rid):
    """目标群未确认时，扫描其它会话是否出现机器人自己发的同文本消息（错群证据）。"""
    snap = _msg_snapshot()
    if not snap:
        return None
    self_wxid = CFG.get("self_wxid", "")
    try:
        c = sqlite3.connect("file:%s?mode=ro" % snap, uri=True)
        c.text_factory = bytes
        tabs = [r[0].decode() for r in
                c.execute("select name from sqlite_master where type='table' and name like 'Msg_%'")]
        nmap = {}
        for rid_, un in c.execute("select rowid,user_name from Name2Id"):
            nmap[rid_] = un.decode("utf-8", "replace") if isinstance(un, bytes) else str(un)
        skip = _table(exclude_rid)
        for t in tabs:
            if t == skip:
                continue
            try:
                rows = c.execute(
                    "select real_sender_id,message_content,create_time from %s "
                    "order by sort_seq desc limit 20" % t).fetchall()
            except Exception:
                continue
            for rs, mc, ct in rows:
                if ct and since_ts and ct < since_ts:
                    continue
                if nmap.get(rs) != self_wxid:
                    continue
                try:
                    if _text_match(content.decode(mc), text):
                        return t
                except Exception:
                    continue
        c.close()
    except Exception:
        return None
    return None


def fast_send(room, text, confirm=True, enter=True, preopened=False, retry=1, at_all=False,
              at_names=None):
    """retry: 发送后消息库未确认时，重发次数（0 表示不重发）。"""
    t0 = time.time()
    mark = {}
    raw = text  # 去重指纹始终按调用方原始文本计算，不受 @所有人 前缀改写影响
    if W.room_denied(room):
        return {"ok": False, "err": "room_in_deny_list", "room": room}
    if confirm:
        age = _fp_check(room, raw)
        if age:
            return {"ok": True, "room": room, "dedup": 1, "fp_age": age}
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
    if W.modal_dialog() and not W.dismiss_modal():
        return {"ok": False, "err": "modal_dialog_blocking:%s" % W.modal_dialog(), "room": room}
    okr, whyr = ensure_target_room(room, w, h, quick=bool(preopened))
    if not okr:
        return {"ok": False, "err": whyr, "room": room, "stage": "locate"}
    t_open = time.time()
    W.clear_input(w, h)
    mentioned = []
    if at_all and not select_all(w, h):
        text = "@所有人\n" + text
    if at_names:
        mentioned = select_members(w, h, list(at_names))
        if mentioned:
            # 真 @ 已插入，正文里的同名 "@名字" 去掉 @，避免重复
            for nm in mentioned:
                text = text.replace("@" + nm, nm)
            text = "\n" + text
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
    if mentioned:
        res["at"] = mentioned
    if confirm:
        ok, lid = _check_new(room, rid, before, text, tries=5, delay=1.5)
        res["verify"] = lid if ok else None
        if not ok:
            # 消息库快照可能滞后：以输入框为准判断回车是否生效
            if input_empty(w, h):
                wrong = _find_sent_elsewhere(text, int(t0) - 5, rid)
                if wrong:
                    res["ok"] = False
                    res["err"] = "misrouted"
                    res["misrouted_to"] = wrong
                    res["confirm_s"] = round(time.time() - t_send, 2)
                    res["total_s"] = round(time.time() - t0, 2)
                    return res
                ok = True
                res["verified_by"] = "input_empty"
            elif retry > 0:
                # 文本仍在输入框：只补一次回车，绝不重打，避免重复发送
                W.sh("xdotool key Return; sleep 0.6")
                res["retried_enter"] = 1
                ok, lid = _check_new(room, rid, before, text, tries=6, delay=0.6)
                if not ok and input_empty(w, h):
                    wrong = _find_sent_elsewhere(text, int(t0) - 5, rid)
                    if wrong:
                        res["ok"] = False
                        res["err"] = "misrouted"
                        res["misrouted_to"] = wrong
                        res["total_s"] = round(time.time() - t0, 2)
                        return res
                    ok = True
                    res["verified_by"] = "input_empty_after_enter"
                res["verify"] = lid if ok else None
        res["confirm_s"] = round(time.time() - t_send, 2)
        res["total_s"] = round(time.time() - t0, 2)
        if not ok:
            res["ok"] = False
            res["err"] = "sent_but_unconfirmed"
            res["input_still_has_text"] = bool(input_text(w, h))
        else:
            _fp_remember(room, raw)
    else:
        _fp_remember(room, raw)
    return res


def fast_probe(room, text="zq"):
    t0 = time.time()
    wid, w, h = W.focus_main()
    if not wid:
        return {"ok": False, "err": "no_window"}
    ok, why = ensure_target_room(room, w, h)
    return {"ok": ok, "why": why, "ms": int((time.time() - t0) * 1000)}


if __name__ == "__main__":
    room = sys.argv[1] if len(sys.argv) > 1 else "文件传输助手"
    text = sys.argv[2] if len(sys.argv) > 2 else "测速 %s" % int(time.time() % 10000)
    print(json.dumps(fast_send(room, text), ensure_ascii=False), flush=True)
