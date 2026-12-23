import json
import re
import sys
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from axplus.agent import Harness, plan
from axplus.common import ROOT, load, rows, save
from axplus.metrics import IDS
from axplus.wire import serve


class Local(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(200)
        if "tool_choice" in data:
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            fn = dict(name=data["tools"][0]["function"]["name"], arguments="{}")
            self.wfile.write(
                json.dumps(dict(choices=[dict(message=dict(tool_calls=[dict(function=fn)]))])).encode()
            )
            return
        if "messages" not in data:
            self.end_headers()
            self.wfile.write(b"{}")
            return
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        content = "hello"
        if len(data["messages"]) == 5:
            a, b = re.findall("[0-9a-f]{16}", json.dumps(data["messages"]))
            content = json.dumps(dict(session=a, version=2, value=b))
        for i, text in enumerate([content, " "]):
            time.sleep(0.002)
            event = dict(
                id="local",
                object="chat.completion.chunk",
                model="mock",
                created=int(time.time()),
                choices=[dict(index=0, delta=dict(content=text), finish_reason="stop" if i else None)],
                usage=dict(
                    prompt_tokens=10,
                    completion_tokens=(i + 1) * 3,
                    total_tokens=10 + (i + 1) * 3,
                    prompt_tokens_details=dict(cached_tokens=0),
                ),
            )
            self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")


def configure(d, url):
    cfg = load(ROOT / "config/development.json")
    worker = str(ROOT / "tests/worker.py")
    command = [sys.executable, worker, "hook"]
    cli = d / "fake-aiperf"
    cli.write_text(
        f'#!{sys.executable}\nimport runpy\nrunpy.run_path({worker!r},run_name="__main__")\n'
    )
    cli.chmod(0o700)
    cfg.update(
        agent=[sys.executable, worker, "agent"],
        upstream=url,
        tools={"test": url},
        aiperf=str(cli),
        tokenizer=str(d),
        graders={k: command for k in cfg["task_tracks"]},
        state_verifier=command,
        pressure_verifier=command,
        cache_control=command,
        accounting=command,
        planner=dict(url=url + "/planner", model="mock"),
        concurrency=[1],
        stress_concurrency=[2],
        wait_s=0.02,
        timeout_s=3,
        background_c=1,
        fault_delay_s=0.01,
        probe_sessions=2,
    )
    cfg["resilience"].update(
        window_s=0.18, per_window=2, observe=3, k=2, min_rps=0.01, background_per_window=5, min_bg=2
    )
    for track, files in [
        ("finance", ["sheet.xlsx", "summary.md"]),
        ("ppt", ["slides.pptx"]),
        ("deep-research", ["research.md"]),
    ]:
        file = d / (track + ".json")
        save(
            file,
            dict(
                track=track,
                task_id=track,
                prompt="Test " + track,
                time_limit_s=10,
                deliverables=[dict(path=n) for n in files],
                grading=dict(pass_score=60),
            ),
        )
        cfg["tasks"].append(str(file))
    return cfg


class Workflow(unittest.TestCase):
    def test_offline_catalog(self):
        p = plan(load(ROOT / "config/development.json"), ["all"])
        self.assertEqual(set(IDS), {i for t in p.values() for i in t.metrics})
        self.assertEqual(len(p), 23)

    def test_end_to_end_synthetic(self):
        with tempfile.TemporaryDirectory() as tmp, serve(Local) as url:
            d = Path(tmp)
            cfg = configure(d, url)
            root = d / "run"
            reference = Harness(cfg, ["quality"], d / "unified")
            reference.run()
            cfg["frozen_traces"] = reference.result("answer")["trials"]
            agent = Harness(cfg, ["all"], root)
            report = agent.run()
            if report["gaps"]:
                print(report["gaps"])
                for f in list(root.glob("answer/**/quality.json"))[:1]:
                    print(f.read_text()[:1500])
            self.assertEqual({}, report["gaps"])
            self.assertEqual([], report["unmeasured"])
            self.assertEqual([], report["missing_tracks"])
            html = (root / "report.html").read_text()
            self.assertEqual(cfg["mode"], "practice")
            self.assertIn("练习运行", html)
            self.assertEqual(html.count('data-covered="1"'), 15)
            self.assertIn('id="pressure"', html)
            self.assertEqual(agent.result("probe-both")["metrics"]["E3.4"]["value"], 100)
            self.assertEqual(agent.result("fault-interrupt")["metrics"]["AG-5"]["value"], 100)
            self.assertEqual(agent.result("cost")["metrics"]["mixed"]["AG-3"]["value"], 3)
            self.assertEqual(agent.memory["answer"]["policy"], "model")
            events = rows(root / "events.jsonl")
            self.assertEqual(report, Harness(cfg, ["all"], root).run())
            self.assertEqual(events, rows(root / "events.jsonl"))
            save(root / "answer/result.json", {})
            with self.assertRaises(ValueError):
                Harness(cfg, ["all"], root).run()

    def test_missing_dependencies_still_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(load(ROOT / "config/development.json"), ["quality", "KV-2"], tmp)
            result = h.run()
            self.assertIn("answer", result["gaps"])
            self.assertIn("cache", result["gaps"])
            self.assertIn("待复核场景", (Path(tmp) / "report.html").read_text())
            for name in ["performance-report", "quality-report"]:
                self.assertTrue((Path(tmp) / (name + ".json")).exists())
