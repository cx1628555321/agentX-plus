"""Two complementary execution tools: AgentX raw_payload and time-preserving DAG replay."""

import json
import os
import shutil
import signal
import subprocess
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .common import digest, encode, rows, save
from .wire import Meter, boundary


def freeze(gw, session, *, streaming_copy=False):
    if not session or Path(session).name != session:
        raise ValueError("非法会话名")
    captures = rows(gw / "capture" / f"{session}.jsonl")
    requests = [r for r in rows(gw / "requests.jsonl") if r["session_id"] == session]
    by_id = {r["request_id"]: r for r in requests}
    ids = [c["request_id"] for c in captures]
    if not ids or len(set(ids)) != len(ids) or len(by_id) != len(requests) or set(ids) != set(by_id):
        raise ValueError("Trace 重复、缺失或多余请求")
    parts = []
    for c in sorted(captures, key=lambda x: x["started_unix"]):
        r = by_id[c["request_id"]]
        if (c["session_id"], c["kind"], c["status"]) != (session, r["kind"], r["status"]):
            raise ValueError("Trace 身份或终态不一致")
        if r["kind"] != "model":
            continue
        req = c["request"]
        if req["method"] != "POST" or req["upstream_path"] != "/v1/chat/completions":
            raise ValueError("只支持 Chat Completions 回放")
        original = json.loads(req["body"])
        if Path(r["id"]).name != r["id"]:
            raise ValueError("非法请求号")
        forwarded = gw / "bodies" / (r["id"] + ".json")
        body = json.loads(forwarded.read_text()) if forwarded.is_file() else original
        if (
            not isinstance(body.get("messages"), list)
            or (body.get("stream") is not True and not streaming_copy)
            or body.get("n", 1) != 1
        ):
            raise ValueError("缺 messages 或非单路流式请求")
        if body != original:
            original.setdefault("stream_options", {}).setdefault("include_usage", True)
            if original != body:
                raise ValueError("上游请求与录制内容不一致")
        source_hash = digest(body)
        if streaming_copy and body.get("stream") is not True:
            body = {
                **body,
                "stream": True,
                "stream_options": {"include_usage": True, "continuous_usage_stats": True},
            }
        if c["ended_unix"] < c["started_unix"]:
            raise ValueError("负时长")
        parts.append(
            dict(
                id=c["request_id"],
                session=session,
                agent=r.get("agent_id"),
                source_hash=source_hash,
                replay_hash=digest(body),
                body=body,
                start=c["started_unix"],
                end=c["ended_unix"],
            )
        )
    if not parts:
        raise ValueError("无模型请求")
    return parts


def sleep_until(t):
    time.sleep(max(0, t - time.monotonic()))


def batches(traces, c):
    if not traces or not all(traces):
        raise ValueError("没有可回放 Trace")
    return (traces * ((c + len(traces) - 1) // len(traces)))[: max(c, len(traces))]


def timed(meter, traces, c):
    """A root slot owns a whole timeline. Overlap replays concurrently and barriers await all predecessors."""

    def session(item):
        seq, trace = item
        epoch = time.monotonic()
        origin = trace[0]["start"]

        def turn(i, part, prior):
            # Wait for preceding work, then preserve only the recorded idle gap.
            # Earlier slow responses must not be charged a second time on faster runs.
            complete = [(p, j) for p, j in prior if p["end"] <= part["start"]]
            if complete:
                gap = part["start"] - max(p["end"] for p, j in complete)
                due = max(j.result()["end"] for p, j in complete) + gap
            else:
                due = epoch + part["start"] - origin
            sleep_until(due)
            return meter.send(part["body"], f"{seq}/{i}/{part['id']}")

        # Allocate by overlap depth, not by total number of turns.
        width = max(sum(p["start"] <= q["start"] < p["end"] for p in trace) for q in trace)
        with ThreadPoolExecutor(max(1, width)) as pool:
            prior = []
            for i, part in enumerate(trace):
                prior.append((part, pool.submit(turn, i, part, prior.copy())))
            return [job.result() for _, job in prior]

    with ThreadPoolExecutor(c) as pool:
        return list(pool.map(session, enumerate(batches(traces, c))))


def agentx(meter, traces, c):
    cfg = meter.config
    binary = shutil.which(cfg.get("aiperf", "aiperf"))
    if not binary:
        raise FileNotFoundError("需要 agentx-harness 的 aiperf 入口")
    tok = Path(cfg["tokenizer"]).resolve()
    if not tok.is_dir():
        raise ValueError("需要本地 tokenizer 目录")
    sessions = batches(traces, c)
    inp = meter.folder / "payloads"
    inp.mkdir()
    expected = Counter()
    for i, trace in enumerate(sessions):
        with (inp / f"{i:06}.jsonl").open("w") as f:
            for part in trace:
                expected[digest(part["body"])] += 1
                f.write(encode(part["body"]) + "\n")
    with boundary(meter) as url:
        cmd = [
            binary,
            "profile",
            "--input-file",
            str(inp),
            "--model",
            cfg["model"],
            "--custom-dataset-type",
            "raw_payload",
            "--tokenizer",
            str(tok),
            "--streaming",
            "--url",
            url,
            "--concurrency",
            str(c),
            "--num-conversations",
            str(len(sessions)),
            "--dataset-sampling-strategy",
            "sequential",
            "--output-artifact-dir",
            str(meter.folder / "aiperf"),
        ]
        save(meter.folder / "argv.json", cmd)
        with (meter.folder / "engine.log").open("w") as log:
            proc = subprocess.Popen(
                cmd,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env={
                    **os.environ,
                    # A cache hit on 1.0.14 can skip raw_payload worker initialization.
                    # Do not persist captured prompts in the cross-run dataset cache.
                    "AIPERF_DATASET_MMAP_CACHE_ENABLED": "false",
                    "HF_HUB_OFFLINE": "1",
                    "HF_DATASETS_OFFLINE": "1",
                    "TRANSFORMERS_OFFLINE": "1",
                },
            )
            try:
                code = proc.wait(timeout=cfg.get("engine_timeout_s", 1800))
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
    if not (meter.folder / "sent.jsonl").exists():
        raise ValueError(
            f"AgentX exit={code} 未发出请求，查看 engine.log 和 aiperf/profile_export.jsonl"
        )
    actual = Counter(r["hash"] for r in meter.records())
    if actual != expected or code:
        raise ValueError(f"AgentX exit={code}, 实发与计划匹配={actual == expected}，查看 engine.log")


def replay(folder, cfg, traces, c, engine):
    meter = Meter(folder, cfg)
    {"agentx": agentx, "timed": timed}[engine](meter, traces, c)
    report = meter.report()
    if cfg.get("length_buckets"):
        from .metrics import length_groups

        save(
            folder / "lengths.json",
            length_groups(meter.records(), cfg["length_buckets"]),
        )
    return report
