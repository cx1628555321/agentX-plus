"""Extract only the selected source blobs at a pinned gaac-data commit."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
ROOT = BASE / "vendor/gaac-data"
REV = "5c5f52021e5f6a2f23f5f62f862228ed8b396c72"
FILES = [
    "LICENSE",
    "NOTICE",
    "runner/gaac_eval_runner.py",
    "runner/gaac_canary.py",
    "runner/gaac_stats.py",
    "runner/gaac_egress.py",
    "edgepod/gateway/gaac_gateway.py",
    "edgepod/gateway/gaac_peer.py",
    "edgepod/gateway/gaac_search_mcp.py",
    "edgepod/ops-suite/lib/common.py",
    "trace_quality/tools/tq_rules.py",
    "trace_quality/tools/tq_content.py",
    "trace_quality/config/rules-0.3.2.json",
    "workload/tools/gaac_workload.py",
    "workload/tools/make_arrivals.py",
    "scorecard/tools/scorecard.py",
]


def extract(repo):
    sums = {}
    upstream = {}
    for name in FILES:
        data = subprocess.check_output(["git", "-C", repo, "show", f"{REV}:{name}"])
        upstream[name] = hashlib.sha256(data).hexdigest()
        if name == "runner/gaac_eval_runner.py":
            # Keep the original license and mark downstream modifications.
            for key in ("p", "path"):
                data = data.replace(
                    f'open({key}, encoding="utf-8", errors="replace").read()'.encode(),
                    f'pathlib.Path({key}).read_text(encoding="utf-8", errors="replace")'.encode(),
                )
            data = data.replace(
                b'json.load(open(p, encoding="utf-8"))',
                b'json.loads(pathlib.Path(p).read_text(encoding="utf-8"))',
            )
            data = data.replace(
                b"import argparse",
                b"# GAAC AgentX Plus modification: close text file readers.\nimport argparse",
                1,
            )
        dest = ROOT / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        sums[name] = hashlib.sha256(data).hexdigest()
    lock = dict(
        repo="https://github.com/gaac-org/gaac-data", commit=REV, sha256=sums, upstream_sha256=upstream
    )
    (BASE / "vendor/lock.json").write_text(json.dumps(lock, indent=2) + "\n")


if __name__ == "__main__":
    extract(sys.argv[1])
