#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一配置加载。

优先级：环境变量 > config/config.json > 内置默认值。
真实密钥只放在 config/config.json 或环境变量中，该文件不纳入 Git。
"""
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_PATH = os.environ.get("WXBOT_CONFIG") or os.path.join(ROOT, "config", "config.json")
VAR_DIR = os.environ.get("WXBOT_VAR") or os.path.join(ROOT, "var")

DEFAULTS = {
    # docker: 代码跑在宿主机，通过 docker exec 操作微信容器
    # local : 代码直接跑在微信容器内
    "mode": "docker",
    "container": "woc-wx-a2dc896f02",
    "display": ":1",
    "data_dir": "/config/xwechat_files/sn-forever_2549/db_storage",
    "db_key": "3fcdec9f732749659ba6b040988d6fcd9654fa035ef4449097b9ff2561691a08",
    "self_wxid": "sn-forever",
    "bot_name": "[發]",
    "send_port": 8910,
    "send_url": "http://127.0.0.1:8910/send",
    "reply_rooms": {
        "杠精俱乐部": "34495510426@chatroom",
        "研发的[發]": "56855718708@chatroom",
    },
    "notify_rooms": ["杠精俱乐部", "研发的[發]"],
    "deny_rooms": [],
    # 允许在群里下定时任务指令的 wxid 白名单；为空表示禁止所有人
    "task_admins": [],
    "poll_seconds": 2,
    # 群记忆：消息库路径与单次注入上下文的字符预算
    "memory_db": "",
    "memory_budget": 1500,
    "ai_timeout": 15,
    "notify_on_start": True,
    "notify_on_stop": True,
    "start_text": "【{bot}】已上线。群里 @我 即可收到自动回复。",
    "stop_text": "【{bot}】已下线，暂时不会自动回复。",
    "ai": {
        "provider": "deepseek",
        "fallback": "deepseek",
        "ark_key": "",
        "ark_base": "https://ark.cn-beijing.volces.com/api/v3",
        "ark_model": "ark_deepseek-v3-2-251201",
    },
}

_cfg = None


def _merge(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load(reload=False):
    global _cfg
    if _cfg is not None and not reload:
        return _cfg
    data = {}
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        pass
    cfg = _merge(DEFAULTS, data)
    # 环境变量覆盖
    env_map = {
        "WXBOT_MODE": "mode",
        "WX_MODE": "mode",
        "WX_CT": "container",
        "WX_DISPLAY": "display",
        "WX_SEND_PORT": "send_port",
        "WX_SEND_URL": "send_url",
        "WX_KEY": "db_key",
        "WX_DENY_ROOMS": None,
    }
    for env, key in env_map.items():
        val = os.environ.get(env)
        if val and key:
            cfg[key] = int(val) if key == "send_port" else val
    deny_env = os.environ.get("WX_DENY_ROOMS")
    if deny_env:
        cfg["deny_rooms"] = [x.strip() for x in deny_env.split(",") if x.strip()]
    admins_env = os.environ.get("WX_TASK_ADMINS")
    if admins_env:
        cfg["task_admins"] = [x.strip() for x in admins_env.split(",") if x.strip()]
    _cfg = cfg
    return cfg


def task_admins():
    """定时任务指令的授权 wxid 列表（小写比对）。"""
    return [str(x).strip().lower() for x in (load().get("task_admins") or []) if str(x).strip()]


def ensure_var_dir():
    os.makedirs(VAR_DIR, exist_ok=True)
    return VAR_DIR
