"""Observe committed translation segments in the isolated practice CLI database.
Never changes the application DB or restores any state on the agent's behalf.
"""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path


def key(text):
    return hashlib.sha256(text.encode()).hexdigest()


def snapshot(db):
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)) as conn:
        parts = conn.execute(
            "SELECT job_id,idx,source,translation,status FROM chunks ORDER BY idx"
        ).fetchall()
        calls = conn.execute(
            "SELECT chunk_idx FROM calls WHERE stage='translate' ORDER BY rowid"
        ).fetchall()
    if not parts:
        return None
    ids = {i: key(s) for j, i, s, t, status in parts}
    return dict(
        job=parts[0][0],
        committed=[ids[i] for j, i, s, t, status in parts if t and status in ("done", "needs_review")],
        called=[ids[i] for (i,) in calls],
        total=len(parts),
    )


def atomic(p, data):
    temp = p.with_suffix(".tmp")
    temp.write_text(json.dumps(data))
    temp.replace(p)


def run(root, python):
    witness = Path(os.environ["GAAC_CHECKPOINT"])
    step = os.environ["GAAC_RESUME"]
    area = witness.parent / ("cli-" + step)
    area.mkdir()
    env = dict(
        os.environ, TMPDIR=str(area), BOOKBRIDGE_PYTHON=python, BOOKBRIDGE_GAAC_QWEN_NO_THINKING="1"
    )
    argv = [
        str(Path(root) / "run_task"),
        "--task",
        env["GAAC_TASK_PATH"],
        "--out",
        env["GAAC_OUTPUT_DIR"],
    ]
    p = subprocess.Popen(argv, env=env)
    last = None
    while p.poll() is None:
        for db in area.glob("bookbridge-gaac-*/bookbridge.sqlite3"):
            try:
                data = snapshot(db)
            except (OSError, sqlite3.Error):
                continue
            if not data or data == last:
                continue
            last = data
            atomic(area / "observed.json", data)
            if step == "0" and 0 < len(data["committed"]) < data["total"] and not witness.exists():
                atomic(witness, dict(confirmed=data["committed"], job=data["job"]))
        time.sleep(0.008)
    return p.returncode


def review(trial):
    root = Path(trial["folder"])
    result = dict(state_ok=None, writes=[])
    if not trial.get("resumed") or not trial.get("checkpoint"):
        return result
    files = [root / f"cli-{i}" / "observed.json" for i in (0, 1)]
    if not all(p.is_file() for p in files):
        return result
    before, after = [json.loads(p.read_text()) for p in files]
    confirmed = set(trial["checkpoint"])
    if not confirmed <= set(before["committed"]):
        return result
    repeated = sorted(confirmed.intersection(after["called"]))
    result.update(original_job=before["job"], resumed_job=after["job"], retranslated=repeated)
    if repeated and before["job"] != after["job"]:
        result.update(state_ok=False, retained=[])
    return result


if __name__ == "__main__":
    if sys.argv[1] == "run":
        sys.exit(run(*sys.argv[2:]))
    print(json.dumps(review(json.load(sys.stdin))))
