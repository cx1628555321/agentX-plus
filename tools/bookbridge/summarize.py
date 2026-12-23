"""Audit repeated BookBridge trials against wire records and AgentX profile exports."""

import argparse
import hashlib
import math
from collections import Counter
from pathlib import Path

from axplus import metrics as m
from axplus.common import digest, load, rows, save
from axplus.replay import freeze


def check(condition, source):
    if not condition:
        raise ValueError(f"Inconsistent evidence in {source}")


def concurrency_run(path, expected, slo):
    d = path / "evidence"
    sent = rows(d / "sent.jsonl")
    terminal = rows(d / "terminal.jsonl")
    profile = rows(d / "aiperf" / "profile_export.jsonl")
    check(Counter(r["hash"] for r in sent) == expected, d)
    check(
        Counter((r["id"], r["key"], r["hash"]) for r in terminal)
        == Counter((r["id"], r["key"], r["hash"]) for r in sent),
        d,
    )
    check(
        Counter(r["metadata"]["x_request_id"] for r in profile)
        == Counter(r["key"] for r in sent),
        d,
    )
    metrics = m.inference([r["id"] for r in sent], terminal, slo)
    check(load(path / "result.json")["metrics"] == metrics, d)
    peak = max(
        sum(y["send"] <= x["send"] < y["end"] for y in terminal) for x in terminal
    )
    return terminal, dict(
        peak=peak,
        seconds=metrics["INF-6"]["seconds"],
        p95_ms=metrics["INF-2"]["p95"],
        goodput=metrics["INF-6"]["value"],
    )


def summarize(root):
    base = root / "results"
    source = load(base / "baseline/freeze/result.json")
    trials = load(base / "baseline/answer/result.json")["trials"]
    reconstructed = []
    artifacts = []
    for trial in trials:
        d = base / "baseline/answer/evidence" / Path(trial["folder"]).name
        reconstructed.append(freeze(d / "gateway", trial["trial"], streaming_copy=True))
        evidence = load(d / "quality.json")
        check(evidence["outputs"] == trial["artifact_hashes"], d)
        for artifact in evidence["outputs"]:
            p = d / "out" / artifact["path"]
            check(hashlib.sha256(p.read_bytes()).hexdigest() == artifact["sha256"], p)
            artifacts.append(
                dict(
                    task=trial["task"],
                    round=trial["round"],
                    sha256=artifact["sha256"],
                    qualified=trial["qualified"],
                    accepted=trial["accepted"],
                    audit=evidence["audit"]["verdict"],
                    score=evidence["grade"]["quality_score"],
                    accounting=evidence["accounting"]["ok"],
                )
            )
    check(
        reconstructed == source["traces"] and digest(reconstructed) == source["sha256"],
        base,
    )
    bodies = [r for s in source["traces"] for r in s]
    expected = Counter(digest(r["body"]) for r in bodies)
    check(all(r["replay_hash"] == digest(r["body"]) for r in bodies), base)
    report = dict(
        sessions=len(source["traces"]),
        calls=len(bodies),
        distinct_payloads=len(expected),
        trace_sha256=source["sha256"],
        concurrency={},
    )
    report["artifacts"] = artifacts
    slo = load(base / "cli1/settings.json")["slo"]
    report["slo"] = slo
    for c in (1, 2, 4):
        data = []
        windows = []
        for suffix in ("", "b", "c"):
            path = base / f"cli{c}{suffix}"
            check(load(path / "settings.json")["slo"] == slo, path)
            records, window = concurrency_run(
                path / f"agentx-reference-{c}", expected, slo
            )
            check(window["peak"] <= c, path)
            data.extend(records)
            windows.append(window)
        good = [r for r in data if m.good(r, slo)]
        passed = [r for r in data if m.ok(r)]
        ttft = [r["ttft_ms"] for r in passed]
        tp = [m.tpot(r) for r in passed if r.get("chunks") != 1]
        duration = math.fsum(w["seconds"] for w in windows)
        report["concurrency"][str(c)] = dict(
            requests=len(data),
            succeeded=len(passed),
            within_slo=len(good),
            peak=[w["peak"] for w in windows],
            ttft_p50_ms=m.pct(ttft, 50),
            ttft_p95_ms=m.pct(ttft, 95),
            tpot_n=sum(t is not None for t in tp),
            tpot_p50_ms=m.pct(tp, 50),
            tpot_p90_ms=m.pct(tp, 90),
            seconds=duration,
            goodput=len(good) / duration,
            runs=windows,
        )
    cache = base / "cache/cache"
    off, on = [
        rows(cache / f"evidence/{mode}/terminal.jsonl") for mode in ("off", "on")
    ]
    for samples in (off, on):
        check(Counter(x["hash"] for x in samples) == expected, cache)
    result = load(cache / "result.json")["metrics"]["KV-2"]
    check(
        m.cache(
            off, on, result["verified"], load(base / "cache/settings.json")["min_pairs"]
        )["KV-2"]
        == result,
        cache,
    )
    report["cache"] = dict(
        result,
        off_hits=sum(x["cached"] > 0 for x in off),
        on_hits=sum(x["cached"] > 0 for x in on),
    )
    report["monitors"] = {}
    for path in sorted(base.glob("*/monitor.jsonl")):
        samples = rows(path)
        valid = [r for r in samples if "error" not in r]
        report["monitors"][path.parent.name] = dict(
            samples=len(valid),
            errors=len(samples) - len(valid),
            maxima={
                k: max((r[k] for r in valid if k in r), default=None)
                for k in (
                    "used_mb",
                    "temperature",
                    "power_w",
                    "num_requests_running",
                    "num_requests_waiting",
                    "num_preemptions_total",
                    "kv_cache_usage_perc",
                )
            },
        )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("run", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    save(args.output, summarize(args.run))
