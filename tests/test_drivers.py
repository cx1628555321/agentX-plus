"""CLI contracts use substitute executables, never the developer's model account."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from axplus.common import ROOT, load, save
from axplus.wire import serve
from taskforge.agent import EXAMPLES, verify
from taskforge.demo import handler
from taskforge.drivers import BINARIES, Driver, parse_object, search
from taskforge.pool import partition
from taskforge.report import audit
from taskforge.review import attach, packet

BANK = ROOT / "bank/bookbridge-v1"
STUB = r"""
import sys,json,os,pathlib
args=sys.argv[1:]
exe=pathlib.Path(sys.argv[0]).name
assert "GAAC_UPSTREAM_KEY" not in os.environ
assert "--model" in args and args[args.index("--model")+1]=="local-stub"
raw=sys.stdin.read()
if exe=="agy":
    assert args[:4]==["--input-format","stream-json","--output-format","stream-json"]
    obj=json.loads(raw)
    assert obj["event"]=="user"
    raw=obj["message"]["content"]
elif exe=="codex":
    assert args[0]=="exec" and "read-only" in args and args[-1]=="-"
else:
    assert exe=="claude" and "-p" in args and args[args.index("--tools")+1]==""
msg=json.loads(raw.split("\n",1)[1])
if "goal" in msg:
    assert msg["materials"][0]["source"]=="sample.md"
    if not msg["repair"]:
        response="invalid-json"
    else:
        assert "JSON" in msg["repair"]
        response=json.dumps(msg["example"],ensure_ascii=False)
else:
    result={"reviewer":"fixture","packet_hash":msg["packet_hash"],"items":[
       {"trial":it["trial"],"evidence":it["response"][:10],"verdict":"unsure","reason":"<script>attention</script>"}
       for it in msg["items"]]}
    response=json.dumps(result)
if exe=="agy":
    print(json.dumps({"event":"progress"}))
    print(json.dumps({"event":"result","result":{"status":"SUCCESS","response":response}}))
else:
    print(response)
