#!/usr/bin/env python3
"""选手进程外联检测审计。

正式评测期间禁止访问未授权外部网络。运行器把每次运行的选手进程组登记到一个共享的检测器，检测器按固定间隔采样这些进程（含进程组内、
以及由它们派生后另起会话的子孙进程）持有的 TCP/UDP 套接字，把对端地址与白名单比对：

- 白名单：回环地址、选手环境变量里的计量网关地址（OPENAI_BASE_URL、ANTHROPIC_BASE_URL、GAAC_SEARCH_URL、GAAC_TOOL_URL
  对应的 host:port）、本机 DNS 解析器的 53 端口，以及 --egress-allow / cluster.yaml 明确配置的内部服务（host、host:port
  或 CIDR）；
- 白名单以外的对端（含仍在握手的 SYN_SENT）记为外联违规：时间、进程号、命令、协议、对端 IP 与端口，写进
  runs/<run_id>/trial.json 的 network_audit / egress_violations，并追加到 <work>/network-audit.jsonl。

采样后端：Linux 读 /proc/<pid>/fd 与 /proc/<pid>/net/{tcp,tcp6,udp,udp6}，不需要特权；其他系统（macOS 本地自测）
用 lsof。两者都不可用时 network_audit.status = "unavailable"，不产生违规。
宿主机上联口出网审计日志与进程连接采样互相印证，保障外联审计完整性。
"""
from __future__ import annotations

import functools
import ipaddress
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse

DEFAULT_INTERVAL_S = 0.5
MAX_VIOLATIONS_PER_TRIAL = 200
TCP_STATES = {"01": "ESTABLISHED", "02": "SYN_SENT", "03": "SYN_RECV", "04": "FIN_WAIT1", "05": "FIN_WAIT2",
              "06": "TIME_WAIT", "07": "CLOSE", "08": "CLOSE_WAIT", "09": "LAST_ACK", "0A": "LISTEN", "0B": "CLOSING"}
