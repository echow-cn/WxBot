"""分层持久记忆：话题段(episode) / 事实(fact) / 画像(profile) + 混合检索。

设计：
  L0 原文  -> memory.py 的 msg 表（全量）
  L1 话题段 -> episode 表（按静默间隔切段，LLM 生成概述/关键词/参与者）
  L2 事实   -> fact 表（主体/属性/值/时间/来源，同主体同属性新值覆盖旧值）
  L3 画像   -> profile 表（群规则、成员身份、偏好）

检索：事实精确匹配 + 话题段匹配 + 原文关键词，三路打分合并，带时间衰减。
    可用本地向量时（embed.py），事实/话题段叠加语义相似度，解决“换说法”召回。
巩固：consolidate() 从巩固进度之后继续切段抽事实，可反复增量调用。
"""
import json
import os
import re
import time

from . import embed, memory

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

create table if not exists vec(
    kind text not null, ref integer not null, room text not null,
    dim integer, v blob, mtime integer,
    primary key(kind, ref)
);
create index if not exists idx_vec_room on vec(room, kind);

create table if not exists vec_meta(
    k text primary key, v text, mtime integer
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


# ---------------------------------------------------------------- 向量层
def _store_vecs(rows, log=None):
    """rows: [(kind, ref, room, text)]，批量编码后写入 vec 表，返回写入条数。"""
    if not rows:
        return 0
    vecs = embed.embed([r[3] for r in rows])
    if not vecs or len(vecs) != len(rows):
        return 0
    try:
        c = _conn()
        for (kind, ref, room, _txt), v in zip(rows, vecs):
            c.execute(
                "insert into vec(kind,ref,room,dim,v,mtime) values(?,?,?,?,?,?) "
                "on conflict(kind,ref) do update set room=excluded.room,dim=excluded.dim,"
                "v=excluded.v,mtime=excluded.mtime",
                (kind, int(ref), room, len(v) // 4, v, int(time.time())),
            )
        c.commit()
        c.close()
        _vmat.clear()   # 新向量写入后让缓存失效
        return len(rows)
    except Exception as e:
        if log:
            log("MEM-VEC-ERR", repr(e)[:120])
        return 0


_vmat = {}      # (kind, room) -> (ts, refs, matrix)  向矩阵缓存，避免每次读全表
_VMAT_TTL = 30


def _vec_table(kind, room):
    """取该群某类向量矩阵，带 30 秒缓存。返回 (refs, matrix)。"""
    key = (kind, room)
    now = time.time()
    hit = _vmat.get(key)
    if hit and now - hit[0] < _VMAT_TTL:
        return hit[1], hit[2]
    try:
        c = _conn()
        rows = c.execute("select ref,v from vec where room=? and kind=?", (room, kind)).fetchall()
        c.close()
    except Exception:
        return [], None
    if not rows:
        _vmat[key] = (now, [], None)
        return [], None
    refs = [r[0] for r in rows]
    mat = embed.stack([r[1] for r in rows])
    if mat is None:
        return [], None
    _vmat[key] = (now, refs, mat)
    return refs, mat


def _vec_scores(kind, room, qvec=None, query=""):
    """返回 {ref: 余弦}；无可用向量时返回空字典。"""
    if qvec is None and query:
        vv = embed.embed([query])
        qvec = vv[0] if vv else None
    if not qvec:
        return {}
    refs, mat = _vec_table(kind, room)
    if not refs or mat is None:
        return {}
    scores = embed.cos_matrix(qvec, mat)
    if not scores or len(scores) != len(refs):
        return {}
    return dict(zip(refs, scores))


def backfill_vec(room=None, kinds=("episode", "fact"), log=None, limit=4000):
    """给还没有向量的 episode/fact 补向量（历史数据一次性回填/模型变更后重建）。"""
    if not init():
        return 0
    if not embed.available():
        if log:
            log("MEM-VEC-NA", "embedding unavailable: %s" % embed.status().get("err"))
        return 0
    total = 0
    for kind in kinds:
        todo = []
        try:
            c = _conn()
            if kind == "episode":
                where = "where e.id not in (select ref from vec where kind='episode')"
                if room:
                    where += " and e.room=?"
                rows = c.execute(
                    "select e.id,e.room,e.text,e.keywords,e.members from episode e " + where +
                    " order by e.id limit ?", ((room, limit) if room else (limit,))).fetchall()
                todo = [(kind, r[0], r[1], "%s %s %s" % (r[2] or "", r[3] or "", r[4] or ""))
                        for r in rows]
            else:
                where = "where f.id not in (select ref from vec where kind='fact')"
                if room:
                    where += " and f.room=?"
                rows = c.execute(
                    "select f.id,f.room,f.subject,f.attr,f.value,"
                    "(select e.keywords from episode e where e.room=f.room "
                    " and e.start_id<=f.src_msg and e.end_id>=f.src_msg order by e.start_ts desc limit 1) kw "
                    "from fact f " + where + " order by f.id limit ?",
                    ((room, limit) if room else (limit,))).fetchall()
                todo = [(kind, r[0], r[1], "%s %s %s %s" % (r[2] or "", r[3] or "", r[4] or "",
                                                            r[5] or "")) for r in rows]
            c.close()
        except Exception as e:
            if log:
                log("MEM-VEC-SEL-ERR", kind, repr(e)[:120])
            continue
        n = _store_vecs(todo, log)
        total += n
        if log:
            log("MEM-VEC-BF", kind, "rows=%d done=%d" % (len(todo), n))
    return total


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
        vec_rows = []
        try:
            c = _conn()
            cur = c.execute(
                "insert or ignore into episode(room,start_id,end_id,start_ts,end_ts,members,keywords,text,mtime) "
                "values(?,?,?,?,?,?,?,?,?)",
                (room, seg[0][0], seg[-1][0], int(seg[0][1]), int(seg[-1][1]),
                 "、".join(mem), " ".join(kws), summary, int(time.time())),
            )
            eid = cur.lastrowid
            if not eid:
                r = c.execute("select id from episode where room=? and start_id=?",
                              (room, seg[0][0])).fetchone()
                eid = r[0] if r else 0
            if eid:
                vec_rows.append(("episode", eid, room, "%s %s %s" % (summary, " ".join(kws),
                                                                     "、".join(mem))))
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
                r = c.execute("select id from fact where room=? and subject=? and attr=?",
                              (room, sub, attr)).fetchone()
                if r:
                    vec_rows.append(("fact", r[0], room, "%s %s %s %s" % (
                        sub, attr, val, " ".join(kws))))
            c.commit()
            c.close()
        except Exception as e:
            if log:
                log("MEM-EP-ERR", room, repr(e))
        if vec_rows:
            _store_vecs(vec_rows, log)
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


SEM_MIN = 0.38      # 语义相似度低于此值视为不相关（bge-base-zh int8 实测：相关 0.44~0.58，无关 0.23~0.34）
SEM_W = 14.0        # 语义分权重：cos=0.44 约 0.8 分，cos=0.58 约 2.8 分（≈1~1.5 个关键词命中）


def _sem(cos):
    """把余弦相似度映射成可加分的语义分。"""
    try:
        return max(0.0, float(cos) - SEM_MIN) * SEM_W
    except Exception:
        return 0.0


def search_facts(room, query, limit=12, qvec=None):
    kws = _tokens(query)
    vs = _vec_scores("fact", room, qvec, query)
    if not kws and not vs:
        return []
    try:
        c = _conn()
        rows = c.execute(
            "select id,subject,attr,value,ts from fact where room=? order by mtime desc limit 800",
            (room,),
        ).fetchall()
        c.close()
    except Exception:
        return []
    scored = []
    for fid, sub, attr, val, ts in rows:
        blob = "%s %s %s" % (sub, attr, val)
        hit = sum(1 for w in kws if w in blob)
        cos = vs.get(fid, 0.0)
        if not hit and cos < SEM_MIN:
            continue
        # 主体命中比值命中更重要
        s = hit * 2.0
        if any(w in (sub or "") for w in kws):
            s += 3.0
        if any(w in (attr or "") for w in kws):
            s += 1.5
        s += _sem(cos)
        s *= 0.7 + 0.3 * _fresh(ts)
        scored.append((s, sub, attr, val, ts, hit))
    # 有关键词命中者排在纯语义命中之前，避免语义把字面命中挤掉
    scored.sort(key=lambda x: (-(1 if x[5] else 0), -x[0]))
    return scored[:limit]


def search_episodes(room, query, limit=6, qvec=None):
    kws = _tokens(query)
    vs = _vec_scores("episode", room, qvec, query)
    try:
        c = _conn()
        rows = c.execute(
            "select id,start_id,end_id,start_ts,end_ts,members,keywords,text from episode where room=? "
            "order by end_ts desc limit 600",
            (room,),
        ).fetchall()
        c.close()
    except Exception:
        return []
    out = []
    for eid, sid, eid2, st, et, members, kws_, text in rows:
        hit = sum(1 for w in kws if w and (w in (text or "") or w in (kws_ or "") or w in (members or "")))
        cos = vs.get(eid, 0.0)
        if hit == 0 and cos < SEM_MIN:
            continue
        s = hit * 1.5 + (1.0 if any(w in (members or "") for w in kws) else 0)
        s += _sem(cos)
        s *= 0.6 + 0.4 * _fresh(et)
        out.append((s, eid, sid, eid2, st, et, members, text))
    out.sort(key=lambda x: -x[0])
    return out[:limit]


def _episode_facts(room, eps, qvec=None, per=12, maxn=4, cap=300):
    """话题扩展：命中的话题段内，按语义相关度挑出事实补充上下文。

    段内事实可能多达十几条，直接按 id 取会漏掉真正被问到的细节，
    因此用 vec 表里现成的 fact 向量做一次余弦排序。
    """
    try:
        c = _conn()
        cand, seen = [], set()
        vs = _vec_scores("fact", room, qvec) if qvec else {}
        for item in eps:
            sid, rid = item[2], item[3]
            if not sid or not rid:
                continue
            rows = c.execute(
                "select id,subject,attr,value from fact where room=? "
                "and src_msg>=? and src_msg<=? order by id limit ?",
                (room, sid, rid, per)).fetchall()
            for fid, sub, attr, val in rows:
                key = (sub, attr)
                if key in seen:
                    continue
                seen.add(key)
                cand.append((vs.get(fid, 0.0), sub, attr, val))
        c.close()
        if not cand:
            return ""
        cand.sort(key=lambda x: -x[0])
        out, size = [], 0
        for cos, sub, attr, val in cand:
            if len(out) >= maxn:
                break
            line = "· %s（%s）：%s" % (sub, attr, memory._clean(val, 70))
            if size + len(line) > cap:
                break
            out.append(line)
            size += len(line)
        return ("【同段补充事实】\n" + "\n".join(out)) if out else ""
    except Exception:
        return ""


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
            if used + len(line) > budget * 0.22:
                break
            lines.append(line)
            used += len(line)
        if lines:
            parts.append("【群约定与长期话题】\n" + "\n".join(lines))

    qvec = None
    if query:
        vv = embed.embed([query])
        qvec = vv[0] if vv else None

    fs = search_facts(room, query, limit=10, qvec=qvec)
    if fs:
        lines = []
        for _s, sub, attr, val, ts, _hit in fs:
            line = "· %s（%s）：%s  [%s]" % (
                sub, attr, memory._clean(val, 90),
                time.strftime("%m-%d", time.localtime(ts)) if ts else "?")
            if used + len(line) > budget * 0.5:
                break
            lines.append(line)
            used += len(line)
        if lines:
            block = "【已知事实】\n" + "\n".join(lines)
            parts.append(block)
            used += 12

    eps = search_episodes(room, query, limit=5, qvec=qvec)
    if eps:
        lines = []
        for _s, _eid, _sid, _rid, st, et, members, text in eps:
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
            tail = _episode_facts(room, eps[:3], qvec)
            if tail:
                parts.append(tail)
                used += len(tail)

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
    """记忆引擎统计：总量、分群明细、向量分布、模型与巩固时间，供 8900 大屏使用。"""
    if not init():
        return {}
    try:
        c = _conn()
        where, args = ("where room=?", (room,)) if room else ("", ())
        ep = c.execute("select count(1) from episode " + where, args).fetchone()[0]
        ft = c.execute("select count(1) from fact " + where, args).fetchone()[0]
        pf = c.execute("select count(1) from profile " + where, args).fetchone()[0]
        vc = c.execute("select count(1) from vec " + where, args).fetchone()[0]
        rows = c.execute("select room,count(1) from episode group by room").fetchall()
        ek = c.execute("select kind,count(1) from vec group by kind").fetchall()
        dims = c.execute("select dim,count(1) from vec group by dim order by 2 desc").fetchall()

        rooms = {}
        for (r,) in c.execute("select room from memo order by room").fetchall():
            rooms[r] = {}
        for (r,) in c.execute("select distinct room from episode").fetchall():
            rooms.setdefault(r, {})
        for r in list(rooms):
            def _n(sql):
                try:
                    return int(c.execute(sql, (r,)).fetchone()[0] or 0)
                except Exception:
                    return 0
            rooms[r] = {
                "messages": _n("select count(1) from msg where room=?"),
                "episodes": _n("select count(1) from episode where room=?"),
                "facts": _n("select count(1) from fact where room=?"),
                "profile": _n("select count(1) from profile where room=?"),
                "vectors": _n("select count(1) from vec where room=?"),
                "last_ts": _n("select coalesce(max(ts),0) from msg where room=?"),
                "last_ep": _n("select coalesce(max(end_ts),0) from episode where room=?"),
                "memo_upto": _n("select coalesce(max(upto_id),0) from memo where room=?"),
                "memo_mtime": _n("select coalesce(max(mtime),0) from memo where room=?"),
            }
        last_memo = c.execute("select coalesce(max(mtime),0) from memo").fetchone()[0]
        recent_facts = c.execute(
            "select count(1) from fact where mtime>=?", (int(time.time()) - 86400,)).fetchone()[0]
        sample = []
        for sub, attr, val, ts, r in c.execute(
                "select subject,attr,value,ts,room from fact order by mtime desc limit 6"):
            sample.append({"room": r, "subject": sub, "attr": attr, "value": val, "ts": ts})
        c.close()
        from . import settings
        st = embed.status()
        return {"episodes": int(ep or 0), "facts": int(ft or 0), "profile": int(pf or 0),
                "vectors": int(vc or 0), "by_room": dict(rows), "rooms": rooms,
                "vec_by_kind": dict(ek), "dims": {str(d): int(n) for d, n in dims},
                "last_memo_ts": int(last_memo or 0), "facts_24h": int(recent_facts or 0),
                "facts_sample": sample,
                "db_mb": round(os.path.getsize(memory.DB_PATH) / 1048576.0, 2),
                "budget": int(settings.load().get("memory_budget") or 900), "embed": st,
                "ts": int(time.time())}
    except Exception as e:
        return {"err": "%s: %s" % (type(e).__name__, e)}
