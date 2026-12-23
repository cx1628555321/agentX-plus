"""Offline contracts for local session handoff. No external accounts required."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from axplus.common import ROOT, load, save
from taskforge.__main__ import arguments
from taskforge.agent import EXAMPLES
from taskforge.session import open_session


class SessionEntry(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cwd = Path(temp.name)
        self.folder = self.cwd / "local 会话"
        self.plan = EXAMPLES / "one-plan.json"

    def invoke(self, *args, success=True):
        result = subprocess.run(
            [sys.executable, "-BS", ROOT, *args], cwd=self.cwd,
            capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return json.loads(result.stdout) if success else result.stderr

    def test_directory_from_elsewhere_repair_and_resume(self):
        info = self.invoke("start", "--out", self.folder, "--plan", self.plan)
        self.assertEqual(info["state"], "awaiting_response")
        self.assertEqual(Path(info["session"]), self.folder.resolve())
        self.assertFalse(Path(info["responses"]).exists())
        self.invoke("finish", self.folder, success=False)
        self.invoke("start", "--out", self.folder, success=False)
        answer = load(EXAMPLES / "one-response.json")
        save(info["responses"], {**answer, "items": []})
        self.assertEqual(self.invoke("status", self.folder)["state"], "response_present")
        self.invoke("finish", self.folder, success=False)
        self.assertFalse((self.folder / "result").exists())
        save(info["responses"], answer)
        done = self.invoke("finish", self.folder)
        self.assertEqual(done["state"], "finished")
        self.assertTrue(Path(done["report"]).is_file())
        index = load(Path(done["bank"]) / "index.json")
        self.assertEqual(index["origin"]["origin"], "current session")
        self.assertEqual(len(index["items"]), 1)
        self.assertEqual(self.invoke("finish", self.folder), done)
        self.assertEqual(self.invoke("status", self.folder), done)
        save(info["responses"], {**answer, "model": "different"})
        self.invoke("finish", self.folder, success=False)
        self.assertEqual(load(Path(done["bank"]) / "index.json"), index)

    def test_plan_integrity_and_exclusive_options(self):
        self.invoke("start", "--plan", self.plan, "--count", "1", "--out", self.folder, success=False)
        self.invoke("start", "--count", "0", "--out", self.folder, success=False)
        info = self.invoke("start", "--target", "ja", "--count", "6", "--out", self.folder)
        request = load(info["request"])
        goals = request["plan"]["goals"]
        self.assertEqual(len({g["id"] for g in goals}), 6)
        self.assertTrue(all(g["target"] == "ja" for g in goals))
        request["plan"]["goals"][0]["focus"] = "changed"
        save(info["request"], request)
        self.invoke("status", self.folder, success=False)

    def test_default_session_is_local_even_when_api_key_exists(self):
        with (
            patch("taskforge.session.ROOT", self.cwd),
            patch.dict("os.environ", {"GAAC_AUTHOR_OPENAI_KEY": "unused-sentinel"}),
            patch("taskforge.api.DirectAPI.run", side_effect=AssertionError("unexpected API")),
            patch("taskforge.drivers.Driver.run", side_effect=AssertionError("unexpected CLI")),
        ):
            result = open_session(arguments().parse_args(["start"]))
        self.assertEqual(result["count"], 5)
        self.assertNotIn("unused-sentinel", Path(result["request"]).read_text())
        self.assertIn(".runs", Path(result["session"]).parts)
