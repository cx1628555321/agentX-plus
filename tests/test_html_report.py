"""Verify single-file exports independently of the runner and its raw trial directories."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from axplus.html_report import run_report


class ReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.write(
            "performance-report",
            dict(
                mode="practice",
                results={
                    "answer": {"AG-1": {"value": 0, "unit": "%", "n": 1}},
                    "cost": {"A03": {"value": None, "unit": "元", "n": 0}},
                },
                gaps={"cost": {"state": "partial", "missing": ["A03"], "reason": "private-log"}},
            ),
        )
        self.write(
            "quality-report",
            dict(
                trials={
                    "fault-interrupt": [
                        dict(
                            task="<script>bad()</script>",
                            qualified=False,
                            accepted=False,
                            raw="private-dir",
                        )
                    ]
                }
            ),
        )

    def write(self, name, obj):
        (self.root / f"{name}.json").write_text(json.dumps(obj))

    def test_counts_and_allowlist(self):
        self.write("report-context", dict(model="/private-models/qwen3"))
        run_report(self.root)
        page = (self.root / "report.html").read_text()
        self.assertEqual(page.count('<details id="m-'), 15)
        self.assertEqual(page.count('data-covered="1"'), 1)
        self.assertIn("1 项待核 · 13 项未测", page)
        self.assertIn("<strong>0%</strong>", page)
        self.assertIn("缺少可核对的记录", page)
        self.assertIn("qwen3", page)
        self.assertIn("fault-interrupt", page)
        self.assertIn("&lt;script&gt;bad()&lt;/script&gt;", page)
        for field in ["private-", "<script>bad()", 'src="http', 'href="http']:
            self.assertNotIn(field, page)

    def test_cli_on_older_run_without_context(self):
        before = {p: p.read_bytes() for p in self.root.iterdir()}
        subprocess.run(
            [sys.executable, "-B", "-m", "axplus", "report", "--out", str(self.root)],
            check=True,
            capture_output=True,
        )
        for p, content in before.items():
            self.assertEqual(p.read_bytes(), content)
        page = (self.root / "report.html").read_text()
        self.assertIn("未记录模型", page)
        self.assertIn("练习运行", page)
        self.assertNotIn("RTX 3090", page)
