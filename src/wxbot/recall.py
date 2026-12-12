"""分层持久记忆：话题段(episode) / 事实(fact) / 画像(profile) + 混合检索。

设计：
  L0 原文  -> memory.py 的 msg 表（全量）
  L1 话题段 -> episode 表（按静默间隔切段，LLM 生成概述/关键词/参与者）
  L2 事实   -> fact 表（主体/属性/值/时间/来源，同主体同属性新值覆盖旧值）
  L3 画像   -> profile 表（群规则、成员身份、偏好）

检索：事实精确匹配 + 话题段匹配 + 原文关键词，三路打分合并，带时间衰减。
巩固：consolidate() 从巩固进度之后继续切段抽事实，可反复增量调用。
"""
import json
import re
import time

from . import memory

GAP = 6 * 3600      # 段内时间跨度超过 6 小时就切段
MAX_EP_MSGS = 40    # 单段最多消息条数
MIN_SEG = 4         # 少于这么多条的尾段留到下次
BATCH = 400         # 单次巩固最多处理消息数

SCHEMA = """
create table if not exists episode(
    id integer primary key autoincrement,
    room text not null,
    start_id integer, end_id integer,
    start_ts integer, end_ts integer,
    members text, keywords text, text text,
    mtime integer,
    unique(room, start_id)
);
create index if not exists idx_ep_room on episode(room, end_ts);

create table if not exists fact(
    id integer primary key autoincrement,
    room text not null,
    subject text, attr text, value text,
    ts integer, src_msg integer, mtime integer,
    unique(room, subject, attr)
);
create index if not exists idx_fact_room on fact(room);

create table if not exists profile(
    room text, k text, v text, mtime integer,
    primary key(room, k)
);

create table if not exists memo(
    room text primary key, upto_id integer, mtime integer
);
"""

_ready = {"v": False}


def init():
    if _ready["v"]:
        return True
    if not memory.init():
        return False
    try:
        c = memory._conn()
        c.executescript(SCHEMA)
        c.commit()
        c.close()
        _ready["v"] = True
        return True
    except Exception:
        return False


def _conn():
    return memory._conn()


def _json(txt):
    """从模型输出里抠出 JSON 对象，容忍 ```json 包裹和前后废话。"""
    t = str(txt or "")
    t = re.sub(r"^```(?:json)?|```$", "", t.strip(), flags=re.M).strip()
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        return json.loads(t[i:j + 1])
    except Exception:
        pass
    try:  # 修掉常见尾逗号
        return json.loads(re.sub(r",\s*([}\]])", r"\1", t[i:j + 1]))
    except Exception:
        return None


# ---------------------------------------------------------------- 进度
def memo(room):
    try:
        c = _conn()
        r = c.execute("select upto_id from memo where room=?", (room,)).fetchone()
        c.close()
        return int(r[0] or 0) if r else 0
    except Exception:
        return 0


def _set_memo(room, upto):
    try:
        c = _conn()
        c.execute(
            "insert into memo(room,upto_id,mtime) values(?,?,?) "
            "on conflict(room) do update set upto_id=excluded.upto_id,mtime=excluded.mtime",
            (room, int(upto), int(time.time())),
        )
        c.commit()
        c.close()
    except Exception:
        pass


# ---------------------------------------------------------------- 切段
def _segments(rows):
    """按「条数 40 上限 / 跨度 6 小时」切段：群聊稀疏时不会碎成一两条一段。"""
    segs, cur = [], []
    for r in rows:
        ts = int(r[1] or 0)
        if cur and (ts - int(cur[0][1]) >= GAP or len(cur) >= MAX_EP_MSGS):
            segs.append(cur)
            cur = []
        cur.append(r)
    if cur:
        segs.append(cur)
    return segs


