"""The shipped sample must work with no adjacent checkout, pip packages or network service."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from axplus.agent import Harness
from axplus.common import ROOT, load, save
from axplus.wire import serve
from taskforge.agent import EXAMPLES, build, bundled, configure, evaluate, verify
from taskforge.demo import handler
from taskforge.grade import score
from taskforge.report import audit, render


class Standalone(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.bank = self.tmp / "bank"
        self.plan, self.session = bundled(True)
        self.items = {it["id"]: it for it in self.session.pop("items")}
        self.index = build(
            self.plan, lambda req: self.items[req["goal"]["id"]], self.session, self.bank, None
        )

    def test_no_site_packages(self):
        out = self.tmp / "fresh copy"
        cmd = [sys.executable, "-SB", "-m", "taskforge", "demo", "--out", str(out)]
        r = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True, timeout=60, check=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(load(out / "summary.json")["scores"], [70, 75, 85, 75, 100])
        self.assertIn("离线模拟", (out / "report.html").read_text())
        self.assertEqual(verify(out / "bank"), self.index)
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, check=False)
        self.assertNotEqual(r.returncode, 0)

    def test_recipient_and_terms(self):
        entry = self.items["bb-05"]
        task, rules, _ = evaluate(self.plan["goals"][-1], entry, self.plan["version"])
        source = json.loads(task["prompt"])

        def passed(text):
            return score(source, rules, text)["quality_pass"]

        actual = load(EXAMPLES / "recorded-translations.json")["bb-05"]
        self.assertTrue(passed(actual))
        self.assertFalse(passed(actual.replace("lighthouse administrator", "postman")))
        new = entry["translation"].replace(
            "returned it to the lighthouse keeper herself",
            "gave it back to the keeper of the lighthouse",
        )
        self.assertTrue(passed(new))
        self.assertFalse(passed(new.replace("keeper of the lighthouse", "postman")))
        self.assertFalse(
            passed(entry["translation"].replace("to the lighthouse keeper herself", "to the postman"))
        )

    def test_manifest_removal_and_source_edit(self):
        for key in ("focus", "files"):
            idx = load(self.bank / "index.json")
            idx["items"][0][key] = "x" if key == "focus" else {}
            save(self.bank / "index.json", idx)
            with self.assertRaises(ValueError):
                verify(self.bank)
            save(self.bank / "index.json", self.index)

    def test_multiple_rounds_and_missing_file(self):
        run = self.tmp / "run"
        with serve(handler(self.bank, self.index)) as url:
            cfg = configure(self.bank, None, url, "recorded-demo", 1, 0)
            worker = self.tmp / "worker.py"
            worker.write_text(
                "import sys,os,pathlib,runpy\n"
                "mark=pathlib.Path(__file__).with_suffix('.flag')\n"
                "if mark.exists(): sys.exit(3)\n"
                "mark.touch()\nrunpy.run_path(sys.argv[1],run_name='__main__')\n"
            )
            cfg["agent"].insert(-1, str(worker))
            cfg.update(mode="synthetic", rounds=2)
            Harness(cfg, ["quality"], run).run()
        records = audit(self.bank, run)
        attempts = [row for row in records["records"] if "trial" in row]
        self.assertEqual([r["round"] for r in attempts], [1, 2])
        self.assertIn("actual", attempts[0])
        self.assertIn("failure", attempts[1])
        render(records, self.tmp / "report.html")
        self.assertIn("退出码 3", (self.tmp / "report.html").read_text())
        with self.assertRaisesRegex(ValueError, "版本"):
            audit(ROOT / "bank/bookbridge-v1", run)
        (run / "answer/evidence/trial-0000-0/out/translation.md").unlink()
        with self.assertRaisesRegex(ValueError, "交付物"):
            audit(self.bank, run)
