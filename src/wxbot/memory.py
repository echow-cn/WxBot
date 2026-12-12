#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""群聊记忆层：消息落库 + 滚动摘要 + 相关片段召回。

目标：回复时不再把整段群聊记录塞进上下文，而是按需注入
「长期摘要 + 与当前提问相关的历史片段 + 少量最近消息」，总长度有预算上限。

存储：SQLite（默认 var/memory.db）
- msg        原始消息（按 room + local_id 去重）
- msg_fts    FTS5 trigram 索引，支持中文子串检索
- summary    每个群的滚动摘要（upto_id 之前的内容已被压缩）

所有函数失败时静默降级（返回空上下文），不影响正常回复。
"""
import os
import re
import sqlite3
import time

from . import settings

VAR = settings.ensure_var_dir()
DB_PATH = (os.environ.get("WXBOT_MEMORY_DB")
           or settings.load().get("memory_db")
           or os.path.join(VAR, "memory.db"))

RECENT_N = 10            # 最近消息条数
RECENT_CHARS = 900       # 最近消息文本预算
CONTEXT_BUDGET = 1500    # 注入上下文总预算（字符），可由配置 memory_budget 覆盖
SEARCH_LIMIT = 4         # 召回片段条数
SEARCH_DAYS = 30         # 召回时间范围
SUM_EVERY = 60           # 新增多少条触发一次摘要
SUM_MAX_INPUT = 120      # 单次摘要最多取多少条
MSG_MAX_CHARS = 400      # 单条消息入库截断

_ready = {"v": False}


def _conn():
    c = sqlite3.connect(DB_PATH, timeout=5)
    c.execute("pragma journal_mode=wal")
    c.execute("pragma synchronous=normal")
    return c


def init():
    if _ready["v"]:
        return True
    try:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        c = _conn()
        c.executescript("""
        create table if not exists msg(
            id integer primary key autoincrement,
            room text not null,
            local_id integer,
            wxid text,
            name text,
            ts integer,
            text text,
            is_bot integer default 0,
            unique(room, local_id)
        );
        create index if not exists idx_msg_room_ts on msg(room, ts);
        create virtual table if not exists msg_fts using fts5(
            text, content='msg', content_rowid='id', tokenize='trigram'
        );
        create trigger if not exists msg_ai after insert on msg begin
            insert into msg_fts(rowid, text) values (new.id, new.text);
        end;
        create trigger if not exists msg_ad after delete on msg begin
            insert into msg_fts(msg_fts, rowid, text) values('delete', old.id, old.text);
        end;
        create table if not exists summary(
            room text primary key,
            upto_id integer,
            text text,
            ts integer
        );
        """)
        c.commit()
        c.close()
        _ready["v"] = True
        return True
    except Exception:
        return False


_PREFIX = re.compile(r"^[\w.@\-]{1,64}:\s*\n")
_LIFECYCLE = re.compile(r"^【[^】]{1,20}】\s*已(上线|下线)")
_PUA = re.compile(r"[\ue000-\uf8ff\U000e0000-\U000fffff]")
_ATBOT = re.compile(r"@\s*(\[發\]|發|sn-forever)\s*")


def _clean(text, limit=MSG_MAX_CHARS):
    t = str(text or "")
    t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", t)
    t = t.replace("\ufffd", "")
    t = _PREFIX.sub("", t, count=1)      # 去掉 "wxid_xxx:\n" 这类发送者前缀
    t = _ATBOT.sub(" ", t)               # 去掉 @机器人 标记
    t = _PUA.sub("", t)                  # 去掉私用区/损坏字符
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\s*\n\s*", " / ", t)      # 多行压成单行，省上下文
    t = t.strip(" /")
    if _LIFECYCLE.match(t):              # 上下线播报不进记忆
        return ""
    return t[:limit]


def record(room, local_id, wxid, name, text, ts=None, is_bot=False):
    """写入一条消息，返回是否新插入。"""
    if not init():
        return False
    t = _clean(text)
    if not t:
        return False
    try:
        c = _conn()
        cur = c.execute(
            "insert or ignore into msg(room,local_id,wxid,name,ts,text,is_bot) values(?,?,?,?,?,?,?)",
            (room, local_id, wxid or "", name or "", int(ts or time.time()), t, 1 if is_bot else 0),
        )
        c.commit()
        n = cur.rowcount
        c.close()
        return n > 0
    except Exception:
        return False


def recent(room, limit=RECENT_N, max_chars=RECENT_CHARS):
    if not init():
        return []
    try:
        c = _conn()
        rows = c.execute(
            "select ts,name,text,is_bot from msg where room=? order by id desc limit ?",
            (room, limit),
        ).fetchall()
        c.close()
    except Exception:
        return []
    rows = list(reversed(rows))
    out, used = [], 0
    for ts, name, text, is_bot in rows:
        line = (name or "群友") + "：" + text
        if used + len(line) > max_chars and out:
            break
        out.append((ts, name, text, is_bot))
        used += len(line)
    return out


_STOP = set("的了吗呢吧啊是我你他她它在有和就都也还又很太请问帮一下怎么样什么多少为什么哪个谁可以能否么这那个些把被给对从而且但然后如果因为所以")


def _keywords(q, limit=6):
    """从问句里抽关键词：去停用字，中文按 2 字滑窗，英文按词。"""
    q = re.sub(r"[^\w\u4e00-\u9fff]+", " ", q or "")
    out = []
    for seg in q.split():
        if re.fullmatch(r"[A-Za-z0-9_]+", seg):
            if len(seg) >= 2:
                out.append(seg)
            continue
        chars = [ch for ch in seg if ch not in _STOP]
        s = "".join(chars)
        if len(s) <= 3:
            if len(s) >= 2:
                out.append(s)
            continue
        for i in range(len(s) - 1):
            out.append(s[i:i + 2])
    seen, res = set(), []
    for w in out:
        if w not in seen:
            seen.add(w)
            res.append(w)
    return res[:limit]


def search(room, query, limit=SEARCH_LIMIT, days=SEARCH_DAYS):
    """按关键词召回相关历史片段（关键词 LIKE 为主，FTS5 trigram 辅助）。"""
    if not init() or not query:
        return []
    since = int(time.time()) - days * 86400
    kws = _keywords(query)
    rows, weighted = [], {}
    c = None
    try:
        c = _conn()
        # 1) 关键词命中：按命中关键词数加权
        if kws:
            clause = " or ".join(["m.text like ?"] * len(kws))
            args = ["%" + w + "%" for w in kws]
            for ts, name, text in c.execute(
                "select m.ts,m.name,m.text from msg m where m.room=? and m.ts>=? and ("
                + clause + ") order by m.id desc limit 60",
                (room, since) + tuple(args),
            ).fetchall():
                hit = sum(1 for w in kws if w in text)
                weighted[(ts, name, text)] = hit
        # 2) FTS 子串检索补充（长片段命中）
        q = "".join(ch for ch in query if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
        if len(q) >= 3:
            try:
                for ts, name, text in c.execute(
                    "select m.ts,m.name,m.text from msg_fts f join msg m on m.id=f.rowid "
                    "where msg_fts match ? and m.room=? and m.ts>=? "
                    "order by bm25(msg_fts) limit ?",
                    ('"%s"' % q.replace('"', '""'), room, since, limit),
                ).fetchall():
                    weighted.setdefault((ts, name, text), 1)
            except Exception:
                pass
        rows = sorted(weighted.items(), key=lambda kv: (-kv[1], -kv[0][0]))
        rows = [list(k) for k, _v in rows[:limit]]
    except Exception:
        rows = []
    finally:
        if c:
            c.close()
    return rows


def summary(room):
    if not init():
        return None
    try:
        c = _conn()
        r = c.execute("select upto_id,text,ts from summary where room=?", (room,)).fetchone()
        c.close()
        return r
    except Exception:
        return None


def _put_summary(room, upto_id, text):
    try:
        c = _conn()
        c.execute(
            "insert into summary(room,upto_id,text,ts) values(?,?,?,?) "
            "on conflict(room) do update set upto_id=excluded.upto_id,text=excluded.text,ts=excluded.ts",
            (room, upto_id, text, int(time.time())),
        )
        c.commit()
        c.close()
    except Exception:
        pass


def pending(room):
    """返回 (未摘要条数, upto_id 起点)"""
    if not init():
        return 0, 0
    s = summary(room)
    upto = s[0] if s else 0
    try:
        c = _conn()
        n = c.execute("select count(1) from msg where room=? and id>?", (room, upto)).fetchone()[0]
        c.close()
        return int(n or 0), upto
    except Exception:
        return 0, upto


def summarize(room, chat_fn, log=None, every=SUM_EVERY, max_input=SUM_MAX_INPUT):
    """有足够新消息时生成滚动摘要。chat_fn(prompt)->str，失败返回 None。"""
    n, upto = pending(room)
    if n < every:
        return None
    try:
        c = _conn()
        rows = c.execute(
            "select id,ts,name,text,is_bot from msg where room=? and id>? order by id limit ?",
            (room, upto, max_input),
        ).fetchall()
        c.close()
    except Exception:
        return None
    if not rows:
        return None
    old = (summary(room) or (0, "", 0))[1] or ""
    lines = []
    for _id, ts, name, text, is_bot in rows:
        who = "机器人" if is_bot else (name or "群友")
        lines.append("%s %s: %s" % (time.strftime("%m-%d %H:%M", time.localtime(ts)), who, text))
    prompt = (
        "下面是微信群的历史聊天记录，请压缩成不超过 300 字的长期记忆摘要。\n"
        "要求：保留人物（昵称）、关键话题、已确认的结论、约定与待办、重要数字；"
        "去掉寒暄和重复内容；不要编造；用短句分条，每条一行，行首用「· 」。\n"
        + ("\n【已有摘要】\n" + old + "\n" if old else "")
        + "\n【新增记录】\n" + "\n".join(lines)
    )
    try:
        out = chat_fn(prompt)
    except Exception as e:
        if log:
            log("MEM-SUM-ERR", room, repr(e))
        return None
    out = _clean(out, 800)
    if not out:
        return None
    _put_summary(room, rows[-1][0], out)
    if log:
        log("MEM-SUM-OK", room, "upto=%s" % rows[-1][0], "len=%d" % len(out))
    return out


def build_context(room, query="", budget=0):
    """组装注入用的上下文文本；无内容时返回空串。"""
    budget = int(budget or settings.load().get("memory_budget") or CONTEXT_BUDGET)
    if not init():
        return ""
    parts, used = [], 0

    s = summary(room)
    if s and s[1]:
        block = "【本群长期记忆】\n" + s[1]
        parts.append(block)
        used += len(block)

    hits = search(room, query, limit=SEARCH_LIMIT)
    seen = set()
    if hits:
        lines, hused = [], 0
        for ts, name, text in hits:
            if text in seen:
                continue
            seen.add(text)
            line = "· %s %s：%s" % (time.strftime("%m-%d %H:%M", time.localtime(ts)),
                                    name or "群友", _clean(text, 120))
            if hused + len(line) > 450:
                break
            lines.append(line)
            hused += len(line)
        if lines:
            block = "【相关历史片段】\n" + "\n".join(lines)
            parts.append(block)
            used += len(block)

    rec = recent(room, limit=RECENT_N, max_chars=max(300, budget - used - 40))
    if rec:
        lines = []
        for ts, name, text, is_bot in rec:
            if text in seen:
                continue
            seen.add(text)
            lines.append("· %s %s：%s" % (time.strftime("%H:%M", time.localtime(ts)),
                                          "机器人" if is_bot else (name or "群友"),
                                          _clean(text, 140)))
        if lines:
            parts.append("【最近群聊】\n" + "\n".join(lines))

    ctx = "\n\n".join(parts)
    return ctx[:budget]


def stats(room=None):
    if not init():
        return {}
    try:
        c = _conn()
        if room:
            n = c.execute("select count(1) from msg where room=?", (room,)).fetchone()[0]
            c.close()
            return {"room": room, "messages": n}
        rows = c.execute("select room,count(1) from msg group by room").fetchall()
        c.close()
        return {"rooms": dict(rows), "db": DB_PATH}
    except Exception:
        return {}
