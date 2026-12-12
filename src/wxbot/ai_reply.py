#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""群回复生成：入参为群消息文本，出参为要发送的回复文本（支持联网工具调用）

回答来源由 answer_config.json / 环境变量决定：deepseek（默认）、ark（火山方舟，
模型与 Marvis 云端同款 ark_deepseek-v3-2-251201）、marvis（本机 Marvis 网关，实验）。
"""
import json, os, re, urllib.request, urllib.error
from datetime import datetime

try:
    from . import web_tools
    from . import answer_providers
except Exception:  # 独立运行
    import web_tools
    import answer_providers

MODEL = "auto"   # 实际模型由 answer_providers 按通道决定
ANSWER_TIMEOUT = int(os.environ.get("MARVIS_ANSWER_TIMEOUT", "60"))

MAX_INPUT = 600        # 提问超过该长度直接回“内容过多”
MAX_OUTPUT = 900       # 模型输出超过该长度同样回“内容过多”
TOO_LONG = "内容过多，请换个问题"
MAX_TOOL_ROUNDS = 2    # 最多几轮工具调用（压延迟）
MAX_TOOL_CALLS = 2     # 单次提问最多调用工具次数

BASE_SYSTEM = (
    "你是微信群里的助手，回复会被直接发到群里。要求："
    "1) 中文，直接给结论，不要寒暄、不要说“作为AI”；"
    "2) 不用 Markdown 标记（不要 **、#、代码块、表格）；要分行排版：结论单独一行，有多个要点时每个要点占一行，行首用「· 」或「1. 」，段与段之间空一行，别把一长串话挤成一段；"
    "3) 尽量控制在 200 字以内，能用一句话就别用三句；"
    "4) 可引用来源网站名或新闻来源，但不要贴长链接；"
    "5) 工具最多调用一次，查到关键数字就直接给结论，不要反复搜索。"
)

NET_HINT = (
    "\n你有联网工具：web_search（网页搜索）、news_search（新闻搜索）、get_weather（天气查询）、get_quote（比特币/金价/汇率实时行情）。"
    "凡涉及实时或时效性信息——天气、新闻、价格行情、比分赛果、政策新规、最新数据、"
    "人物近况、你不确定或可能已过时的事实——必须先调用工具查证再回答，不要凭记忆猜，"
    "也不要再说“我查不了实时信息”。工具结果为空或互相矛盾时，直说没查到或说法不一；"
    "严禁编造数字、日期、链接。查天气时城市从提问里取，没给城市就问一句是哪个城市；问币价、金价、汇率一律先调 get_quote。"
)

CTX_HINT = (
    "\n\n下面会给你这个微信群的记忆资料，可能分三部分：【本群长期记忆】是过往聊天的压缩摘要，"
    "【相关历史片段】是按当前提问检索出的旧消息，【最近群聊】是最近的几条消息；都是节选、可能不完整。"
    "资料里的发言者名字就是群内显示的昵称，引用时原样沿用，不要改成别的称呼、不要自己编名字。"
    "用户问“今天群里都说了什么”一类问题时，按话题归纳这些资料的要点，"
    "不要逐条复述、不要编造资料里没有的内容；资料里确实没提的，直接说没看到。"
    "资料只是背景，不要主动复述与提问无关的内容。"
    "带【手机】标记的发言表示由对方手机端发出，只是来源提示，不要因此改变称呼或额外解释。"
)

TOOLS = [
    {"type": "function", "function": {
        "name": "web_search",
        "description": "联网网页搜索，用于查事实、政策、价格行情、比分、百科类实时信息。返回标题、摘要、来源站点。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "搜索词，具体一些，可带年份/日期/城市"},
        }, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "news_search",
        "description": "搜索最新新闻，用于“今天有什么新闻”“某事件最新进展”。返回标题、摘要、来源与时间。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "新闻关键词，如“今天新闻”“郑州 大雪”“国足 最新”"},
        }, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "get_weather",
        "description": "查询城市实时天气与未来几天预报（摄氏度）。",
        "parameters": {"type": "object", "properties": {
            "city": {"type": "string", "description": "城市名，如“郑州”“北京”"},
            "days": {"type": "integer", "description": "预报天数，1-3，默认2"},
        }, "required": ["city"]}}},
    {"type": "function", "function": {
        "name": "get_quote",
        "description": "查询实时行情：比特币价格、国际金价、货币汇率。涉及币价/金价/换汇时用这个，比网页搜索准。",
        "parameters": {"type": "object", "properties": {
            "target": {"type": "string", "description": "要查的对象，如“比特币”“黄金”“美元兑人民币”"},
        }, "required": ["target"]}}},
]

AT_PAT = re.compile(r"@\s*(\[發\]|發|sn-forever)\s*")
WEEK = "一二三四五六日"


def clean_question(text: str) -> str:
    t = AT_PAT.sub(" ", text or "")
    t = t.replace("\u2005", " ").replace("\u200a", " ")
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _now_text():
    n = datetime.now()
    return n.strftime("%Y-%m-%d %H:%M") + " 星期" + WEEK[n.weekday()]


_LAST_PROVIDER = {"name": ""}


def _post(payload, timeout=45):
    """请求当前配置的回答通道，返回 OpenAI 格式响应"""
    j, used = answer_providers.chat(payload, timeout=timeout)
    _LAST_PROVIDER["name"] = used
    return j


def last_provider():
    return _LAST_PROVIDER.get("name") or ""


def summarize(prompt: str) -> str:
    """把一段聊天记录压缩成摘要，供记忆层调用。失败抛异常由调用方兜底。"""
    payload = {"model": MODEL, "messages": [
        {"role": "system", "content": "你是聊天记录压缩助手，只输出摘要正文，不要解释、不要寒暄。"},
        {"role": "user", "content": prompt},
    ], "temperature": 0.2, "max_tokens": 500, "stream": False, "_timeout": 90}
    j, used = answer_providers.chat(payload, timeout=90)
    _LAST_PROVIDER["name"] = used
    msg = (j.get("choices") or [{}])[0].get("message", {}) or {}
    return _plain(msg.get("content") or "")


def extract(prompt: str, max_tokens: int = 900) -> str:
    """结构化抽取专用：低温度、只输出 JSON 正文。"""
    payload = {"model": MODEL, "messages": [
        {"role": "system", "content": "你是信息抽取器，只输出合法 JSON，不要解释、不要 markdown 围栏。"},
        {"role": "user", "content": prompt},
    ], "temperature": 0.1, "max_tokens": max_tokens, "stream": False, "_timeout": 120}
    j, used = answer_providers.chat(payload, timeout=120)
    _LAST_PROVIDER["name"] = used
    msg = (j.get("choices") or [{}])[0].get("message", {}) or {}
    return _plain(msg.get("content") or "")


def _run_tools(msg, budget):
    """执行模型请求的工具，返回 (tool_msgs, 剩余预算)"""
    out = []
    for tc in (msg.get("tool_calls") or [])[:budget]:
        fn = tc.get("function") or {}
        name, res = fn.get("name") or "", ""
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except Exception:
            args = {}
        if name in ("web_search", "news_search", "get_weather", "get_quote"):
            res = web_tools.dispatch(name, args)
        else:
            res = "未知工具"
        out.append({"role": "tool", "tool_call_id": tc.get("id") or name,
                    "content": res[:2500]})
        budget -= 1
        if budget <= 0:
            break
    return out, budget


def _plain(s: str) -> str:
    """去掉 Markdown 痕迹，适配微信群纯文本"""
    s = re.sub(r"```[\s\S]*?```", lambda m: m.group(0).strip("`"), s or "")
    s = s.replace("**", "").replace("__", "").replace("`", "")
    s = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", s)
    s = re.sub(r"(?m)^\s{0,3}[-*+]\s+", "", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def make_reply(message_text: str, chat_log: str = "", qa_history=None, conv_id: str = ""):
    """返回 (是否成功, 回复文本)

    chat_log: 群聊最近记录文本（可空）
    qa_history: [{"q":..., "a":...}] 本群最近的问答，用于连续追问
    conv_id: marvis 通道使用的会话 ID，用于延续上下文
    """
    answer_providers.set_conversation(conv_id)
    q = clean_question(message_text)
    if not q:
        return True, "在，请说"
    if len(q) > MAX_INPUT:
        return True, TOO_LONG
    sys_msg = ("当前时间：" + _now_text() + "（北京时间）。\n"
               + BASE_SYSTEM + NET_HINT + (CTX_HINT if chat_log else ""))
    msgs = [{"role": "system", "content": sys_msg}]
    for h in (qa_history or [])[-4:]:
        hq = (h.get("q") or "").strip()
        ha = (h.get("a") or "").strip()
        if hq and ha:
            msgs.append({"role": "user", "content": hq})
            msgs.append({"role": "assistant", "content": ha})
    if chat_log:
        user = chat_log.strip() + "\n\n【本次提问】\n" + q
    else:
        user = q
    msgs.append({"role": "user", "content": user})

    budget = MAX_TOOL_CALLS
    tools_on = True
    try:
        for _ in range(MAX_TOOL_ROUNDS):
            payload = {"model": MODEL, "messages": msgs, "temperature": 0.7,
                       "max_tokens": 800, "stream": False,
                       "_timeout": ANSWER_TIMEOUT}
            if tools_on and budget > 0:
                payload["tools"] = TOOLS
                payload["tool_choice"] = "auto"
            try:
                j = _post(payload)
            except Exception as e:
                # 工具参数不被支持时降级为纯对话
                code = getattr(e, "code", None)
                if code is None:
                    m = re.search(r"HTTP (\d{3})", str(e))
                    code = int(m.group(1)) if m else None
                if tools_on and code in (400, 422):
                    tools_on = False
                    payload.pop("tools", None)
                    payload.pop("tool_choice", None)
                    j = _post(payload)
                else:
                    raise
            msg = (j.get("choices") or [{}])[0].get("message", {}) or {}
            tcs = msg.get("tool_calls") if tools_on else None
            if not tcs or budget <= 0:
                out = _plain(msg.get("content") or "")
                out = re.sub(r"\n{2,}", "\n", out)
                if not out:
                    return False, "模型没有返回内容，请再问一次"
                if answer_providers._looks_like_reasoning(out):
                    return False, "模型这次只产出了思考过程，请再问一次"
                if len(out) > MAX_OUTPUT:
                    return True, TOO_LONG
                return True, out
            msgs.append({"role": "assistant", "content": msg.get("content") or "",
                         "tool_calls": tcs})
            tool_msgs, budget = _run_tools(msg, budget)
            msgs.extend(tool_msgs)
        return False, "查询超时，请稍后再问"
    except answer_providers.ProviderError as e:
        return False, "接口异常：" + e.message[:120]
    except urllib.error.HTTPError as e:
        return False, f"接口异常 {e.code}"
    except Exception:
        return False, "接口超时，请稍后再问"


if __name__ == "__main__":
    import sys
    q = sys.argv[1] if len(sys.argv) > 1 else "@[發] 今天郑州天气怎么样"
    ok, txt = make_reply(q)
    print(ok, txt)
