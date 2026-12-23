"""Offline plan by default. All live tools require the explicit run subcommand."""

import argparse
import hashlib
import os
from dataclasses import asdict
from pathlib import Path

from .agent import Harness, gaps, plan
from .common import ROOT, encode, load


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(prog="python3 -m axplus")
    p.add_argument("action", choices=["plan", "run", "verify", "status", "report"], nargs="?", default="plan")
    p.add_argument("--config", default=ROOT / "config/development.json", type=Path)
    p.add_argument("--goals", nargs="+", default=["all"])
    p.add_argument("--out", type=Path)
    a = p.parse_args()
    if a.action == "report":
        if not a.out:
            p.error("需要 --out 指向已有 JSON 报告的目录")
        from .html_report import run_report

        run_report(a.out)
        print(a.out / "report.html")
        return 0
    if a.action == "verify":
        lock = load(ROOT / "vendor/lock.json")
        for f, sha in lock["sha256"].items():
            if hashlib.sha256((ROOT / "vendor/gaac-data" / f).read_bytes()).hexdigest() != sha:
                p.error("哈希不符 " + f)
        print("gaac-data", lock["commit"], len(lock["sha256"]), "files OK")
        return 0
    if a.action == "status":
        if not a.out:
            p.error("需要 --out")
        print(encode(load(a.out / "memory.json")))
        return 0
    cfg = load(a.config)
    tools = plan(cfg, a.goals)
    if a.action == "plan":
        data = [dict(**asdict(t), missing=gaps(t, cfg)) for t in tools.values()]
        print(encode(dict(metrics=sorted({i for t in tools.values() for i in t.metrics}), tools=data)))
        return 0
    if not a.out:
        p.error("需要 --out 指定本地证据目录")
    for k in ("rounds", "task_slots", "background_c", "probe_sessions", "cache_concurrency"):
        if type(cfg[k]) is not int or cfg[k] < 1:
            p.error(k + " 必须为正整数")
    for k in ("concurrency", "stress_concurrency"):
        if not cfg[k] or any(type(n) is not int or n < 1 for n in cfg[k]):
            p.error(k + " 需要正整数序列")
    report = Harness(cfg, a.goals, a.out).run()
    print(encode(report))
    if cfg["mode"] in ("acceptance", "formal") and not report["evidence_ready"]:
        return 2
    return 2 if report["gaps"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
