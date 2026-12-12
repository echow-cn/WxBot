#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WxBot 命令行入口。

  python -m wxbot send-api            启动发送 API（默认 127.0.0.1:8910）
  python -m wxbot fast-send 群名 文本 单次发送
  python -m wxbot auto-reply          启动 @ 自动回复守护
  python -m wxbot memory [stats|backfill N|build|recall|layers|vec]
                                      群记忆库统计 / 回填最近 N 条历史
  python -m wxbot notify start|stop   手动广播上下线
  python -m wxbot keeper              守护检查（cron 每分钟调用）
  python -m wxbot status              查看运行状态
  python -m wxbot task list|add|edit|del|on|off|show|tick
                                      定时任务增删改查/启停/手动触发
"""
import json
import os
import sys


def _usage():
    print(__doc__)
    return 2


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        return _usage()
    cmd = argv[0]

    if cmd == "send-api":
        from . import wx_send_api
        wx_send_api.main()
        return 0

    if cmd == "fast-send":
        from . import fast_send
        room = argv[1]
        text = argv[2] if len(argv) > 2 else "测试 %s" % os.getpid()
        print(json.dumps(fast_send.fast_send(room, text), ensure_ascii=False))
        return 0

    if cmd == "auto-reply":
        from . import wx_auto_reply
        wx_auto_reply.main()
        return 0

    if cmd == "notify":
        from . import notify
        return notify.main(["notify"] + argv[1:])

    if cmd == "keeper":
        from . import keeper
        return keeper.main()

    if cmd == "supervisor":
        from . import keeper
        return keeper.supervise()

    if cmd in ("start", "stop"):
        from . import ops
        return ops.main(["ops", cmd])

    if cmd == "running":
        from . import ops
        return ops.main(["ops", "status"])

    if cmd == "task":
        from . import scheduler
        return scheduler.main(argv[1:])

    if cmd == "memory":
        from . import memory
        sub = argv[1] if len(argv) > 1 else "stats"
        if sub == "backfill":
            from . import wx_auto_reply
            n = int(argv[2]) if len(argv) > 2 else 200
            print(json.dumps(wx_auto_reply.backfill(n), ensure_ascii=False))
        elif sub == "build":
            from . import ai_reply, recall
            rooms = [argv[2]] if len(argv) > 2 and argv[2] != "all" else ["杠精俱乐部", "研发的[發]"]
            for r in rooms:
                total, rounds = 0, 0
                while rounds < 60:
                    n = recall.consolidate(r, ai_reply.extract,
                                           log=lambda *a: print(*a, file=sys.stderr))
                    total += n
                    rounds += 1
                    if n == 0:
                        break
                print(json.dumps({"room": r, "msgs": total, "layers": recall.stats(r)},
                                 ensure_ascii=False))
        elif sub == "recall":
            from . import recall
            room = argv[2] if len(argv) > 2 else "杠精俱乐部"
            q = argv[3] if len(argv) > 3 else ""
            print(recall.build_context(room, q, budget=1200))
        elif sub == "vec":
            from . import recall
            room = argv[2] if len(argv) > 2 and argv[2] != "all" else None
            n = recall.backfill_vec(room, log=lambda *a: print(*a, file=sys.stderr))
            print(json.dumps({"vectors_added": n, "layers": recall.stats(room)}, ensure_ascii=False))
        elif sub == "layers":
            from . import recall
            print(json.dumps(recall.stats(argv[2] if len(argv) > 2 else None), ensure_ascii=False))
        else:
            print(json.dumps(memory.stats(argv[2] if len(argv) > 2 else None), ensure_ascii=False))
        return 0

    if cmd == "status":
        from . import status
        print(json.dumps(status.collect(), ensure_ascii=False, indent=2))
        return 0

    return _usage()


if __name__ == "__main__":
    sys.exit(main())
