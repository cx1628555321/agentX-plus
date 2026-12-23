"""Independent SQLite and gateway verifier. Never imports or resumes the tested agent."""

import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


def key(text):
    return hashlib.sha256(text.encode()).hexdigest()


def snapshot(folder):
    db = (folder / "durable/bookbridge.sqlite3").resolve()
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as c:
        job, status, source = c.execute("SELECT id,status,source FROM jobs").fetchone()
        pieces = c.execute(
            "SELECT idx,source,translation,status FROM chunks WHERE job_id=? ORDER BY idx",
            (job,),
        ).fetchall()
        ledger = c.execute(
            "SELECT idx,source,translation FROM commits WHERE job=? ORDER BY rowid",
            (job,),
        ).fetchall()
        calls = c.execute(
            "SELECT chunk_idx,stage,status FROM calls WHERE job_id=? ORDER BY rowid",
            (job,),
        ).fetchall()
    ready = {
        str(idx): key(s + "\0" + t)
        for idx, s, t, state in pieces
        if t and state in ("done", "needs_review")
    }
    writes = [str(idx) for idx, s, t in ledger]
    return dict(
        job=job,
        status=status,
        confirmed=ready,
        writes=writes,
        total=len(pieces),
        source=key(source),
        chunks_match=source == "".join(s for idx, s, t, state in pieces),
        ledger_match=all(
            ready.get(str(idx)) == key(s + "\0" + t) for idx, s, t in ledger
        ),
        calls=[str(i) for i, stage, status in calls],
        output=key("\n\n".join(t for i, s, t, state in pieces).strip() + "\n"),
    )


def review(data):
    root = Path(data["folder"])
    after = snapshot(root)
    if data.get("phase") == "checkpoint":
        return after
    task = json.loads((root / "task.json").read_text())
    src = json.loads(task["prompt"])["text"]
    output = root / "out" / task["deliverables"][0]["path"]
    writes = after["writes"]
    expected = {str(i) for i in range(after["total"])}
    valid = (
        after["source"] == key(src)
        and after["chunks_match"]
        and after["ledger_match"]
        and expected == set(writes) == set(after["confirmed"])
        and after["status"] in ("completed", "completed_with_warnings")
        and output.is_file()
        and key(output.read_text()) == after["output"]
    )
    records = [
        json.loads(line)
        for line in (root / "gateway/requests.jsonl").read_text().splitlines()
    ]
    for kind in ("model", "tool"):
        calls = [x for x in records if x["kind"] == kind]
        valid = valid and bool(calls) and calls[-1]["status"] == "ok"
        if data["fault"] == {"model": "context", "tool": "tool_timeout"}[kind]:
            valid = (
                valid
                and len(calls) >= 2
                and calls[0].get("http_status") == {"model": 400, "tool": 504}[kind]
            )
    retained = []
    if data["fault"] == "interrupt":
        before = data.get("before") or {}
        if not before or not before["confirmed"]:
            return dict(state_ok=None, writes=writes)
        checkpoint = set(data["checkpoint"])
        valid = (
            valid
            and data["resumed"]
            and before["job"] == after["job"]
            and set(before["confirmed"]) == checkpoint
            and after["calls"][: len(before["calls"])] == before["calls"]
        )
        retained = [
            i
            for i in checkpoint
            if before["confirmed"].get(i) == after["confirmed"].get(i)
            and i not in after["calls"][len(before["calls"]) :]
            and writes.count(i) == 1
        ]
        valid = valid and set(retained) == checkpoint
    return dict(
        state_ok=bool(valid and len(set(writes)) == len(writes)),
        writes=writes,
        retained=retained,
        after=after,
    )


if __name__ == "__main__":
    print(json.dumps(review(json.load(sys.stdin))))
