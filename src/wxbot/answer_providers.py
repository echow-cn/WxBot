#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回答来源选择器：DeepSeek / 火山 Ark（Marvis 同款模型）/ Marvis 云端网关（实验）

配置文件 answer_config.json（与本文件同目录）：
{
  "provider": "deepseek",          // deepseek | ark | marvis
  "fallback": "deepseek",          // 主通道失败时的兜底，留空表示不兜底
  "ark_key": "",                   // 火山方舟 API Key
  "ark_base": "https://ark.cn-beijing.volces.com/api/v3",
  "ark_model": "ark_deepseek-v3-2-251201"
}
也可以用环境变量覆盖：MARVIS_ANSWER_PROVIDER / ARK_API_KEY
"""
import json
import os
import re
import subprocess
import urllib.error
import urllib.request

try:
    from . import settings as _settings
except Exception:  # 独立运行
    import settings as _settings

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(_settings.ROOT, "config", "answer_config.json")
BRIDGE = os.path.join(HERE, "marvis_llm_bridge.js")
NODE = "/var/apps/nodejs_v22/target/bin/node"

DEFAULT_DEEPSEEK = {
    "base": "https://api.deepseek.com",
    "model": "deepseek-chat",
    "key": "",
}


class ProviderError(Exception):
    def __init__(self, provider, message):
        super().__init__(message)
        self.provider = provider
        self.message = message


# marvis 通道当前使用的会话 ID（由调用方按群设置，便于延续上下文）
CURRENT_CONV = ""


def set_conversation(conv_id):
    global CURRENT_CONV
    CURRENT_CONV = conv_id or ""


def load_config():
    """answer_config.json 优先，缺失项由 config/config.json 的 ai 段补足。"""
    cfg = {}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f) or {}
    except Exception:
        cfg = {}
    base = dict(_settings.load().get("ai") or {})
    base.update(cfg)
    return base


def active_provider():
    env = (os.environ.get("MARVIS_ANSWER_PROVIDER") or "").strip().lower()
    if env:
        return env
    return (load_config().get("provider") or "deepseek").strip().lower()


def _http_json(url, payload, headers, timeout):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _call_deepseek(payload, timeout):
    cfg = load_config()
    key = os.environ.get("DEEPSEEK_API_KEY") or cfg.get("deepseek_key") or DEFAULT_DEEPSEEK["key"]
    base = (cfg.get("deepseek_base") or DEFAULT_DEEPSEEK["base"]).rstrip("/")
    body = dict(payload)
    body["model"] = cfg.get("deepseek_model") or DEFAULT_DEEPSEEK["model"]
    return _http_json(base + "/chat/completions", body,
                      {"Content-Type": "application/json", "Authorization": "Bearer " + key}, timeout)


def _call_ark(payload, timeout):
    cfg = load_config()
    key = os.environ.get("ARK_API_KEY") or cfg.get("ark_key") or ""
    if not key:
        raise ProviderError("ark", "缺少 ARK_API_KEY，请在 answer_config.json 填写 ark_key")
    base = (cfg.get("ark_base") or "https://ark.cn-beijing.volces.com/api/v3").rstrip("/")
    body = dict(payload)
    body["model"] = cfg.get("ark_model") or "ark_deepseek-v3-2-251201"
    return _http_json(base + "/chat/completions", body,
                      {"Content-Type": "application/json", "Authorization": "Bearer " + key}, timeout)


REASON_PAT = re.compile(
    r"(用户问|用户想|用户要|需要实时|需要调用|调用\s*get_|工具不存在|"
    r"搜索结果[有里]|让我(先|来)|【本次任务】|【群聊消息】|【本次提问】|步骤[：:])")


def _looks_like_reasoning(text):
    """判断一段文本是不是模型的思考过程/工具流水，而不是给群里的答复"""
    t = (text or "").strip()
    if not t:
        return True
    head = t[:120]
    if REASON_PAT.search(head):
        return True
    if t.count("\n") >= 3 and REASON_PAT.search(t):
        return True
    return False


def _call_marvis(payload, timeout):
    """走本机 MarvisAgent（/agent 命名空间），拿到真正的 Marvis 回答。"""
    import marvis_agent_client

    msgs = payload.get("messages") or []
    sys_msg, user_msg = "", ""
    for m in msgs:
        if m.get("role") == "system" and not sys_msg:
            sys_msg = m.get("content") or ""
        elif m.get("role") == "user":
            user_msg = m.get("content") or ""
    text = user_msg.strip()
    if not text:
        raise ProviderError("marvis", "空提问")
    head = ("【本次任务】下面是微信群里的消息，请直接给出可以发到群里的答复：中文、"
            "不要反问、不要 Markdown、控制在 200 字内，需要事实或实时信息先自己查证。"
            "只输出答复正文，不要输出分析过程、不要写“收到/开始处理/我来”这类话，"
            "答复必须单独另起一行并以“答复：”开头。\n")
    if sys_msg:
        head += "【补充约束】" + sys_msg[:500] + "\n"
    text = head + "\n【群聊消息】\n" + text
    try:
        ans = marvis_agent_client.ask(text, CURRENT_CONV or "conv_wx_default",
                                      timeout=int(payload.get("_timeout") or timeout))
    except Exception as e:
        raise ProviderError("marvis", "agent 通道失败：" + str(e)[:150])
    if not ans:
        raise ProviderError("marvis", "agent 未返回内容")
    # 只取“答复：”之后的正文，丢掉模型自述的思考过程
    m = re.split(r"答复[：:]", ans)
    if len(m) > 1 and m[-1].strip():
        ans = m[-1].strip()
    else:
        # 没有答复标记，说明模型只吐了思考过程/工具流水，直接判失败走 fallback
        raise ProviderError("marvis", "未按要求输出答复正文，疑似只返回了思考过程")
    ans = re.sub(r"^(好的|收到)[，,。]\s*", "", ans)
    if _looks_like_reasoning(ans):
        raise ProviderError("marvis", "返回内容疑似思考过程，已丢弃")
    if len(ans) > 600:
        raise ProviderError("marvis", "返回内容过长，疑似未收敛")
    return {"choices": [{"message": {"role": "assistant", "content": ans}}]}


_CALLERS = {"deepseek": _call_deepseek, "ark": _call_ark, "marvis": _call_marvis}


def chat(payload, timeout=45, provider=None):
    """按配置选通道（可用 provider 指定），失败时按 fallback 兜底；返回 (响应, 实际通道)"""
    cfg = load_config()
    provider = (provider or active_provider()).strip().lower()
    fallback = (cfg.get("fallback") or "").strip().lower()
    errors = []
    for name in [provider] + ([fallback] if fallback and fallback != provider else []):
        fn = _CALLERS.get(name)
        if not fn:
            errors.append(name + ": 未知通道")
            continue
        try:
            return fn(payload, timeout), name
        except ProviderError as e:
            errors.append(name + ": " + e.message)
        except urllib.error.HTTPError as e:
            errors.append(name + ": HTTP %s" % e.code)
        except Exception as e:  # 网络、超时等
            errors.append(name + ": " + type(e).__name__)
    raise ProviderError(provider, "；".join(errors) or "无可用通道")


def status():
    cfg = load_config()
    return {
        "provider": active_provider(),
        "fallback": cfg.get("fallback") or "",
        "ark_key_set": bool(os.environ.get("ARK_API_KEY") or cfg.get("ark_key")),
        "config": CONFIG_PATH,
    }


if __name__ == "__main__":
    print(json.dumps(status(), ensure_ascii=False, indent=2))