"""


class Drivers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in BINARIES.values():
            exe = self.root / name
            exe.write_text("#!/usr/bin/env python3\n" + STUB)
            exe.chmod(0o700)
        plan = load(EXAMPLES / "bookbridge-plan.json")
        plan["goals"] = plan["goals"][:1]
        save(self.root / "plan.json", plan)
        self.material = self.root / "text"
        self.material.mkdir()
        (self.material / "sample.md").write_text("一段站台的文学描写。")
        self.env = dict(
            os.environ,
            PATH=str(self.root) + os.pathsep + os.environ["PATH"],
            GAAC_UPSTREAM_KEY="secret-sentinel",
        )

    def cli(self, *args, success=True):
        r = subprocess.run(
            [sys.executable, "-SB", "-m", "taskforge", *args],
            cwd=ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        self.assertEqual(r.returncode == 0, success, r.stderr)
        return r

    def test_all_transports_and_review(self):
        # No external model is invoked. The participant still uses a real loopback gateway.
        with serve(handler(BANK, verify(BANK))) as url:
            self.cli(
                "test",
                "--portable",
                "--count",
                "1",
                "--seed",
                "42",
                "--model",
                "recorded-demo",
                "--upstream",
                url,
                "--out",
                self.root / "trial",
            )
        run = self.root / "trial/run"
        for name in BINARIES:
            with self.subTest(name=name):
                self.cli(
                    "build",
                    "--plan",
                    self.root / "plan.json",
                    "--portable",
                    "--author",
                    name,
                    "--agent-model",
                    "local-stub",
                    "--max-calls",
                    "2",
                    "--materials",
                    self.material,
                    "--query",
                    "站台",
                    "--bank",
                    self.root / (name + "-bank"),
                )
                idx = verify(self.root / (name + "-bank"))
                self.assertEqual(idx["origin"]["calls"], 2)
                self.assertNotIn("excerpt", idx["origin"]["materials"][0])
                out = self.root / (name + ".json")
                self.cli(
                    "review", "--run", run, "--judge", name, "--agent-model", "local-stub", "--out", out
                )
                html = self.root / (name + ".html")
                self.cli("report", "--run", run, "--opinion", out, "--out", html)
                self.assertIn("&lt;script&gt;attention", html.read_text())
                self.assertIn("语义复核", html.read_text())
                bad = load(out)
                bad["items"][0]["evidence"] = "invented quote not found"
                with self.assertRaises(ValueError):
                    attach(audit(BANK, run), bad)
                bad["packet_hash"] = "wrong"
                with self.assertRaises(ValueError):
                    attach(audit(BANK, run), bad)
        self.assertEqual(len(packet(audit(BANK, run))["items"]), 1)

    def test_call_limit_and_invalid_output(self):
        result = self.cli(
            "build",
            "--portable",
            "--plan",
            self.root / "plan.json",
            "--author",
            "codex",
            "--agent-model",
            "local-stub",
            "--max-calls",
            "1",
            "--materials",
            self.material,
            "--query",
            "站台",
            "--bank",
            self.root / "bad",
            success=False,
        )
        self.assertIn("上限", result.stderr)
        self.assertFalse((self.root / "bad").exists())
        with self.assertRaises(ValueError):
            parse_object('{"test":1} {"test":2}')
        self.assertEqual(parse_object("\x60\x60\x60json\n{}\n\x60\x60\x60"), {})
        with patch.dict(os.environ, {"PATH": str(self.root / "empty")}):
            with self.assertRaisesRegex(ValueError, "找不到"):
                Driver("claude")

    def test_private_split_no_answer(self):
        dst = self.root / "sets"
        partition(BANK, dst, 2, 42)
        left = {r["id"] for r in verify(dst / "practice")["items"]}
        right = {r["id"] for r in verify(dst / "held-out")["items"]}
        self.assertEqual(len(left | right), 5)
        self.assertFalse(left & right)
        self.assertEqual({f.stem for f in (dst / "public").iterdir()}, left)
        for f in (dst / "public").iterdir():
            self.assertEqual(load(f), load(BANK / f.stem / "task.json"))
        with self.assertRaises(ValueError):
            partition(BANK, dst, 2, 42)
        with self.assertRaises(ValueError):
            partition(BANK, self.root / "all", 5, 42)

    def test_materials_and_session_workflow(self):
        secret = self.root / "outside.md"
        secret.write_text("不能泄露的站台内容")
        (self.material / "link.txt").symlink_to(secret)
        self.assertEqual(len(search(self.material, "站台")), 1)
        self.cli("prepare", "--plan", EXAMPLES / "one-plan.json", "--out", self.root / "request.json")
        self.assertEqual(load(self.root / "request.json")["goal_count"], 1)
        self.cli(
            "build",
            "--plan",
            EXAMPLES / "one-plan.json",
            "--responses",
            EXAMPLES / "one-response.json",
            "--portable",
            "--bank",
            self.root / "created",
        )
        self.assertEqual(len(verify(self.root / "created")["items"]), 1)
        self.assertIn('"offline_demo": "ready"', self.cli("doctor").stdout)

    def test_external_executable_and_incomplete_meter(self):
        import json
        from http.server import BaseHTTPRequestHandler

        class Partial(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "model": "partial",
                            "id": "test",
                            "object": "chat.completion",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {
                                        "role": "assistant",
                                        "content": "Translation provided by a test model.",
                                    },
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 14, "completion_tokens": 9, "total_tokens": 23},
                        }
                    ).encode()
                )

        exe = self.root / "custom program"
        exe.write_text(
            "#!/usr/bin/env python3\nimport runpy, os, json\n"
            "assert 'GAAC_UPSTREAM_KEY' not in os.environ\n"
            "assert 'criteria' not in json.load(open(os.environ['GAAC_TASK_PATH']))\n"
            f"runpy.run_path({str(ROOT / 'taskforge/participant.py')!r},run_name='__main__')\n"
        )
        exe.chmod(0o700)
        with serve(Partial) as url:
            output = self.root / "partial"
            r = self.cli(
                "test",
                "--executable",
                exe,
                "--count",
                "1",
                "--model",
                "partial",
                "--upstream",
                url,
                "--out",
                output,
                success=False,
            )
        self.assertIn("计量或轨迹异常", r.stderr)
        self.assertIn("cached_tokens", (output / "report.html").read_text())
        self.assertEqual(load(output / "config.json")["agent"], [str(exe.resolve())])

    def test_transport_timeout_and_exit(self):
        with patch.dict(os.environ, self.env):
            exe = self.root / "codex"
            exe.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(15)\n")
            with self.assertRaises(subprocess.TimeoutExpired):
                Driver("codex", timeout=1).run({})
            exe.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(6)\n")
            with self.assertRaisesRegex(ValueError, "退出码 6"):
                Driver("codex").run({})
