#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自愈守护：检查发送 API 与自动回复进程，缺哪个拉起哪个。

用法：python -m wxbot keeper（建议 cron 每分钟执行一次）
开关：var/DAEMON_OFF 存在时不再拉起自动回复（临时停用）。
"""
import os
import socket
import subprocess
import sys

from . import settings

ROOT = settings.ROOT
VAR = settings.ensure_var_dir()
LOG_DIR = VAR


def port_open(port):
    s = socket.socket()
    s.settimeout(1.5)
    try:
        s.connect(("127.0.0.1", int(port)))
        return True
    except Exception:
        return False
    finally:
        s.close()


def running(pattern):
    """只在真正的 python 进程里找，避免 sh -c 包装脚本里含关键词造成误判。"""
    r = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
    me = str(os.getpid())
    for pid in (x.strip() for x in r.stdout.split()):
        if not pid or pid == me:
            continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                parts = [p.decode("utf-8", "replace") for p in f.read().split(b"\0") if p]
        except Exception:
            continue
        if not parts or "python" not in os.path.basename(parts[0]):
            continue
        if pattern in " ".join(parts):
            return True
    return False


def start(module_cmd, log_name):
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env["PYTHONPATH"] = os.path.join(ROOT, "src") + ((":" + env["PYTHONPATH"]) if env.get("PYTHONPATH") else "")
    f = open(os.path.join(LOG_DIR, log_name), "a")
    p = subprocess.Popen([sys.executable, "-m", "wxbot"] + module_cmd, cwd=ROOT,
                         stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                         start_new_session=True, env=env)
    print("start %s pid=%d" % (" ".join(module_cmd), p.pid))
    return p


def gui_guard():
    """保证微信主窗口尺寸与 X 屏幕一致；掉到登录小窗时自动点“进入微信”。"""
    sh = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "deploy", "gui_guard.sh")
    sh = os.path.normpath(sh)
    if not os.path.exists(sh):
        return
    try:
        subprocess.run(["sh", sh], timeout=40, capture_output=True)
    except Exception:
        pass


def main():
    cfg = settings.load()
    try:
        gui_guard()
    except Exception:
        pass
    acts = []
    if not port_open(cfg["send_port"]):
        start(["send-api"], "send_api.log")
        acts.append("send-api")
    if os.path.exists(os.path.join(VAR, "DAEMON_OFF")):
        pass
    elif not running("wxbot auto-reply"):
        start(["auto-reply"], "auto_reply_stdout.log")
        acts.append("auto-reply")
    if acts:
        print("kept alive:", ",".join(acts))
    return 0


def supervise(interval=60):
    """常驻守护：每 interval 秒做一次自愈检查（容器内由 init 脚本拉起）。"""
    import fcntl
    import time
    lock_path = os.path.join(VAR, ".supervisor.lock")
    lk = open(lock_path, "w")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another supervisor alive, exit", flush=True)
        return 0
    lk.write(str(os.getpid()))
    lk.flush()
    print("wxbot supervisor start", flush=True)
    while True:
        try:
            main()
        except Exception as e:
            print("keeper err", repr(e), flush=True)
        time.sleep(interval)


if __name__ == "__main__":
    sys.exit(main())
