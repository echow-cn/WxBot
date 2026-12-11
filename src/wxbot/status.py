#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运行状态汇总：配置、窗口、发送 API、自动回复进程、在线通知状态。"""
import json
import os
import subprocess
import urllib.request

from . import settings
from . import wx_send_api as W


def _api_health():
    cfg = settings.load()
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/health" % cfg["send_port"], timeout=3) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        return {"ok": False, "err": str(e)}


def _proc():
    r = subprocess.run(["pgrep", "-af", "wxbot auto-reply"], capture_output=True, text=True)
    return [x for x in r.stdout.strip().split("\n") if x]


def collect():
    cfg = settings.load()
    wid, w, h = W.pick_window()
    return {
        "mode": cfg["mode"],
        "container": cfg["container"],
        "bot": cfg["bot_name"],
        "self_wxid": cfg["self_wxid"],
        "reply_rooms": cfg["reply_rooms"],
        "notify_rooms": cfg.get("notify_rooms"),
        "wechat_window": {"id": wid, "geo": [w, h]},
        "send_api": _api_health(),
        "auto_reply": _proc(),
        "daemon_off": os.path.exists(os.path.join(settings.VAR_DIR, "DAEMON_OFF")),
    }
