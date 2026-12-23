"""Local setup checks. Opt into a real BookBridge process with a loopback model."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch

from axplus.common import ROOT, load
from axplus.wire import serve
from taskforge.__main__ import arguments
from taskforge.drivers import doctor
from tools.bookbridge.quickstart import settings
from tools.bookbridge.target import DEFAULT_BOOKBRIDGE, interpreter
from tools.lab.run import prepare


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/v1/chat/completions" or request["model"] != "mock":
            return self.send_error(404)
        text = "At dawn the boatman delivered the letter. The reader put it into a blue box."
        result = dict(id="local", model="mock", object="chat.completion", created=1)
        self.send_response(200)
        if request.get("stream"):
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for i, part in enumerate([text[:20], text[20:]], 1):
                chunk = dict(
                    **result,
                    choices=[
                        dict(index=0, delta=dict(content=part), finish_reason="stop" if i == 2 else None)
                    ],
                    usage=dict(prompt_tokens=12, completion_tokens=i * 8, total_tokens=12 + i * 8),
                )
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
        else:
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            result.update(
                choices=[dict(index=0, message=dict(role="assistant", content=text), finish_reason="stop")],
                usage=dict(
                    prompt_tokens=12,
                    completion_tokens=16,
                    total_tokens=28,
                    prompt_tokens_details=dict(cached_tokens=0),
                ),
            )
            self.wfile.write(json.dumps(result).encode())


def cli(*args):
    return subprocess.run(
        [sys.executable, "-B", "-m", *args], cwd=ROOT, text=True, capture_output=True, timeout=90
    )


class QuickStart(unittest.TestCase):
    def test_checkout_has_the_default_target(self):
        bb = ROOT / "agents/bookbridge-agent"
        self.assertEqual(DEFAULT_BOOKBRIDGE, bb)
        self.assertTrue(os.access(bb / "run_task", os.X_OK))
        self.assertTrue((bb / "bookbridge/gaac_task.py").is_file())
        self.assertTrue((bb / "requirements/app.lock").is_file())
        for name in ("scene", "glossary", "chapters"):
            spec = load(bb / "examples/gaac/core-metrics" / (name + ".json"))
            self.assertEqual(spec["task_set"], "practice")
        parser = arguments()
        for cmd in ("doctor", "build", "config", "test"):
            args = [cmd]
            if cmd in ("config", "test"):
                args += ["--upstream", "http://localhost:18080", "--out", "unused"]
            self.assertEqual(parser.parse_args(args).bb, bb)
            self.assertEqual(parser.parse_args([*args, "--bb", "/external"]).bb, Path("/external"))

    def test_missing_environment_does_not_fall_back(self):
        with tempfile.TemporaryDirectory() as d:
            bb = Path(d).resolve()
            entry = bb / "run_task"
            entry.touch(mode=0o700)
            result = doctor(bb)
            self.assertFalse(result["bookbridge_files"])
            self.assertEqual(result["bookbridge_path"], str(bb))
            self.assertEqual(result["bookbridge_missing"], [".venv/bin/python"])
            with self.assertRaisesRegex(ValueError, "BookBridge"):
                settings(bb, "http://localhost:18080", "local")

    def test_lab_translation_uses_one_project_for_code_python_and_examples(self):
        with tempfile.TemporaryDirectory() as d:
            lab = Path(d).resolve()
            bb = lab / "custom agent"
            python = bb / ".venv/bin/python"
            python.parent.mkdir(parents=True)
            python.symlink_to(sys.executable)
            self.assertEqual(interpreter(bb, require_entry=False), python)
            (lab / "original.json").write_text(json.dumps({"command": [""] * 5}))
            for case in ("translation", "recovery", "faults"):
                cfg, _ = prepare(lab, lab, case, None, None, bb=bb)
                self.assertEqual(cfg["agent"][0], str(python))
                self.assertEqual(cfg["agent"][-1], str(bb))
                self.assertTrue(all(Path(t).is_relative_to(bb) for t in cfg["tasks"]))
            with patch("tools.lab.run.interpreter", return_value=python) as selected:
                cfg, _ = prepare(lab, lab, "translation", None, None)
                selected.assert_called_once_with(DEFAULT_BOOKBRIDGE, require_entry=False)
                self.assertEqual(cfg["agent"][-1], str(DEFAULT_BOOKBRIDGE))

    def test_practice_config(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for name in ["run_task", ".venv/bin/python", "examples/gaac/core-metrics/scene.json"]:
                f = root / name
                f.parent.mkdir(exist_ok=True, parents=True)
                f.write_text('{"track":"deep-research"}')
                f.chmod(0o700)
            for invalid in ["http://user:key@host", "http://host/v1", "host", "http://host:123456"]:
                with self.assertRaises(ValueError):
                    settings(root, invalid, "model")
            out = root / "private.json"
            args = [
                "tools.bookbridge.quickstart",
                "--bb",
                root,
                "--model",
                "local",
                "--upstream",
                "http://127.0.0.1:18080/",
                "--out",
                out,
                "--tokenizer",
                root,
            ]
            res = cli(*args)
            self.assertEqual(res.returncode, 0, res.stderr)
            cfg = load(out)
            self.assertEqual(cfg["concurrency"], [1])
            self.assertEqual(cfg["task_slots"], 1)
            self.assertEqual(len(cfg["tasks"]), 1)
            self.assertEqual(cfg["tokenizer"], str(root.resolve()))
            self.assertEqual(cfg["upstream"], "http://127.0.0.1:18080")
            self.assertTrue(cfg["streaming_copy"])
            self.assertEqual(out.stat().st_mode & 0o077, 0)
            self.assertIn("已存在", cli(*args).stderr)
            self.assertEqual(load(out), cfg)

    @unittest.skipUnless(os.getenv("AX_BOOKBRIDGE_TEST") == "1", "requires BookBridge environment")
    def test_bookbridge_with_local_model(self):
        with tempfile.TemporaryDirectory() as d, serve(Model) as url:
            cfg = Path(d) / "practice.json"
            init = cli("tools.bookbridge.quickstart", "--model", "mock", "--upstream", url, "--out", cfg)
            self.assertEqual(init.returncode, 0, init.stderr)
            for goal in ["quality", "timed-freeze-1"]:
                out = Path(d) / goal
                args = ["--goals", goal, "--config", cfg]
                plan = json.loads(cli("axplus", "plan", *args).stdout)
                self.assertTrue(all(not t["missing"] for t in plan["tools"]))
                run = cli("axplus", "run", *args, "--out", out)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertTrue((out / "report.html").is_file())
                self.assertEqual(set(load(out / "review.json")["measured"]), set(plan["metrics"]))
                trial = load(out / "quality-report.json")["trials"]["answer"][0]
                self.assertTrue(trial["accepted"], trial)
