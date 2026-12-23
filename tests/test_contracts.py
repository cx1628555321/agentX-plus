import hashlib
import io
import runpy
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from axplus.agent import Harness, choose, plan
from axplus.common import ROOT, load
from axplus.quality import inspect_file
from axplus.rubric import assess
from axplus.scenarios import cache_pair


class Contracts(unittest.TestCase):
    def test_grading_three_tracks(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for name, main, part, content in [
                (
                    "a.xlsx",
                    "xl/workbook.xml",
                    "xl/worksheets/sheet1.xml",
                    '<sheet><c r="B2"><f>A1+1</f><v>42</v></c></sheet>',
                ),
                (
                    "b.pptx",
                    "ppt/presentation.xml",
                    "ppt/slides/slide1.xml",
                    "<sld><sp><t>GAAC</t></sp></sld>",
                ),
            ]:
                with zipfile.ZipFile(d / name, "w") as f:
                    f.writestr("[Content_Types].xml", "<Types/>")
                    f.writestr(main, "<main/>")
                    f.writestr(part, content)
            (d / "study.md").write_text("GAAC [1](https://example.org/evidence)")
            files = {f.name: inspect_file(f) for f in d.iterdir()}
            checks = [
                dict(file="a.xlsx", type="formula", sheet=1, cell="B2", pattern=r"A1\+1", id="f"),
                dict(file="a.xlsx", type="numeric_cell", sheet=1, cell="B2", value=42, id="v"),
                dict(file="b.pptx", type="slide_text", slide=1, value="GAAC", id="s"),
                dict(
                    file="study.md",
                    type="citation",
                    url="https://example.org/evidence",
                    fact="GAAC",
                    id="r",
                ),
            ]
            self.assertEqual(assess(dict(checks=checks), d, files)["quality_score"], 100)
            checks[1].update(value=41, required=True)
            grade = assess(dict(checks=checks), d, files)
            self.assertFalse(grade["quality_pass"])
            self.assertEqual(grade["quality_score"], 75)
            (d / "broken.xlsx").write_text("invalid")
            self.assertFalse(inspect_file(d / "broken.xlsx")["valid"])

    def test_fetch_is_opt_in(self):
        skill = ROOT / ".agents/skills/gaac-download/scripts/datasets.py"
        module = runpy.run_path(str(skill))
        manifest = load(module["SOURCE"])
        self.assertEqual(len(manifest), 12)
        with tempfile.TemporaryDirectory() as tmp, patch("urllib.request.urlopen") as network:
            path = Path(tmp) / "new"
            with (
                patch("sys.argv", ["datasets.py", "own256k", "--dest", str(path)]),
                patch("sys.stdout", io.StringIO()),
            ):
                module["main"]()
            network.assert_not_called()
            self.assertFalse(path.exists())
            item = dict(
                size=2, sha256=hashlib.sha256(b"ok").hexdigest(), url="https://example.org/test"
            )
            fake = io.BytesIO(b"ok")
            fake.geturl = lambda: item["url"]
            network.return_value = fake
            module["fetch"](path, item)
            self.assertEqual(path.read_bytes(), b"ok")
            path.write_bytes(b"no")
            with self.assertRaises(ValueError):
                module["fetch"](path, item)
            self.assertEqual(path.read_bytes(), b"no")
            self.assertEqual(network.call_count, 1)

    def test_stop_and_diagnose(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "STOP").touch()
            h = Harness(load(ROOT / "config/development.json"), ["quality"], d)
            self.assertEqual(h.run()["gaps"]["answer"]["state"], "pending")
            (d / "STOP").unlink()
            self.assertIn("answer", h.run()["diagnostics"])
            self.assertTrue((d / "answer/diagnosis.json").is_file())

    def test_adaptive_selection(self):
        cfg = load(ROOT / "config/development.json")
        tools = plan(cfg, ["all"])
        ready = [tools["probe-plain"], tools["pressure"]]
        first, _ = choose(cfg, ["all"], ready, {})
        second, _ = choose(cfg, ["all"], ready, {"a": {"measured": first.metrics}})
        self.assertNotEqual(first, second)

    def test_cache_restore_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp, patch("axplus.scenarios.hook") as call:
            call.side_effect = [ValueError("broken"), {"restored": True}]
            with self.assertRaisesRegex(ValueError, "broken"):
                cache_pair(Path(tmp) / "test", load(ROOT / "config/development.json"), [])
            self.assertEqual(call.call_args.args[2]["mode"], "restore")
