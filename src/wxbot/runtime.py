#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""执行环境抽象：同一套代码支持两种运行位置。

docker 模式：代码跑在宿主机，通过 docker exec / docker cp 操作微信容器。
local  模式：代码直接跑在微信容器内，命令与文件都在本地。
"""
import os
import shutil
import subprocess

from . import settings


def cfg():
    return settings.load()


def sh(script, timeout=45):
    """在微信所在的 X11 会话里执行 shell 命令"""
    c = cfg()
    if c["mode"] == "local":
        cmd = ["sh", "-c", "export DISPLAY=%s; %s" % (c["display"], script)]
    else:
        cmd = ["docker", "exec", c["container"], "sh", "-c",
               "export DISPLAY=%s; %s" % (c["display"], script)]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 1, "", "timeout")


def pull_db(rel_path, dst, suffixes=("", "-wal"), timeout=120):
    """把容器内数据库文件（含 -wal）复制到本地 dst 前缀。

    rel_path 为相对 data_dir 的路径，例如 message/message_0.db。
    返回成功复制的文件数。
    """
    c = cfg()
    src_base = os.path.join(c["data_dir"], rel_path)
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    ok = 0
    for suf in suffixes:
        src = src_base + suf
        target = dst + suf
        if c["mode"] == "local":
            try:
                if os.path.exists(src):
                    shutil.copyfile(src, target)
                    ok += 1
            except Exception:
                pass
        else:
            r = subprocess.run(["docker", "cp", "%s:%s" % (c["container"], src), target],
                               capture_output=True, timeout=timeout)
            if r.returncode == 0:
                ok += 1
    return ok


def db_path(rel_path):
    """直接可读的数据库路径（仅 local 模式可用）"""
    c = cfg()
    return os.path.join(c["data_dir"], rel_path)


def derive_key(salt, key_hex=None):
    import hashlib
    key = key_hex or cfg()["db_key"]
    return hashlib.pbkdf2_hmac("sha512", bytes.fromhex(key), salt, 256000, dklen=32)
