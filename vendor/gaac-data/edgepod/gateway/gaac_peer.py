#!/usr/bin/env python3
"""透明端口接管的会话归属：按 TCP 对端找到发起连接的进程，再按进程组归到评测运行器登记的 trial。

选手 Agent 直接连标准推理端口（如 http://127.0.0.1:8000/v1），地址里没有 /s/<trial_id>/ 前缀，也不配代理。
计量网关在接管端口收到连接后：
1. 用对端地址（客户端 IP:端口）查出持有该套接字的进程：Linux 读 /proc/net/tcp{,6} 与 /proc/<pid>/fd，
   其他系统用 lsof；
2. 按运行器写的登记表（JSON：{"trials": {trial_id: {"pgid": .., "track": ..}}}）把进程归到 trial：
   进程组号相同，或祖先进程是某个 trial 的组长；
3. 每条连接只查一次。查不到时，若登记表里只有一个在途 trial 就归给它，否则记为未归属。

登记表由运行器原子写入（先写临时文件再改名），计量网关只读。
"""
from __future__ import annotations

import ipaddress
import json
import os
import subprocess
import sys
import threading
import time


def _hex_ip(h):
    b = bytes.fromhex(h)
    if len(b) == 4:
        return ipaddress.IPv4Address(b[::-1])
    addr = ipaddress.IPv6Address(b"".join(b[i:i + 4][::-1] for i in range(0, 16, 4)))
    return addr.ipv4_mapped or addr


def _norm(ip):
    a = ipaddress.ip_address(ip.split("%")[0])
    return getattr(a, "ipv4_mapped", None) or a


# ---------------------------------------------------------------- 登记表

def write_registry(path, trials):
    """运行器调用：trials = {trial_id: {"pgid": int, "track": str}}。"""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"schema": "gaac-session-registry/1", "updated_unix": time.time(), "trials": trials}, f)
    os.replace(tmp, path)


class Registry:
    """运行器侧：线程安全地登记与注销在途 trial。"""

    def __init__(self, path):
        self.path = path
        self.trials = {}
        self.lock = threading.Lock()
        write_registry(path, {})

    def add(self, trial_id, pgid, track):
        with self.lock:
            self.trials[trial_id] = {"pgid": pgid, "track": track}
            write_registry(self.path, dict(self.trials))

    def remove(self, trial_id):
        with self.lock:
            self.trials.pop(trial_id, None)
            write_registry(self.path, dict(self.trials))


def read_registry(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("trials") or {}
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------- 对端进程

def _procs_linux():
    out = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat", encoding="utf-8", errors="replace") as f:
                s = f.read()
            rest = s[s.rfind(")") + 2:].split()
            out[int(d)] = (int(rest[1]), int(rest[2]))
        except (OSError, IndexError, ValueError):
            continue
    return out


def _procs_ps():
    out = {}
    try:
        text = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return out
    for line in text.split("\n"):
        f = line.split()
        if len(f) == 3 and f[0].isdigit():
            out[int(f[0])] = (int(f[1]), int(f[2]))
    return out


def _peer_pid_linux(cip, cport, sport, procs, candidates):
    want = _norm(cip)
    inode = None
    for name in ("tcp", "tcp6"):
        try:
            with open(f"/proc/net/{name}", encoding="ascii") as f:
                lines = f.read().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            p = line.split()
            if len(p) < 10:
                continue
            lip, lport = p[1].split(":")
            _, rport = p[2].split(":")
            if int(lport, 16) == cport and int(rport, 16) == sport and _hex_ip(lip) == want:
                inode = p[9]
                break
        if inode:
            break
    if not inode:
        return None
    target = f"socket:[{inode}]"
    order = list(candidates) + [p for p in procs if p not in candidates]  # 先查登记 trial 的进程，通常一轮命中
    for pid in order:
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    if os.readlink(f"/proc/{pid}/fd/{fd}") == target:
                        return pid
                except OSError:
                    continue
        except OSError:
            continue
    return None


def _peer_pid_lsof(cip, cport, sport):
    try:
        text = subprocess.run(["lsof", "-nP", "-w", f"-iTCP:{cport}", "-sTCP:ESTABLISHED", "-F", "pn"],
                              capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    pid = None
    for line in text.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and "->" in line:
            local, _, remote = line[1:].partition("->")
            lhost, _, lport = local.rpartition(":")
            _, _, rport = remote.rpartition(":")
            try:
                if lport == str(cport) and rport == str(sport) and _norm(lhost.strip("[]")) == _norm(cip):
                    return pid
            except ValueError:
                continue
    return None


def _members(procs, pgid):
    m = {p for p, (_, g) in procs.items() if g == pgid}
    if pgid in procs:
        m.add(pgid)
    changed = True
    while changed:
        changed = False
        for p, (pp, _) in procs.items():
            if p not in m and pp in m:
                m.add(p)
                changed = True
    return m


def attribute(client_ip, client_port, server_port, registry_path, retries=5, wait_s=0.1):
    """返回 (trial_id | None, track | None, how)。how ∈ peer、sole、unattributed。"""
    linux = sys.platform.startswith("linux") and os.path.exists("/proc/net/tcp")
    for attempt in range(retries):
        trials = read_registry(registry_path)
        if trials:
            procs = _procs_linux() if linux else _procs_ps()
            members = {tid: _members(procs, int(t["pgid"])) for tid, t in trials.items()}
            cand = set().union(*members.values()) if members else set()
            pid = (_peer_pid_linux(client_ip, client_port, server_port, procs, cand) if linux
                   else _peer_pid_lsof(client_ip, client_port, server_port))
            if pid is not None:
                for tid, m in members.items():
                    if pid in m:
                        return tid, trials[tid].get("track"), "peer"
        if attempt < retries - 1:
            time.sleep(wait_s)  # 运行器登记与进程派生之间的极短窗口
    if len(trials) == 1:
        tid, t = next(iter(trials.items()))
        return tid, t.get("track"), "sole"
    return None, None, "unattributed"