PROMPT = (
    "你是微信群聊记忆抽取器。下面是同一话题的一段群聊记录，请输出严格 JSON（不要任何解释、不要 markdown 围栏）：\n"
    '{"summary":"不超过100字，说明这段时间聊了什么、结论或约定是什么",'
    '"keywords":["3到6个检索关键词，含专有名词/项目名/数字"],'
    '"members":["参与的群昵称，最多8个"],'
    '"facts":[{"subject":"主体，如 团建费用","attr":"属性，如 单价","value":"值，如 80元/人"}]}\n'
    "规则：\n"
    "1. summary 只写记录里真实出现的内容，不推测、不补充常识。\n"
    "2. facts 只抽稳定、值得长期记住的信息：金额、时间、地点、约定、结论、规则、分工、账号/配置等技术参数；"
    "寒暄、玩笑、临时感叹不要抽。没有就返回空数组。\n"
    "3. subject 要具体可检索（人名/项目/费用项），不要用“大家”“这个”这类指代。\n"
    "4. 只输出 JSON。\n\n【聊天记录】\n"
)


def _ask_facts(chat_fn, seg):
    lines = []
    for _id, ts, name, text, is_bot in seg:
        who = "机器人" if is_bot else (name or "群友")
        lines.append("%s %s: %s" % (time.strftime("%m-%d %H:%M", time.localtime(ts)), who,
                                    memory._clean(text, 220)))
    out = chat_fn(PROMPT + "\n".join(lines))
    return _json(out)


def consolidate(room, chat_fn, log=None, budget=BATCH, pause=0.3):
    """增量巩固：从上次进度起切段、抽事实、写画像。返回处理的消息数。"""
    if not init():
        return 0
    upto = memo(room)
    try:
        c = _conn()
        rows = c.execute(
            "select id,ts,name,text,is_bot from msg where room=? and id>? order by id limit ?",
            (room, upto, budget),
        ).fetchall()
        c.close()
    except Exception:
        return 0
    if not rows:
        return 0

    done = 0
    segs = _segments(rows)
    if len(segs) > 1 and len(segs[-1]) < MIN_SEG:
        segs.pop()  # 尾段太小，下次和后续消息一起处理
    for seg in segs:
        data = _ask_facts(chat_fn, seg)
        if not data:
            if log:
                log("MEM-EP-SKIP", room, "seg=%d" % len(seg))
            _set_memo(room, seg[-1][0])
            done += len(seg)
            continue
        summary = memory._clean(data.get("summary") or "", 400)
        kws = [str(x)[:20] for x in (data.get("keywords") or []) if str(x).strip()][:8]
        mem = [str(x)[:20] for x in (data.get("members") or []) if str(x).strip()][:8]
        if not summary:
            summary = "；".join(kws[:4]) or "（空段）"
        try:
            c = _conn()
            c.execute(
                "insert or ignore into episode(room,start_id,end_id,start_ts,end_ts,members,keywords,text,mtime) "
                "values(?,?,?,?,?,?,?,?,?)",
                (room, seg[0][0], seg[-1][0], int(seg[0][1]), int(seg[-1][1]),
                 "、".join(mem), " ".join(kws), summary, int(time.time())),
            )
            for f in (data.get("facts") or []):
                if not isinstance(f, dict):
                    continue
                sub = str(f.get("subject") or "").strip()[:40]
                attr = str(f.get("attr") or "").strip()[:20] or "说明"
                val = str(f.get("value") or "").strip()[:120]
                if not sub or not val:
                    continue
                c.execute(
                    "insert into fact(room,subject,attr,value,ts,src_msg,mtime) values(?,?,?,?,?,?,?) "
                    "on conflict(room,subject,attr) do update set value=excluded.value,"
                    "ts=excluded.ts,src_msg=excluded.src_msg,mtime=excluded.mtime",
                    (room, sub, attr, val, int(seg[-1][1]), int(seg[-1][0]), int(time.time())),
                )
            c.commit()
            c.close()
        except Exception as e:
            if log:
                log("MEM-EP-ERR", room, repr(e))
        _set_memo(room, seg[-1][0])
        done += len(seg)
        if log:
            log("MEM-EP-OK", room, "msgs=%d facts=%d" % (len(seg), len(data.get("facts") or [])))
        if pause:
            time.sleep(pause)
    return done


