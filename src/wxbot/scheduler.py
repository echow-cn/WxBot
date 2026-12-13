#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微信群定时任务：创建 / 查询 / 修改 / 删除 / 启停。

任务存放在 var/schedules.json，由 auto-reply 主循环每轮调用 tick() 触发，
发送复用同一条 fast_send 通道（带去重与消息库确认）。

任务字段：
  id       短编号，如 t1
  room     目标群（须在 room_ids 中登记）
  kind     daily | once | interval | cron
  at       daily/once 的时间 "HH:MM"（once 也可 "YYYY-mm-dd HH:MM"）
  date     once 的日期 "YYYY-mm-dd"
  every    interval 的分钟数
  cron     cron 表达式（分 时 日 月 周）
  text     固定文案
  prompt   可选：每次触发时让 AI 按此提示生成文案（与 text 二选一，优先 prompt）
  at_all   是否在文案前加 @所有人
  enabled  是否启用
  next_run 下次执行时间戳（秒）
  last_run 上次执行时间戳（秒）
"""
import fcntl
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta

from . import settings

# 定时按北京时间执行：容器 localtime 是 UTC，只靠 TZ 环境变量不够稳
os.environ.setdefault("TZ", "Asia/Shanghai")
try:
    time.tzset()
except Exception:
    pass

VAR = settings.ensure_var_dir()
STORE = os.path.join(VAR, "schedules.json")
LOCK = os.path.join(VAR, "schedules.lock")
GRACE = 900            # 错过超过 15 分钟不再补发，避免堆积刷屏
_tick_lock = threading.Lock()

WEEK = "一二三四五六日"
CN = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
      "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


# ---------------- 存储 ----------------

def _load():
    try:
        with open(STORE, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        d = {}
    d.setdefault("next_id", 1)
    d.setdefault("tasks", [])
    return d


def _save(d):
    tmp = STORE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STORE)


def _locked(fn):
    """跨进程互斥：auto-reply 与命令行可能同时改同一个文件。"""
    def wrapper(*a, **kw):
        os.makedirs(VAR, exist_ok=True)
        with open(LOCK, "a+") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                return fn(*a, **kw)
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)
    return wrapper


# ---------------- 时间解析 ----------------

def _digits(s):
    """把中文数字串转成整数，如 十二 -> 12、二十 -> 20、两 -> 2。"""
    s = (s or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        a, _, b = s.partition("十")
        hi = CN.get(a, 1) if a else 1
        lo = CN.get(b, 0) if b else 0
        return hi * 10 + lo
    total = 0
    for ch in s:
        if ch not in CN:
            return None
        total = total * 10 + CN[ch]
    return total


ENABLE_PAT = re.compile(r"(启用|开启|打开|上线)")
DISABLE_PAT = re.compile(r"(停用|关闭|暂停|禁用|下线)")

TIME_RE = re.compile(r"(凌晨|早上|早晨|上午|中午|下午|傍晚|晚上|夜里|夜间)?\s*"
                     r"([0-9]{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*[点:：时]\s*"
                     r"([0-9]{1,2}|[零〇一二两三四五六七八九十]{1,3})?\s*(半|分)?")


def parse_clock(s):
    """从文本里解析出 (hour, minute, 是否带时段词)；解析不到返回 (None, None, False)。"""
    m = TIME_RE.search(s or "")
    if not m:
        if "中午" in s:
            return 12, 0, True
        if "晚上" in s or "夜里" in s:
            return 20, 0, True
        return None, None, False
    period, hh, mm, half = m.group(1), m.group(2), m.group(3), m.group(4)
    h = _digits(hh)
    if h is None:
        return None, None, False
    mi = 0
    if half == "半":
        mi = 30
    elif mm:
        v = _digits(mm)
        mi = v if v is not None else 0
    if period in ("下午", "傍晚", "晚上", "夜里") and h < 12:
        h += 12
    if period == "中午" and h < 12:
        h += 12
    if period == "凌晨" and h == 12:
        h = 0
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return None, None, False
    return h, mi, bool(period)


def _at(h, mi):
    return "%02d:%02d" % (h, mi)


def compute_next(task, after=None):
    """按任务规则算下一次执行时间（时间戳）。算不出返回 0。"""
    now = after or time.time()
    dt = datetime.fromtimestamp(now)
    kind = task.get("kind")

    if kind == "interval":
        every = max(1, int(task.get("every") or 0))
        return now + every * 60

    if kind == "daily":
        h, mi = [int(x) for x in (task.get("at") or "12:00").split(":")]
        nxt = dt.replace(hour=h, minute=mi, second=0, microsecond=0)
        if nxt.timestamp() <= now:
            nxt += timedelta(days=1)
        return nxt.timestamp()

    if kind == "once":
        base = task.get("date")
        at = task.get("at") or "12:00"
        try:
            if base:
                nxt = datetime.strptime("%s %s" % (base, at), "%Y-%m-%d %H:%M")
            else:
                h, mi = [int(x) for x in at.split(":")]
                nxt = dt.replace(hour=h, minute=mi, second=0, microsecond=0)
                if nxt.timestamp() <= now:
                    nxt += timedelta(days=1)
        except Exception:
            return 0
        return nxt.timestamp()

    if kind == "cron":
        expr = (task.get("cron") or "").split()
        if len(expr) != 5:
            return 0
        cur = dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
        for _ in range(60 * 24 * 400):
            if _cron_match(expr, cur):
                return cur.timestamp()
            cur += timedelta(minutes=1)
        return 0
    return 0


def _field_match(field, value):
    for part in field.split(","):
        part = part.strip()
        if not part:
            continue
        if part == "*":
            return True
        if part.startswith("*/"):
            step = int(part[2:] or 1)
            if step > 0 and value % step == 0:
                return True
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            try:
                if int(a) <= value <= int(b):
                    return True
            except Exception:
                continue
            continue
        try:
            if int(part) == value:
                return True
        except Exception:
            continue
    return False


def _cron_match(expr, dt):
    mi, hh, dom, mon, dow = expr
    if not _field_match(mi, dt.minute):
        return False
    if not _field_match(hh, dt.hour):
        return False
    if not _field_match(dom, dt.day):
        return False
    if not _field_match(mon, dt.month):
        return False
    wd = dt.isoweekday() % 7          # cron: 0=周日
    return _field_match(dow, wd)


# ---------------- 增删改查 ----------------

def _find(d, tid):
    for t in d["tasks"]:
        if t.get("id") == tid:
            return t
    return None


@_locked
def add(room, text="", kind="daily", at=None, every=None, cron=None,
        date=None, prompt=None, at_all=False, enabled=True):
    d = _load()
    tid = "t%d" % d["next_id"]
    d["next_id"] += 1
    task = {"id": tid, "room": room, "kind": kind, "text": text or "",
            "prompt": prompt or "", "at_all": bool(at_all), "enabled": bool(enabled),
            "created": time.strftime("%F %T"), "last_run": 0, "next_run": 0}
    if at:
        task["at"] = at
    if date:
        task["date"] = date
    if every:
        task["every"] = int(every)
    if cron:
        task["cron"] = cron
    task["next_run"] = compute_next(task)
    d["tasks"].append(task)
    _save(d)
    return task


@_locked
def update(tid, **fields):
    d = _load()
    t = _find(d, tid)
    if not t:
        return None
    for k, v in fields.items():
        if v is not None:
            t[k] = v
    t["next_run"] = compute_next(t)
    _save(d)
    return t


@_locked
def delete(tid):
    d = _load()
    n = len(d["tasks"])
    d["tasks"] = [t for t in d["tasks"] if t.get("id") != tid]
    if len(d["tasks"]) == n:
        return False
    _save(d)
    return True


def list_tasks():
    return _load()["tasks"]


def get(tid):
    return _find(_load(), tid)


def describe(t):
    kind = t.get("kind")
    if kind == "daily":
        when = "每天 %s" % t.get("at")
    elif kind == "once":
        when = "%s %s" % (t.get("date") or "今天/明天", t.get("at"))
    elif kind == "interval":
        when = "每隔 %s 分钟" % t.get("every")
    elif kind == "cron":
        when = "cron[%s]" % t.get("cron")
    else:
        when = kind or "-"
    body = t.get("text") or ("AI生成:" + (t.get("prompt") or "")[:20])
    return "%s %s %s %s%s" % (t.get("id"), "启用" if t.get("enabled") else "停用",
                              when, t.get("room"), (" @所有人" if t.get("at_all") else "")) + "｜" + body


# ---------------- 执行 ----------------

def _room_members(room, limit=12):
    """该群真实成员昵称：优先 contact.db 群成员表，取不到再退回记忆库最近发言者。"""
    try:
        from . import names
        cfg = settings.load()
        rid = (cfg.get("reply_rooms") or {}).get(room, "")
        got = names.member_names(rid, include_self=False, self_wxid=cfg.get("self_wxid", "")) if rid else []
        if got:
            return got[:limit]
    except Exception:
        pass
    try:
        from . import memory
        c = memory._conn()
        rows = c.execute("select name, count(*) n from msg where room=? and is_bot=0 "
                         "and name!='' group by name order by n desc limit ?",
                         (room, limit)).fetchall()
        return [r[0] for r in rows if r[0]]
    except Exception:
        return []


def _at_names(task):
    """需要逐个 @ 群成员时，返回真实昵称列表。"""
    if not task.get("at_members"):
        return []
    return _room_members(task.get("room") or "", limit=8)


def render(task, log=None):
    prompt = (task.get("prompt") or "").strip()
    if prompt and task.get("room"):
        people = _room_members(task["room"])
        if people:
            prompt += "\n群成员名单（给成员分配菜单时只能使用这些名字）：" + "、".join(people)
    if prompt:
        try:
            from . import ai_reply
            ok, r = ai_reply.make_reply(prompt)
            if ok and r:
                return str(r).strip()[:900]
        except Exception as e:
            if log:
                log("SCHED-AI-ERR", repr(e))
    return (task.get("text") or "").strip()


def tick(log=None, send=None, now=None):
    """执行到期的定时任务；由 auto-reply 每轮调用。"""
    if not _tick_lock.acquire(blocking=False):
        return []
    done = []
    try:
        ts = time.time() if now is None else now
        due = []
        for t in list_tasks():
            if not t.get("enabled"):
                continue
            nr = t.get("next_run") or 0
            if not nr:
                update(t["id"], next_run=compute_next(t, ts))
                continue
            if nr <= ts:
                due.append(t)
        for t in due:
            lateness = ts - t["next_run"]
            text = render(t, log)
            if not text:
                update(t["id"], last_run=ts, next_run=compute_next(t, ts))
                continue
            if lateness > GRACE:
                # 停机太久：不补发，仅顺延，避免一开机连发多条
                if log:
                    log("SCHED-SKIP-LATE", t["id"], int(lateness))
                update(t["id"], next_run=compute_next(t, ts))
                continue
            res = ""
            try:
                if send:
                    try:
                        res = send(t["room"], text, at_all=bool(t.get("at_all")),
                                   at_names=_at_names(t))
                    except TypeError:
                        res = send(t["room"], ("@所有人\n" if t.get("at_all") else "") + text)
            except Exception as e:
                if log:
                    log("SCHED-SEND-ERR", t["id"], repr(e))
            ok = ('"ok": true' in res) or ('"ok":true' in res) or ('"ok": 1' in res)
            if log:
                log("SCHED-RUN", t["id"], t["room"], "ok" if ok else res[:120])
            if ok or not send:
                nxt = compute_next(t, ts)
                fields = {"last_run": ts, "next_run": nxt}
                if t.get("kind") == "once":
                    fields["enabled"] = False
                update(t["id"], **fields)
                done.append(t["id"])
            else:
                # 发送失败：退避 5 分钟再试。否则每轮轮询（2 秒）都会重发，
                # 而 AI 每次生成的文案不同，去重指纹拦不住，会直接刷屏。
                update(t["id"], next_run=ts + 300)
                if log:
                    log("SCHED-BACKOFF", t["id"], 300)
        return done
    finally:
        _tick_lock.release()


def run_now(tid, send, log=None):
    t = get(tid)
    if not t:
        return {"ok": False, "err": "not_found"}
    text = render(t, log)
    if not text:
        return {"ok": False, "err": "empty_text"}
    try:
        res = send(t["room"], text, at_all=bool(t.get("at_all")), at_names=_at_names(t))
    except TypeError:
        res = send(t["room"], ("@所有人\n" if t.get("at_all") else "") + text)
    return {"ok": ('"ok": true' in res or '"ok":true' in res), "resp": res[:200]}


# ---------------- 群内自然语言指令 ----------------

LIST_PAT = re.compile(r"(定时任务|计划任务|任务列表)")
DEL_PAT = re.compile(r"(删除|取消|删掉|关掉|停掉|移除)")
EDIT_PAT = re.compile(r"(修改|改成|改为|调整为|调整成)")
QUERY_PAT = re.compile(r"(查看|看看|看一下|有哪些|列出|查询|列表|都有啥|有啥)")

WEEK_MAP = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 0, "天": 0}


def parse_intent(text):
    """把群里的自然语言指令解析成 {action, ...}；识别不了返回 None。"""
    raw = text or ""
    body = re.sub(r"@\s*(\[發\]|發|sn-forever)\s*", "", raw)
    body = body.replace("\u2005", " ").strip()
    if not body:
        return None

    m = re.search(r"(t\d+)", body)
    tid = m.group(1) if m else None

    if DEL_PAT.search(body) and (LIST_PAT.search(body) or tid or "提醒" in body):
        return {"action": "delete", "id": tid, "clock": body}

    if EDIT_PAT.search(body) and (tid or LIST_PAT.search(body)):
        h, mi, _ = parse_clock(body)
        return {"action": "update", "id": tid, "at": _at(h, mi) if h is not None else None,
                "text": _strip_verbs(body), "raw": body}

    if LIST_PAT.search(body) and QUERY_PAT.search(body):
        return {"action": "list"}

    if tid and ENABLE_PAT.search(body):
        return {"action": "enable", "id": tid}
    if tid and DISABLE_PAT.search(body):
        return {"action": "disable", "id": tid}

    # 创建：必须有明确时间，且带祈使动词，避免把"每天中午吃啥"这类提问误建成任务
    periodic = any(k in body for k in ("每天", "每日", "每隔", "每周", "工作日", "每月"))
    h, mi, _ = parse_clock(body)
    one_day = any(k in body for k in ("今天", "明天", "后天"))
    create_verb = any(k in body for k in ("创建", "添加", "加一个", "加个", "设置", "设个",
                                           "定个", "定一个", "安排", "提醒", "通知"))
    if not create_verb:
        return None
    task = {"room": None, "text": _strip_verbs(body), "at_all": ("所有" in body or "全体" in body),
            "prompt": "", "enabled": True}

    m2 = re.search(r"每隔?\s*([0-9]+|[零〇一二两三四五六七八九十]+)\s*(分钟|小时)", body)
    if m2 and "每天" not in body:
        n = _digits(m2.group(1)) or 1
        task.update(kind="interval", every=n * (60 if m2.group(2) == "小时" else 1))
        return task
    if "工作日" in body and h is not None:
        task.update(kind="cron", cron="%d %d * * 1-5" % (mi or 0, h))
        return task
    m3 = re.search(r"每周\s*([一二三四五六日天])", body)
    if m3 and h is not None:
        task.update(kind="cron", cron="%d %d * * %d" % (mi or 0, h, WEEK_MAP.get(m3.group(1), 1)))
        return task
    m4 = re.search(r"每月\s*([0-9]{1,2}|[一二三四五六七八九十]+)\s*[号日]", body)
    if m4 and h is not None:
        task.update(kind="cron", cron="%d %d %d * *" % (mi or 0, h, _digits(m4.group(1)) or 1))
        return task
    if h is None:
        return None
    if one_day:
        d = datetime.now()
        d += timedelta(days={"今天": 0, "明天": 1, "后天": 2}[next(k for k in ("今天", "明天", "后天") if k in body)])
        task.update(kind="once", at=_at(h, mi or 0), date=d.strftime("%Y-%m-%d"))
        return task
    if "每天" in body or "每日" in body:
        task.update(kind="daily", at=_at(h, mi or 0))
        return task
    return None


def _strip_verbs(body):
    """从指令里剥出要发送的正文。"""
    s = re.sub(r"^(请|麻烦|帮我|帮忙|给我|顺便)?\s*", "", body)
    s = re.sub(r"(每天|每日|工作日|每周|每月)", "", s)
    s = re.sub(r"每隔?\s*[0-9零〇一二两三四五六七八九十]+\s*(分钟|小时|天)", "", s)
    s = re.sub(r"每周\s*[一二三四五六日天]?", "", s)
    s = re.sub(r"每月\s*[0-9零〇一二两三四五六七八九十]+\s*[号日]?", "", s)
    s = re.sub(r"(今天|明天|后天)", "", s)
    s = TIME_RE.sub("", s)
    for w in ("中午", "早上", "早晨", "上午", "下午", "傍晚", "晚上", "夜里", "凌晨"):
        s = s.replace(w, "")
    s = re.sub(r"@\s*(所有人|所有|全体)\S*", "", s)
    s = re.sub(r"(要|并要|记得|记得要)?\s*@\s*所有人?", "", s)
    s = re.sub(r"^(提醒|通知|告诉大家|告诉)", "", s)
    s = re.sub(r"^(我|大家|你们|群友|各位|一下)", "", s)
    s = re.sub(r"^[，,、:：\s]+", "", s)
    s = re.sub(r"[，,。\s]*(并要|并且要|还要|记得|顺便|并|要)$", "", s)
    s = s.strip("，,。 ")
    return s


def is_task_admin(who):
    """定时任务指令只对白名单 wxid 开放；名单为空表示谁都不给。"""
    w = (who or "").strip().lower()
    if not w:
        return False
    return w in settings.task_admins()


def handle_message(text, room, send=None, log=None, who=None):
    """在处理群消息时调用：若是定时任务指令则执行并返回回复文案，否则返回 None。

    who 必须是消息库里取到的真实发送者 wxid，并在 task_admins 白名单内，
    否则一律不执行，不采信消息文本里的任何自称。
    """
    intent = parse_intent(text)
    if not intent:
        return None
    if not is_task_admin(who):
        if log:
            log("TASK-DENY", room, who or "(unknown)", repr((text or "")[:40]))
        return "定时任务指令仅限管理员使用，你没有权限。"
    act = intent.get("action", "create")
    if act == "list":
        ts = list_tasks()
        if not ts:
            return "当前没有定时任务。"
        return "定时任务共 %d 个：\n%s" % (len(ts), "\n".join(describe(t) for t in ts))
    if act == "delete":
        tid = intent.get("id")
        if not tid:
            cands = [t for t in list_tasks() if t.get("room") == room]
            if len(cands) == 1:
                tid = cands[0]["id"]
        if tid and delete(tid):
            return "已删除定时任务 %s。" % tid
        return "没找到要删除的任务，可以先发「查看定时任务」看编号。"
    if act == "update":
        tid = intent.get("id")
        t = get(tid) if tid else None
        if not t:
            return "请带上任务编号，例如「把 t1 改成每天 13 点」。"
        fields = {}
        if intent.get("at"):
            if t.get("kind") == "daily":
                fields["at"] = intent["at"]
            else:
                fields["at"] = intent["at"]
        new_text = intent.get("text")
        if "内容" in (intent.get("raw") or "") and new_text:
            fields["text"] = new_text
        update(tid, **fields)
        return "已更新定时任务：%s" % describe(get(tid))
    if act in ("enable", "disable"):
        t = get(intent.get("id"))
        if not t:
            return "没找到任务 %s，可以先发「查看定时任务」。" % intent.get("id")
        update(t["id"], enabled=(act == "enable"))
        return "已%s定时任务：%s" % ("启用" if act == "enable" else "停用", describe(get(t["id"])))
    if act == "create":
        room = intent.get("room") or room
        t = add(room=room, text=intent.get("text") or "到点啦，别忘啦", kind=intent.get("kind", "daily"),
                at=intent.get("at"), every=intent.get("every"), cron=intent.get("cron"),
                date=intent.get("date"), at_all=intent.get("at_all", False))
        # 群里自然语言建的任务先落成草稿，必须显式「启用 tX」才会上线，避免误 @所有人
        update(t["id"], enabled=False)
        return "已生成定时任务草稿（未启用）：%s\n确认无误后回复「启用 %s」。" % (describe(get(t["id"])), t["id"])
    return None


# ---------------- 命令行 ----------------

def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print(__doc__)
        return 2
    cmd = argv[0]
    if cmd in ("list", "ls"):
        ts = list_tasks()
        if not ts:
            print("（没有定时任务）")
        for t in ts:
            print(describe(t))
        return 0
    if cmd == "add":
        import argparse
        p = argparse.ArgumentParser(prog="wxbot task add")
        p.add_argument("--room", required=True)
        p.add_argument("--text", default="")
        p.add_argument("--prompt", default="")
        p.add_argument("--daily", help="HH:MM，每天执行")
        p.add_argument("--once", help="YYYY-mm-dd HH:MM，执行一次")
        p.add_argument("--every", type=int, help="间隔分钟数")
        p.add_argument("--cron", help="cron 表达式")
        p.add_argument("--at-all", action="store_true")
        p.add_argument("--dry", action="store_true", help="只打印解析结果不保存")
        a = p.parse_args(argv[1:])
        if a.daily:
            task = dict(kind="daily", at=a.daily)
        elif a.once:
            dt = a.once.replace("/", "-")
            date, _, at = dt.partition(" ")
            task = dict(kind="once", at=(at or "12:00"), date=date)
        elif a.every:
            task = dict(kind="interval", every=a.every)
        elif a.cron:
            task = dict(kind="cron", cron=a.cron)
        else:
            print("需要 --daily/--once/--every/--cron 之一")
            return 2
        if a.dry:
            print(json.dumps(task, ensure_ascii=False))
            return 0
        t = add(room=a.room, text=a.text, prompt=a.prompt, at_all=a.at_all, **task)
        print(describe(t))
        return 0
    if cmd == "del":
        print("已删除" if delete(argv[1]) else "未找到 %s" % argv[1])
        return 0
    if cmd in ("on", "off"):
        t = update(argv[1], enabled=(cmd == "on"))
        print(describe(t) if t else "未找到")
        return 0
    if cmd == "edit":
        import argparse
        p = argparse.ArgumentParser(prog="wxbot task edit")
        p.add_argument("id")
        p.add_argument("--room")
        p.add_argument("--text")
        p.add_argument("--prompt")
        p.add_argument("--daily")
        p.add_argument("--every", type=int)
        p.add_argument("--cron")
        p.add_argument("--at-all", dest="at_all", action="store_true")
        a = p.parse_args(argv[1:])
        fields = {}
        if a.room:
            fields["room"] = a.room
        if a.text is not None:
            fields["text"] = a.text
        if a.prompt is not None:
            fields["prompt"] = a.prompt
        if a.daily:
            fields.update(kind="daily", at=a.daily)
        if a.every:
            fields.update(kind="interval", every=a.every)
        if a.cron:
            fields.update(kind="cron", cron=a.cron)
        if a.at_all:
            fields["at_all"] = True
        t = update(a.id, **fields)
        print(describe(t) if t else "未找到")
        return 0
    if cmd == "show":
        t = get(argv[1])
        print(json.dumps(t, ensure_ascii=False, indent=1) if t else "未找到")
        return 0
    if cmd == "run":
        from .wx_auto_reply import send as _send
        print(json.dumps(run_now(argv[1], _send), ensure_ascii=False))
        return 0
    if cmd == "tick":
        print(json.dumps(tick(), ensure_ascii=False))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
