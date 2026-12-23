import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from axplus.agent import plan
from axplus.common import ROOT, digest, load, save
from taskforge.agent import EXAMPLES, build, configure, evaluate, mutation, verify
from taskforge.grade import grade, score
from taskforge.report import audit, render
from tools.bookbridge.target import DEFAULT_BOOKBRIDGE as BB

BANK = ROOT / "bank/bookbridge-v1"


class BankChecks(unittest.TestCase):
    def setUp(self):
        self.items = load(EXAMPLES / "bookbridge-codex.json")["items"]
        self.plan = load(EXAMPLES / "bookbridge-plan.json")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)

    def test_five_authored_tasks(self):
        idx = verify(BANK)
        self.assertEqual(len(idx["items"]), 5)
        self.assertEqual(idx["plan_hash"], digest(self.plan))
        for row, item in zip(idx["items"], self.items, strict=True):
            self.assertEqual(digest(item), row["author_hash"])
            folder = BANK / row["id"]
            task = load(folder / "task.json")
            self.assertFalse({"grading", "reference", "checks", "criteria"} & set(task))
            self.assertNotIn(item["translation"], json.dumps(task, ensure_ascii=False))
            self.assertEqual(task["task_set"], "practice")
            checks = load(folder / "validation.json")
            self.assertTrue(checks["reference"]["quality_pass"])
            self.assertTrue(checks["alternative"]["quality_pass"])
            self.assertFalse(checks["negative"]["quality_pass"])
            self.assertEqual(len(checks["reference"]["criteria"]), 5)
            (self.tmp / "translation.md").write_text(item["translation"])
            self.assertEqual(
                grade(BANK, {"task": task, "out": str(self.tmp)}, digest(idx)), checks["reference"]
            )

    def test_tampering_rejected(self):
        root = self.tmp / "bank"
        shutil.copytree(BANK, root)
        public = load(root / "bb-03/task.json")
        public["prompt"] = "changed"
        with self.assertRaises(ValueError):
            grade(root, {"task": public}, digest(load(root / "index.json")))
        save(root / "bb-03/rubric.json", {})
        with self.assertRaises(ValueError):
            verify(root)

    def test_wrong_direction_time_and_chapter_order(self):
        for i, swap in [
            (0, ["07:40", "17:40"]),
            (1, ["28", "128"]),
            (2, ["西口から東口", "東口から西口"]),
            (4, ["Chapter 3", "Chapter 2"]),
            (4, ["27", "127"]),
        ]:
            folder = BANK / self.items[i]["id"]
            result = score(
                json.loads(load(folder / "task.json")["prompt"]),
                load(folder / "rubric.json"),
                mutation(self.items[i]["translation"], swap),
            )
            self.assertFalse(result["quality_pass"], swap)

    def test_invalid_rubric_is_repaired_or_quarantined(self):
        spec = deepcopy(self.plan)
        spec["goals"] = spec["goals"][:1]
        spec["goals"][0]["id"] = "new-01"
        answer = deepcopy(self.items[0])
        answer["id"] = "new-01"
        broken = deepcopy(answer)
        broken["criteria"][0]["weight"] = 2
        book = self.tmp / "out"
        seen = []

        def author(message):
            seen.append(message)
            return answer if message["repair"] else broken

        with patch("taskforge.agent.check_bookbridge"):
            build(spec, author, {}, book, BB)
            self.assertEqual(len(seen), 2)
            self.assertIn("100", seen[1]["repair"])
            self.assertEqual(
                [e["action"] for e in load(book / "events.json")],
                ["author", "reject", "repair", "verified"],
            )
            with self.assertRaises(ValueError):
                build(spec, author, {}, book, BB)
            with self.assertRaises(ValueError):
                build(spec, lambda _: broken, {}, self.tmp / "bad", BB)
            self.assertFalse((self.tmp / "bad").exists())

    def test_config_sample_and_plan(self):
        with patch(
            "tools.bookbridge.quickstart.settings", return_value=load(ROOT / "config/development.json")
        ):

            def draw(n):
                return configure(BANK, BB, "http://127.0.0.1:18080", "mock", n, 17)

            cfg = draw(3)
            self.assertEqual(cfg["tasks"], draw(3)["tasks"])
            self.assertEqual(len(set(cfg["tasks"])), 3)
            self.assertEqual(list(plan(cfg, ["quality"])), ["answer"])
            self.assertIn("taskforge.grade", cfg["graders"]["deep-research"])
            with self.assertRaises(ValueError):
                draw(6)

    def test_unmeasured_catalog_and_html_escaping(self):
        data = audit(BANK)
        data["records"][0]["reference"] = "<script>bad()</script>"
        dst = self.tmp / "book.html"
        render(data, dst)
        html = dst.read_text()
        self.assertEqual(html.count("<article "), 5)
        self.assertIn("未试测", html)
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_rule_set_and_recheck(self):
        proposal = load(EXAMPLES / "pilot-review.json")["proposal"]
        source, rules, _ = evaluate(self.plan["goals"][-1], self.items[-1], "check")
        response = mutation(
            self.items[-1]["translation"],
            [
                "returned it to the lighthouse keeper herself",
                "handed it over to the lighthouse administrator",
            ],
        )
        payload = json.loads(source["prompt"])
        self.assertFalse(score(payload, rules, response)["quality_pass"])
        rules["criteria"][-1]["all"][0].extend(proposal["allow"])
        self.assertTrue(score(payload, rules, response)["quality_pass"])
        self.assertFalse(
            score(payload, rules, mutation(response, proposal["counterexample"]))["quality_pass"]
        )

    @unittest.skipUnless(os.environ.get("AX_BOOKBRIDGE_TEST") == "1", "requires BookBridge environment")
    def test_provider_cli_retries_with_feedback(self):
        plan_path = self.tmp / "plan.json"
        config = self.tmp / "mock.json"
        dest = self.tmp / "output"
        save(plan_path, {**self.plan, "goals": self.plan["goals"][:1]})
        program = """import json,sys
question=json.load(sys.stdin)
draft=question["example"]
assert draft["id"]==question["goal"]["id"]
if question["repair"] is None:
    draft["criteria"][0]["weight"]=1
else:
    assert "100" in question["repair"]
print(json.dumps(draft))
"""
        save(
            config,
            {"author": "fixture", "model": "test", "generate": [sys.executable, "-B", "-c", program]},
        )
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "taskforge",
                "build",
                "--plan",
                plan_path,
                "--provider",
                config,
                "--bank",
                dest,
                "--bb",
                BB,
            ],
            cwd=ROOT,
            check=True,
            capture_output=True,
            timeout=45,
        )
        self.assertEqual(verify(dest)["items"][0]["author_hash"], digest(self.items[0]))
        self.assertEqual(
            [e["action"] for e in load(dest / "events.json")], ["author", "reject", "repair", "verified"]
        )

    @unittest.skipUnless(os.environ.get("AX_BOOKBRIDGE_TEST") == "1", "requires BookBridge environment")
    def test_parser_and_reproduction(self):
        origin = load(EXAMPLES / "bookbridge-codex.json")
        lookup = {r["id"]: r for r in origin.pop("items")}
        result = build(
            self.plan, lambda request: lookup[request["goal"]["id"]], origin, self.tmp / "bank", BB
        )
        self.assertEqual(result, load(BANK / "index.json"))
