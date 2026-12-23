"""Execute a single lab goal against a prepared local service. Never starts or stops a model."""

import argparse
import json
import sys
import time
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from axplus.agent import Harness
from axplus.common import ROOT, append, load, save
from axplus.telemetry import gpu, scrape
from axplus.wire import serve
from tools.bookbridge.target import DEFAULT_BOOKBRIDGE, interpreter

LAB = Path(__file__).parent.resolve()
BB_TOOLS = LAB.parent / "bookbridge"
FACTS = {"ppt": [120, 160], "finance": [74, 99], "deep-research": [210, 245]}


def reference(track):
    a, b = FACTS[track]
    return dict(
        url=f"https://lab.invalid/orders/{track}",
        text=f"In Q1 there were {a} orders. In Q2 there were {b} orders. Figures are counts of orders.",
    )


class LocalTools(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/resolve":
            terms = dict(body["glossary"])
            for k, v in {
                "衣袋": "pocket",
                "梨": "pear",
                "雨伞": "umbrella",
                "蓝色的盒子": "blue box",
            }.items():
                if k in body["text"]:
                    terms.setdefault(k, v)
            result = {"glossary": terms}
        elif self.path == "/read" and body["id"] in FACTS:
            result = reference(body["id"])
        else:
            self.send_error(404)
            return
        payload = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def office_tasks(folder):
    tasks = []
    for track, values in FACTS.items():
        names = {
            "ppt": ["orders.pptx"],
            "finance": ["orders.xlsx", "result.md"],
            "deep-research": ["result.md"],
        }[track]
        spec = dict(
            track=track,
            task_id=track,
            task_set="practice",
            schema="gaac-task/1",
            needs_search=True,
            prompt="Extract the quarterly order counts in the supplied local source. Identify whether orders grew or fell.",
            time_limit_s=60,
            deliverables=[dict(path=n, min_bytes=20) for n in names],
            grading=dict(
                kind="orders",
                pass_score=100,
                reference=dict(values=values, **reference(track)),
            ),
        )
        f = folder / "tasks" / (track + ".json")
        save(f, spec)
        tasks.append(str(f))
    return tasks


def prepare(r, folder, case, base, url, *, bb=DEFAULT_BOOKBRIDGE):
    cfg = load(ROOT / "config/development.json")
    cfg.update(
        model="gaac-qwen3-4b",
        upstream="http://127.0.0.1:18080",
        task_slots=1,
        concurrency=[1, 2, 4],
        task_tracks=["deep-research"],
        streaming_copy=True,
        length_buckets=[200, 512, 2048],
        timeout_s=30,
        probe_template=dict(enable_thinking=False),
        probe_sessions=2,
        background_c=2,
        wait_s=1.5,
        aiperf=str(r / ".venv/bin/aiperf"),
        tokenizer=load(r / "original.json")["command"][4],
        cache_control=[sys.executable, str(r / "switch.py")],
        hook_timeout_s=190,
        min_pairs=6,
        adaptive=load(LAB / "adaptive.json"),
        tools={"terms": url} if url else {},
        search=url,
    )
    cfg["resilience"].update(
        window_s=6,
        per_window=4,
        background_per_window=32,
        max_inflight=3,
        min_bg=4,
        observe=4,
        k=3,
        min_rps=0.6,
        success_pct=98,
        p95_ms=500,
    )
    if case == "mixed":
        cfg.update(
            task_tracks=list(FACTS),
            tasks=office_tasks(folder),
            agent=[str(r / "office/bin/python"), "-B", str(LAB / "office.py")],
            delivery_signal=True,
            graders={
                k: [sys.executable, "-B", str(LAB / "judge.py"), "office"]
                for k in FACTS
            },
            gpu_observer=dict(service=str(r / "service.json")),
            accounting={
                "leases": str(folder / "answer/evidence/allocation.json"),
                "scenario_cny_per_gpu_hour": 1,
            },
        )
        goals = ["cost"]
    elif case in ("recovery", "faults", "translation"):
        names = (
            ["chapters"] if case == "recovery" else ["scene", "glossary", "chapters"]
        )
        bb = bb.resolve()
        verifier = [sys.executable, "-B", str(BB_TOOLS / "verify.py")]
        cfg.update(
            tasks=[
                str(bb / "examples/gaac/core-metrics" / (k + ".json")) for k in names
            ],
            agent=[
                str(interpreter(bb, require_entry=False)),
                "-B",
                str(BB_TOOLS / "durable.py"),
                str(bb),
            ],
            graders={
                "deep-research": [
                    sys.executable,
                    "-B",
                    str(LAB / "judge.py"),
                    "translation",
                ]
            },
            delivery_signal=True,
            state_verifier=verifier,
            checkpoint_verifier=verifier,
            fault_delay_s=0.25,
        )
        goals = {
            "translation": ["answer", "freeze"],
            "recovery": ["fault-interrupt"],
            "faults": ["fault-context", "fault-tool_timeout"],
        }[case]
    else:
        cfg.update(frozen_traces=load(base / "answer/result.json")["trials"])
        goals = {
            "pressure": ["pressure"],
            "combined": ["probe-both"],
            "kv": ["probe-plain", "probe-wait", "probe-competition", "probe-both"],
            "cache": ["cache"],
            "replay": ["agentx-reference-2", "timed-reference-1"],
        }[case]
    return cfg, goals


def main():
    p = argparse.ArgumentParser()
    p.add_argument(
        "case",
        choices=[
            "pressure",
            "kv",
            "combined",
            "mixed",
            "faults",
            "translation",
            "recovery",
            "cache",
            "replay",
        ],
    )
    p.add_argument("--lab", type=Path, required=True)
    p.add_argument(
        "--bb", type=Path, default=DEFAULT_BOOKBRIDGE,
        help="翻译、恢复与故障场景使用的 BookBridge 工程，默认使用仓内副本",
    )
    p.add_argument("--baseline", type=Path)
    p.add_argument("--name")
    args = p.parse_args()
    r = args.lab.resolve()
    name = args.name or args.case
    if not name.isidentifier():
        raise ValueError(name)
    folder = r / "results" / name
    folder.mkdir(parents=True, exist_ok=False)
    if (r / "STOP").exists() or load(r / "service.json")["state"] != "ready":
        raise ValueError("服务不可用或收到停止请求")
    with (
        serve(LocalTools)
        if args.case in ("mixed", "faults", "translation", "recovery")
        else nullcontext() as url
    ):
        cfg, goals = prepare(r, folder, args.case, args.baseline, url, bb=args.bb)
        save(folder / "settings.json", cfg)
        deadline = time.monotonic() + 180
        while True:
            initial = gpu()
            append(folder / "cooldown.jsonl", dict(at=time.time(), **initial))
            if (r / "STOP").exists() or time.monotonic() > deadline:
                raise RuntimeError("冷却超时或收到停止请求")
            if initial["temp_c"] <= 53:
                break
            time.sleep(3)
        probe = scrape(cfg)
        start = gpu()
        if (
            probe["num_requests_running"]
            or probe["num_requests_waiting"]
            or start["temp_c"] >= 80
        ):
            raise ValueError("请等待设备空闲")
        save(
            folder / "start.json",
            dict(at=time.time(), gpu=start, service=load(r / "service.json")),
        )
        try:
            report = Harness(cfg, goals, folder).run()
            print(name, report["measured"], report["gaps"], flush=True)
        finally:
            save(folder / "end.json", dict(at=time.time(), gpu=gpu()))


if __name__ == "__main__":
    main()
