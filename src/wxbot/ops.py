#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键上下线：上线/下线前先向监听群广播状态。

  python -m wxbot start    清理停机标记 → 广播上线 → 拉起守护
  python -m wxbot stop     广播下线 → 停止守护 → 写停机标记
"""
import json
import os
import signal
import subprocess
import sys
import time

from . import notify, settings

VAR = settings.ensure_var_dir()
FLAG = os.path.join(VAR, "DAEMON_OFF")
PATTERNS = ["wxbot supervisor", "wxbot auto-reply", "wxbot send-api"]


def _pids():
    out = {}
    for pat in PATTERNS:
        r = subprocess.run(["pgrep", "-f", pat], capture_output=True, text=True)
        pids = [int(x) for x in r.stdout.split() if x.strip().isdigit()]
        out[pat] = [p for p in pids if p != os.getpid()]
    return out


def stop():
    open(FLAG, "w").close()
    res = notify.lifecycle("stop")
    for pat, pids in _pids().items():
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except Exception:
                pass
    time.sleep(2)
    left = _pids()
    for pat, pids in left.items():
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
    return {"notify": res, "killed": left}


def start(detach=True):
    if os.path.exists(FLAG):
        os.remove(FLAG)
    if any(_pids().values()):
        return {"ok": True, "already_running": _pids()}
    root = settings.ROOT
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env["PYTHONPATH"] = os.path.join(root, "src") + ((":" + env["PYTHONPATH"]) if env.get("PYTHONPATH") else "")
    log = open(os.path.join(VAR, "supervisor.log"), "a")
    p = subprocess.Popen([sys.executable, "-m", "wxbot", "supervisor"], cwd=root,
                         stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                         start_new_session=True, env=env)
    return {"ok": True, "supervisor_pid": p.pid}


def main(argv):
    act = (argv[1] if len(argv) > 1 else "status").strip()
    if act == "start":
        print(json.dumps(start(), ensure_ascii=False))
    elif act == "stop":
        print(json.dumps(stop(), ensure_ascii=False))
    else:
        print(json.dumps({"running": _pids(), "daemon_off": os.path.exists(FLAG)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
