#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""上下线通知：机器人启动 / 停止时，向所有监听群广播在线状态。

用法：
  python -m wxbot.notify start
  python -m wxbot.notify stop
  python -m wxbot.notify "自定义内容"
"""
import json
import sys
import time
import urllib.request

from . import settings


def _send_one(room, text):
    """优先走快链路（搜索点击 + 消息库确认），失败回退发送 API。"""
    cfg = settings.load()
    try:
        from . import fast_send as FS
        r = FS.fast_send(room, text, confirm=True)
        if r.get("ok"):
            return {"room": room, "ok": True, "wa": "confirmed", "verify": r.get("verify")}
        err = r.get("err") or "fast_send_failed"
    except Exception as e:
        err = repr(e)
    try:
        data = json.dumps({"room": room, "text": text}, ensure_ascii=False).encode()
        req = urllib.request.Request(cfg["send_url"], data=data,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=180) as r:
            body = r.read().decode()
        return {"room": room, "ok": '"ok": true' in body or '"ok":true' in body, "api": body[:120]}
    except Exception as e:
        return {"room": room, "ok": False, "err": (err + " " + repr(e)).strip()}


def notify(text, rooms=None):
    cfg = settings.load()
    rooms = rooms or cfg.get("notify_rooms") or list(cfg.get("reply_rooms", {}).keys())
    out = []
    for room in rooms:
        out.append(_send_one(room, text))
        time.sleep(1.2)   # 群之间留间隔，避免窗口切换抢焦点
    return out


def lifecycle(kind, extra=""):
    """kind: start / stop"""
    cfg = settings.load()
    bot = cfg.get("bot_name", "机器人")
    key = "start_text" if kind == "start" else "stop_text"
    body = (cfg.get(key) or ("【{bot}】已上线。" if kind == "start" else "【{bot}】已下线。")).format(bot=bot)
    stamp = time.strftime("%m-%d %H:%M")
    text = "%s\n（%s%s）" % (body, stamp, ("，" + extra) if extra else "")
    return notify(text)


def main(argv):
    action = (argv[1] if len(argv) > 1 else "start").strip()
    if action in ("start", "stop"):
        res = lifecycle(action)
    else:
        res = notify(action)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if all(x.get("ok") for x in res) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