PROFILE_PROMPT = (
    "下面是某微信群已确认的事实清单和成员名单。请归纳出长期画像，输出严格 JSON（不要解释、不要 markdown）：\n"
    '{"rules":["群内约定/规则/权限，最多8条"],'
    '"members":[{"name":"群昵称","role":"身份或职责，无则空","note":"稳定偏好，无则空"}],'
    '"topics":["长期反复出现的项目或话题，最多8个"]}\n'
    "只写有依据的内容，不要推测，不确定就不写。\n\n"
)


def build_profile(room, chat_fn, log=None):
    """从 fact + 成员名单归纳 L3 画像，覆盖写入 profile 表。"""
    if not init():
        return 0
    try:
        c = _conn()
        facts = c.execute(
            "select subject,attr,value from fact where room=? order by mtime desc limit 200", (room,)
        ).fetchall()
        names = [r[0] for r in c.execute(
            "select name,count(1) n from msg where room=? and name<>'' group by name "
            "order by n desc limit 30", (room,)).fetchall()]
        c.close()
    except Exception:
        return 0
    if not facts:
        return 0
    body = "【成员名单】\n" + "、".join(names) + "\n\n【事实】\n" + "\n".join(
        "%s/%s：%s" % (f[0], f[1], f[2]) for f in facts)
    data = _json(chat_fn(PROFILE_PROMPT + body))
    if not data:
        return 0
    rows = []
    for i, r in enumerate((data.get("rules") or [])[:8]):
        r = str(r).strip()[:160]
        if r:
            rows.append(("rule:%d" % i, r))
    for m in (data.get("members") or [])[:20]:
        if not isinstance(m, dict):
            continue
        nm = str(m.get("name") or "").strip()[:20]
        if not nm:
            continue
        v = "；".join(x for x in (str(m.get("role") or "").strip(), str(m.get("note") or "").strip()) if x)
        if v:
            rows.append(("member:" + nm, v[:160]))
    for i, t in enumerate((data.get("topics") or [])[:8]):
        t = str(t).strip()[:40]
        if t:
            rows.append(("topic:%d" % i, t))
    try:
        c = _conn()
        c.execute("delete from profile where room=?", (room,))
        for k, v in rows:
            c.execute("insert into profile(room,k,v,mtime) values(?,?,?,?)",
                      (room, k, v, int(time.time())))
        c.commit()
        c.close()
    except Exception as e:
        if log:
            log("MEM-PF-ERR", room, repr(e))
        return 0
    if log:
        log("MEM-PF-OK", room, "rows=%d" % len(rows))
    return len(rows)


def profile(room, kinds=("rule", "topic"), limit=10):
    if not init():
        return []
    try:
        c = _conn()
        rows = c.execute("select k,v from profile where room=? order by k", (room,)).fetchall()
        c.close()
    except Exception:
        return []
    return [(k, v) for k, v in rows
            if any(k == x or k.startswith(x) for x in kinds)][:limit]


# ---------------------------------------------------------------- 检索
def _tokens(q):
    return memory._keywords(q, limit=8)


def search_facts(room, query, limit=12):
    kws = _tokens(query)
    if not kws:
        return []
    try:
        c = _conn()
        rows = c.execute(
            "select subject,attr,value,ts from fact where room=? order by mtime desc limit 800",
            (room,),
        ).fetchall()
        c.close()
    except Exception:
        return []
    scored = []
    for sub, attr, val, ts in rows:
        blob = "%s %s %s" % (sub, attr, val)
        hit = sum(1 for w in kws if w in blob)
        if not hit:
            continue
        # 主体命中比值命中更重要
        s = hit * 2.0
        if any(w in (sub or "") for w in kws):
            s += 3.0
        if any(w in (attr or "") for w in kws):
            s += 1.5
        s *= 0.7 + 0.3 * _fresh(ts)
        scored.append((s, sub, attr, val, ts))
    scored.sort(key=lambda x: -x[0])
    return scored[:limit]