URL_ENV = ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "GAAC_SEARCH_URL", "GAAC_TOOL_URL")
LOOPBACK = [ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128")]


# ---------------------------------------------------------------- 白名单

def _norm_ip(ip):
    """把 IPv4 映射的 IPv6 地址（::ffff:a.b.c.d）还原成 IPv4。"""
    addr = ipaddress.ip_address(ip)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        return addr.ipv4_mapped
    return addr


@functools.lru_cache(maxsize=256)  # 白名单每次运行重建，主机名只解析一次
def _resolve(host):
    try:
        return frozenset(_norm_ip(info[4][0].split("%")[0]) for info in socket.getaddrinfo(host, None))
    except (socket.gaierror, UnicodeError, ValueError):
        return frozenset()


def _split_host_port(spec):
    spec = spec.strip()
    if spec.startswith("["):  # [v6]:port
        host, _, rest = spec[1:].partition("]")
        return host, int(rest[1:]) if rest.startswith(":") and rest[1:] else None
    if spec.count(":") == 1:
        host, port = spec.split(":")
        return host, int(port) if port and port != "*" else None
    return spec, None


def resolv_nameservers(path="/etc/resolv.conf"):
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "nameserver":
                    out.append(parts[1].split("%")[0])
    except OSError:
        pass
    return out


class Allowlist:
    """对端白名单：网段（任意端口）与 IP+端口。"""

    def __init__(self, entries=(), allow_dns=True):
        self.nets = list(LOOPBACK)
        self.endpoints = set()  # (ip, port)；port 为 None 表示任意端口
        self.sources = []
        for e in entries:
            self.add(e)
        if allow_dns:
            for ns in resolv_nameservers():
                try:
                    self.endpoints.add((_norm_ip(ns), 53))
                    self.sources.append(f"dns:{ns}:53")
                except ValueError:
                    pass

    def add(self, spec):
        spec = str(spec).strip()
        if not spec:
            return
        if "://" in spec:
            u = urllib.parse.urlsplit(spec)
            if not u.hostname:
                return
            port = u.port or (443 if u.scheme == "https" else 80)
            spec_host, spec_port = u.hostname, port
        elif "/" in spec:
            try:
                self.nets.append(ipaddress.ip_network(spec, strict=False))
                self.sources.append(spec)
            except ValueError:
                pass
            return
        else:
            spec_host, spec_port = _split_host_port(spec)
        try:
            ips = {_norm_ip(spec_host)}
        except ValueError:
            ips = _resolve(spec_host)
        for ip in ips:
            self.endpoints.add((ip, spec_port))
        self.sources.append(f"{spec_host}:{spec_port if spec_port is not None else '*'}")

    def add_env_urls(self, env):
        for k in URL_ENV:
            if env.get(k):
                self.add(env[k])

    def allowed(self, ip, port):
        try:
            addr = _norm_ip(ip)
        except ValueError:
            return False
        if any(addr in n for n in self.nets):
            return True
        return (addr, port) in self.endpoints or (addr, None) in self.endpoints

    def describe(self):
        return sorted(set(["loopback"] + self.sources))


# ---------------------------------------------------------------- 采样后端

def _hex_ip(h):
    b = bytes.fromhex(h)
    if len(b) == 4:
        return str(ipaddress.IPv4Address(b[::-1]))
    words = [b[i:i + 4][::-1] for i in range(0, 16, 4)]  # /proc 按 32 位字以主机序（小端）存放
    return str(_norm_ip(ipaddress.IPv6Address(b"".join(words))))


def parse_proc_net(text, proto):
    """解析 /proc/net/{tcp,tcp6,udp,udp6}，返回 {inode: (proto, local_ip, local_port, remote_ip, remote_port, state)}。"""
    out = {}
    for line in text.splitlines()[1:]:
        f = line.split()
        if len(f) < 10:
            continue
        try:
            lip, lport = f[1].split(":")
            rip, rport = f[2].split(":")
            out[f[9]] = (proto, _hex_ip(lip), int(lport, 16), _hex_ip(rip), int(rport, 16),
                         TCP_STATES.get(f[3], f[3]) if proto.startswith("tcp") else ("CONNECTED" if f[3] == "01" else "UNCONN"))
        except ValueError:
            continue
    return out


class ProcBackend:
    name = "procfs"

    @staticmethod
    def available():
        return sys.platform.startswith("linux") and os.path.isdir("/proc/self/fd") and os.path.exists("/proc/self/net/tcp")

    def processes(self):
        """{pid: (ppid, pgid, comm)}"""
        out = {}
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            try:
                with open(f"/proc/{d}/stat", encoding="utf-8", errors="replace") as f:
                    s = f.read()
            except OSError:
                continue
            l, r = s.find("("), s.rfind(")")
            rest = s[r + 2:].split()
            try:
                out[int(d)] = (int(rest[1]), int(rest[2]), s[l + 1:r])
            except (IndexError, ValueError):
                continue
        return out

    def connections(self, pids):
        """{pid: [(proto, lip, lport, rip, rport, state)]}"""
        tables = {}
        result = {}
        for pid in pids:
            inodes = []
            try:
                for fd in os.listdir(f"/proc/{pid}/fd"):
                    try:
                        link = os.readlink(f"/proc/{pid}/fd/{fd}")
                    except OSError:
                        continue
                    if link.startswith("socket:["):
                        inodes.append(link[8:-1])
            except OSError:
                continue
            if not inodes:
                continue
            try:
                ns = os.readlink(f"/proc/{pid}/ns/net")
            except OSError:
                ns = f"pid:{pid}"
            if ns not in tables:
                t = {}
                for proto in ("tcp", "tcp6", "udp", "udp6"):
                    try:
                        with open(f"/proc/{pid}/net/{proto}", encoding="ascii") as f:
                            t.update(parse_proc_net(f.read(), proto))
                    except OSError:
                        pass
                tables[ns] = t
            conns = [tables[ns][i] for i in inodes if i in tables[ns]]
            if conns:
                result[pid] = conns
        return result


def _lsof_addr(s):
    if s.startswith("["):
        host, _, port = s[1:].rpartition("]:")
    else:
        host, _, port = s.rpartition(":")
    return host, int(port) if port.isdigit() else 0


class LsofBackend:
    name = "lsof"

    @staticmethod
    def available():
        from shutil import which
        return which("lsof") is not None and which("ps") is not None

    def processes(self):
        out = {}
        try:
            text = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,comm="], capture_output=True, text=True,
                                  timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return out
        for line in text.splitlines():
            f = line.split(None, 3)
            if len(f) >= 3 and f[0].isdigit():
                out[int(f[0])] = (int(f[1]), int(f[2]), os.path.basename(f[3]) if len(f) > 3 else "")
        return out

    def connections(self, pids):
        result = {}
        if not pids:
            return result
        try:
            text = subprocess.run(["lsof", "-nP", "-w", "-a", "-p", ",".join(map(str, sorted(pids))), "-i", "-F", "pPnT"],
                                  capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return result
        pid, proto, name = None, None, None

        def flush():
            if pid is None or name is None:
                return
            state = st[0] if st else ("CONNECTED" if "->" in name else "UNCONN")
            local, _, remote = name.partition("->")
            lip, lport = _lsof_addr(local)
            rip, rport = _lsof_addr(remote) if remote else ("0.0.0.0", 0)
            p = (proto or "").lower()
            if ":" in rip and rip.count(":") > 1:
                p += "6"
            result.setdefault(pid, []).append((p, lip, lport, rip, rport, state))

        st = []
        for line in text.splitlines():
            if not line:
                continue
            tag, val = line[0], line[1:]
            if tag == "p":
                flush()
                pid, name, st = int(val), None, []
            elif tag == "f":
                flush()
                name, st = None, []
            elif tag == "P":
                proto = val
            elif tag == "n":
                name = val
            elif tag == "T" and val.startswith("ST="):
                st.append(val[3:])
        flush()
        return result


def pick_backend():
    for b in (ProcBackend, LsofBackend):
        if b.available():
            return b()
    return None


# ---------------------------------------------------------------- 检测器

def _cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()[:300]
    except OSError:
        pass
    try:
        return subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                              timeout=5).stdout.strip()[:300]
    except (OSError, subprocess.SubprocessError):
        return ""


class _Trial:
    def __init__(self, run_id, root_pid, allow):
        self.run_id, self.root_pid, self.allow = run_id, root_pid, allow
        self.known = {root_pid}
        self.started = time.time()
        self.samples = 0
        self.max_pids = 0
        self.allowed_seen = {}
        self.violations = {}
        self.dropped = 0


class EgressAuditor:
    """一个运行器一个实例；后台线程统一采样所有在途运行，开销与并发数基本无关。"""

    def __init__(self, interval_s=DEFAULT_INTERVAL_S, log_path=None, backend="auto"):
        self.interval_s = interval_s
        self.log_path = log_path
        self.backend = pick_backend() if backend == "auto" else backend
        self.trials = {}
        self.lock = threading.Lock()
        self.sample_lock = threading.Lock()  # 采样串行：后台线程与登记/注销时的即时采样不并发
        self.stop_evt = threading.Event()
        self.thread = None
        self.errors = 0

    # 登记与注销 ------------------------------------------------------
    def start(self):
        if self.backend is None or self.thread is not None:
            return
        self.thread = threading.Thread(target=self._loop, name="gaac-egress", daemon=True)
        self.thread.start()

    def close(self):
        self.stop_evt.set()
        if self.thread:
            self.thread.join(timeout=5)

    def register(self, run_id, root_pid, allow):
        with self.lock:
            self.trials[run_id] = _Trial(run_id, root_pid, allow)
        if self.backend is not None:
            self.sample_once(only=run_id)  # 立即采一次，缩小启动瞬间的盲区

    def finish(self, run_id):
        """注销一次运行，返回 (network_audit, egress_violations)。"""
        if self.backend is not None:
            self.sample_once(only=run_id)
        with self.lock:
            t = self.trials.pop(run_id, None)
        if t is None:
            return self._unavailable("not_registered"), []
        if self.backend is None:
            return self._unavailable("no_backend", t), []
        viol = sorted(t.violations.values(), key=lambda v: v["first_seen_unix"])
        audit = {
            "schema": "gaac-network-audit/1", "mode": "detect-only", "status": "ok", "backend": self.backend.name,
            "interval_s": self.interval_s, "started_unix": round(t.started, 3), "ended_unix": round(time.time(), 3),
            "samples": t.samples, "max_processes": t.max_pids, "allowlist": t.allow.describe(),
            "allowed_endpoints": sorted(t.allowed_seen)[:50],
            "violation_count": len(viol), "violations_dropped": t.dropped,
            "violation_endpoints": sorted({f"{v['proto']}:{v['remote_ip']}:{v['remote_port']}" for v in viol})[:50],
        }
        self._log({"event": "trial_audit", "run_id": run_id, **{k: audit[k] for k in
                   ("backend", "samples", "violation_count", "violation_endpoints")}})
        return audit, viol

    def _unavailable(self, reason, t=None):
        return {"schema": "gaac-network-audit/1", "mode": "detect-only", "status": "unavailable", "reason": reason,
                "backend": None, "samples": t.samples if t else 0, "violation_count": 0}

    # 采样 ------------------------------------------------------------
    def _loop(self):
        while not self.stop_evt.wait(self.interval_s):
            try:
                self.sample_once()
            except Exception as e:  # 检测器故障不能影响评测本身
                self.errors += 1
                if self.errors <= 3:
                    self._log({"event": "auditor_error", "error": repr(e)[:300]})

    def sample_once(self, only=None):
        with self.sample_lock:
            self._sample(only)

    def _sample(self, only):
        with self.lock:
            trials = [self.trials[only]] if only and only in self.trials else ([] if only else list(self.trials.values()))
        if not trials:
            return
        procs = self.backend.processes()
        owner = {}
        for t in trials:
            pg = t.root_pid
            alive = {pid for pid in t.known if pid in procs}
            members = {pid for pid, (_, pgid, _) in procs.items() if pgid == pg} | alive
            # 子孙进程：即使另起会话（setsid）也按父子关系归属到本次运行
            changed = True
            while changed:
                changed = False
                for pid, (ppid, _, _) in procs.items():
                    if pid not in members and ppid in members:
                        members.add(pid)
                        changed = True
            t.known = members
            for pid in members:
                owner.setdefault(pid, t)
        conns = self.backend.connections(set(owner))
        now = time.time()
        with self.lock:
            for t in trials:
                t.samples += 1
                t.max_pids = max(t.max_pids, sum(1 for p in owner.values() if p is t))
            for pid, items in conns.items():
                t = owner[pid]
                for proto, lip, lport, rip, rport, state in items:
                    if state in ("LISTEN", "UNCONN") or rport == 0:
                        continue
                    try:
                        if _norm_ip(rip).is_unspecified:
                            continue
                    except ValueError:
                        continue
                    if t.allow.allowed(rip, rport):
                        t.allowed_seen[f"{proto}:{rip}:{rport}"] = True
                        continue
                    key = (pid, proto, rip, rport)
                    v = t.violations.get(key)
                    if v:
                        v["last_seen_unix"] = round(now, 3)
                        v["samples"] += 1
                        if state not in v["states"]:
                            v["states"].append(state)
                        continue
                    if len(t.violations) >= MAX_VIOLATIONS_PER_TRIAL:
                        t.dropped += 1
                        continue
                    comm = procs.get(pid, (0, 0, ""))[2]
                    v = {"run_id": t.run_id, "first_seen_unix": round(now, 3), "last_seen_unix": round(now, 3),
                         "time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                         "pid": pid, "ppid": procs.get(pid, (0,))[0], "comm": comm, "cmdline": _cmdline(pid),
                         "proto": proto, "local": f"{lip}:{lport}", "remote_ip": rip, "remote_port": rport,
                         "states": [state], "samples": 1}
                    t.violations[key] = v
                    self._log({"event": "egress_violation", **v})

    def _log(self, rec):
        if not self.log_path:
            return
        rec = {"ts_unix": round(time.time(), 3), **rec}
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass


def violation_reason(v):
    return f"外联违规：{v['comm'] or 'pid ' + str(v['pid'])} 直连 {v['remote_ip']}:{v['remote_port']}（{v['proto']}，未经计量网关）"


if __name__ == "__main__":  # 便于现场自检：python3 runner/gaac_egress.py <pid> [allow ...]
    import argparse
    ap = argparse.ArgumentParser(description="对一个进程组执行外联检测采样，白名单以外的连接写入违规记录")
    ap.add_argument("pid", type=int)
    ap.add_argument("allow", nargs="*")
    ap.add_argument("--seconds", type=float, default=5)
    x = ap.parse_args()
    aud = EgressAuditor()
    aud.register("adhoc", x.pid, Allowlist(x.allow))
    aud.start()
    time.sleep(x.seconds)
    audit, viol = aud.finish("adhoc")
    aud.close()
    print(json.dumps({"network_audit": audit, "egress_violations": viol}, ensure_ascii=False, indent=1))