def search_episodes(room, query, limit=6):
    kws = _tokens(query)
    try:
        c = _conn()
        rows = c.execute(
            "select id,start_ts,end_ts,members,keywords,text from episode where room=? "
            "order by end_ts desc limit 600",
            (room,),
        ).fetchall()
        c.close()
    except Exception:
        return []
    out = []
    for eid, st, et, members, kws_, text in rows:
        hit = sum(1 for w in kws if w and (w in (text or "") or w in (kws_ or "") or w in (members or "")))
        if hit == 0:
            continue
        s = hit * 1.5 + (1.0 if any(w in (members or "") for w in kws) else 0)
        s *= 0.6 + 0.4 * _fresh(et)
        out.append((s, st, et, members, text))
    out.sort(key=lambda x: -x[0])
    return out[:limit]


def _fresh(ts):
    """0~1 新鲜度，30 天内线性衰减。"""
    try:
        days = max(0.0, (time.time() - float(ts)) / 86400.0)
    except Exception:
        return 0.5
    return max(0.1, 1.0 - days / 30.0)


# ---------------------------------------------------------------- 上下文
def build_context(room, query="", budget=0):
    """分层上下文：事实 > 话题段 > 最近群聊。无内容返回空串。"""
    from . import settings
    budget = int(budget or settings.load().get("memory_budget") or 900)
    if not init():
        return ""
    parts, used = [], 0
    seen = set()

    pf = profile(room, limit=10)
    if pf:
        lines = []
        for _k, v in pf:
            line = "· " + v
            if used + len(line) > budget * 0.3:
                break
            lines.append(line)
            used += len(line)
        if lines:
            parts.append("【群约定与长期话题】\n" + "\n".join(lines))

    fs = search_facts(room, query, limit=10)
    if fs:
        lines = []
        for _s, sub, attr, val, ts in fs:
            line = "· %s（%s）：%s  [%s]" % (
                sub, attr, val, time.strftime("%m-%d", time.localtime(ts)) if ts else "?")
            if used + len(line) > budget * 0.4:
                break
            lines.append(line)
            used += len(line)
        if lines:
            block = "【已知事实】\n" + "\n".join(lines)
            parts.append(block)
            used += 12

    eps = search_episodes(room, query, limit=5)
    if eps:
        lines = []
        for _s, st, et, members, text in eps:
            line = "· %s %s（%s）：%s" % (
                time.strftime("%m-%d %H:%M", time.localtime(st)),
                "-" + time.strftime("%H:%M", time.localtime(et)) if et - st > 600 else "",
                members or "群友", memory._clean(text, 160))
            if used + len(line) > budget * 0.75:
                break
            lines.append(line)
            used += len(line)
        if lines:
            block = "【相关事件】\n" + "\n".join(lines)
            parts.append(block)

    hits = memory.search(room, query, limit=6) if query else []
    lines = []
    for ts, name, text in hits:
        if text in seen:
            continue
        seen.add(text)
        line = "· %s %s：%s" % (time.strftime("%m-%d %H:%M", time.localtime(ts)),
                                name or "群友", memory._clean(text, 120))
        if used + len(line) > budget * 0.9:
            break
        lines.append(line)
        used += len(line)
    if lines:
        parts.append("【原文片段】\n" + "\n".join(lines))

    rec = memory.recent(room, limit=8, max_chars=max(240, budget - used - 20))
    if rec:
        lines = []
        for ts, name, text, is_bot in rec:
            lines.append("· %s %s：%s" % (time.strftime("%H:%M", time.localtime(ts)),
                                          "机器人" if is_bot else (name or "群友"),
                                          memory._clean(text, 120)))
        parts.append("【最近群聊】\n" + "\n".join(lines))

    return "\n\n".join(parts)[:budget]


def stats(room=None):
    if not init():
        return {}
    try:
        c = _conn()
        where, args = ("where room=?", (room,)) if room else ("", ())
        ep = c.execute("select count(1) from episode " + where, args).fetchone()[0]
        ft = c.execute("select count(1) from fact " + where, args).fetchone()[0]
        pf = c.execute("select count(1) from profile " + where, args).fetchone()[0]
        rows = c.execute("select room,count(1) from episode group by room").fetchall()
        c.close()
        return {"episodes": int(ep or 0), "facts": int(ft or 0), "profile": int(pf or 0),
                "by_room": dict(rows)}
    except Exception:
        return {}
