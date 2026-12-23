import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from axplus.common import load, save
from axplus.metrics import length_groups, tasks
from axplus.resources import account_files, allocate, settlement
from axplus.telemetry import calibrate, competition, payload, verify_windows
from axplus.trial import delivery_hashes
from tools.lab.judge import finance, translation
from tools.lab.run import LAB, office_tasks


class Billing(unittest.TestCase):
    def setUp(self):
        self.trials = [
            dict(
                track="ppt" if i < 2 else "finance",
                trial=f"t{i}",
                task="orders",
                round=i,
                issued_unix=0,
                available_unix=10,
                qualified=i != 1,
                accepted=i != 1,
                elapsed_s=10,
                budget_s=60,
            )
            for i in range(3)
        ]
        self.receipt = dict(
            verified=True,
            source="test",
            currency="CNY",
            kind="paid",
            lines=[
                dict(id=str(i), trial=f"t{i}", category="gpu", amount=n)
                for i, n in enumerate([4.3, 1.7, 3])
            ],
        )
        self.lease = dict(
            source="test",
            verified=True,
            trials=["t0", "t1", "t2"],
            window=[0, 3600],
            leases=[dict(gpu="g", lease_id="x", start=0, end=3600, share=0.5)],
        )

    def test_independent_charges_and_allocation(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            save(p / "a", self.receipt)
            save(p / "b", self.lease)
            cfg = dict(bills=p / "a", leases=p / "b", scenario_cny_per_gpu_hour=2)
            metrics = tasks(self.trials, account_files(cfg, self.trials, p))
            self.assertEqual(metrics["ppt/orders"]["A03"]["value"], 6)
            self.assertEqual(metrics["mixed"]["AG-3"]["value"], 4)
            self.assertEqual(load(p / "estimate.json")["total_cny"], 1)
            save(p / "a", dict(self.receipt, kind="estimate"))
            metrics = tasks(self.trials, account_files(cfg, self.trials, p))
            self.assertIsNone(metrics["ppt/orders"]["A03"]["value"])
            self.assertEqual(metrics["mixed"]["AG-3"]["value"], 4)

    def test_incomplete_duplicate_or_unknown_transactions(self):
        lines = self.receipt["lines"]
        for invalid in [
            lines[:-1],
            lines + [lines[0]],
            lines + [dict(lines[0], trial="unbound", id="extra")],
        ]:
            with self.assertRaises(ValueError):
                settlement(self.trials, dict(self.receipt, lines=invalid))

    def test_lease_checks(self):
        a = self.lease["leases"][0]
        for invalid in [
            dict(self.lease, verified=False),
            dict(self.lease, leases=[dict(a, start=5)]),
            dict(self.lease, leases=[a, dict(a, lease_id="b", share=0.6)]),
            dict(self.lease, trials=["t0"]),
        ]:
            with self.assertRaises(ValueError):
                allocate(self.trials, invalid)


class Pressure(unittest.TestCase):
    def test_only_count_overlap(self):
        data = [
            dict(
                at=t,
                kv_cache_usage_perc=0.96,
                num_requests_waiting=0,
                num_preemptions_total=0,
            )
            for t in [0, 2, 2.1, 4]
        ]
        plans = [dict(first=dict(send=1, end=3))]
        bg = dict(
            role="bg",
            send=1,
            end=3,
            status="ok",
            done=True,
            output_tokens=3,
            finish="stop",
            ttft_ms=2,
        )
        self.assertTrue(competition(data, plans, [bg], 0.9)["memory_competition"])
        self.assertFalse(
            competition(data, plans, [dict(bg, end=1.1)], 0.9)["memory_competition"]
        )
        self.assertFalse(
            competition(data, plans + [dict(first=None)], [bg], 0.9)[
                "memory_competition"
            ]
        )

    def test_light_load_is_not_overload(self):
        with tempfile.TemporaryDirectory() as d:
            for queued, meet, expected in [
                (1, True, None),
                (0, False, None),
                (1, False, 0),
            ]:
                result = {
                    "RES-1": dict(value=75, windows=[{}, dict(meet=meet)]),
                    "RES-2": dict(value=0),
                }
                samples = [
                    dict(
                        at=t,
                        kv_cache_usage_perc=0.65,
                        num_requests_waiting=queued,
                        num_preemptions_total=0,
                    )
                    for t in [1.1, 1.2]
                ]
                self.assertEqual(
                    verify_windows(Path(d), result, samples, 0, dict(window_s=1))[
                        "RES-2"
                    ]["value"],
                    expected,
                )

    def test_early_stop_and_limits(self):
        cfg = dict(model="m", adaptive=load(LAB / "adaptive.json"))
        with tempfile.TemporaryDirectory() as d:
            with (
                patch("axplus.telemetry.watch") as watch,
                patch("axplus.telemetry.protect"),
                patch("axplus.telemetry.Meter.send") as call,
            ):
                watch.return_value.__enter__.return_value = [
                    dict(
                        kv_cache_usage_perc=0.95,
                        num_requests_waiting=0,
                        num_preemptions_total=0,
                    )
                ]
                call.return_value = dict(
                    status="ok", done=True, output_tokens=5, finish="stop", ttft_ms=1
                )
                self.assertEqual(calibrate(Path(d), cfg, "kv"), 1)
                self.assertEqual(call.call_count, 1)
        cfg["adaptive"]["kv_tokens"] = 900
        with self.assertRaises(ValueError):
            payload(cfg, 1, 1, "kv")

    def test_token_groups_preserve_failures(self):
        r = length_groups(
            [dict(input_tokens=200), dict(input_tokens=201), dict(status="error")],
            [200, 512],
        )["groups"]
        self.assertEqual(
            [r[k]["sent"] for k in ("to_200", "to_512", "unknown")], [1, 1, 1]
        )
        self.assertIsNone(r["unknown"]["ttft_p95"])
        with self.assertRaises(ValueError):
            length_groups([], [512, 512])


class Judges(unittest.TestCase):
    def test_translation_detail_gate(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "text.md"
            item = dict(
                out=d,
                task=dict(
                    task_id="b-chapters",
                    deliverables=[dict(path=p.name)],
                    grading=dict(
                        kind="rubric", checks=[dict(file=p.name, id="x", type="exists")]
                    ),
                ),
            )
            p.write_text("nine apples in a pocket, umbrella")
            self.assertFalse(translation(item)["quality_pass"])
            p.write_text("nine pears, umbrella")
            self.assertFalse(translation(item)["quality_pass"])
            p.write_text(
                "nine pears. She took a letter out of her pocket and opened her umbrella"
            )
            self.assertTrue(translation(item)["quality_pass"])
            self.assertEqual(list(delivery_hashes(Path(d), item["task"])), [p.name])

    def test_static_cache_is_not_a_formula(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.xlsx"
            for f in ["SUM(B2:B3)", "5"]:
                with ZipFile(p, "w") as z:
                    z.writestr(
                        "xl/worksheets/sheet1.xml",
                        f'<sheet><c r="B2"><v>2</v></c><c r="B3"><v>3</v></c><c r="B4"><f>{f}</f><v>5</v></c></sheet>',
                    )
                self.assertEqual(finance(p, [2, 3])["modified_input"], f != "5")
            self.assertEqual(len(office_tasks(Path(d))), 3)


class SafetyAndRecovery(unittest.TestCase):
    def test_thermal_stop_prevents_sends(self):
        from axplus.telemetry import thermal_guard
        from axplus.wire import Meter

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            cfg = {"adaptive": {"max_temp_c": 80}}
            with patch("axplus.telemetry.gpu", return_value={"temp_c": 80}):
                with self.assertRaisesRegex(RuntimeError, "温度"):
                    with thermal_guard(path, cfg):
                        self.fail("work should not be admitted")
            save(path / "THERMAL_STOP", {"at": 1})
            meter = Meter(path / "evidence" / "calibration", cfg)
            with self.assertRaisesRegex(RuntimeError, "温度"):
                meter.send(dict(stream=True), "cal")
            self.assertFalse((meter.folder / "sent.jsonl").exists())

    def test_preserved_checkpoint_needs_no_redo_and_matching_output(self):
        from axplus.common import append
        from tools.bookbridge.verify import key, review

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "gateway").mkdir()
            (root / "out").mkdir()
            (root / "out/t.md").write_text("A\n\nB\n")
            save(
                root / "task.json",
                dict(prompt='{"text":"ab"}', deliverables=[{"path": "t.md"}]),
            )
            for kind in ("model", "tool"):
                append(root / "gateway/requests.jsonl", dict(kind=kind, status="ok"))
            before = dict(job="a", calls=["0"], confirmed={"0": "hash"})
            after = dict(
                job="a",
                calls=["0", "1"],
                confirmed={"0": "hash", "1": "another"},
                chunks_match=True,
                ledger_match=True,
                total=2,
                writes=["0", "1"],
                source=key("ab"),
                output=key("A\n\nB\n"),
                status="completed",
            )
            item = dict(
                folder=temp,
                fault="interrupt",
                checkpoint=["0"],
                resumed=True,
                before=before,
            )
            with patch("tools.bookbridge.verify.snapshot", return_value=after):
                self.assertTrue(review(item)["state_ok"])
                self.assertIsNone(review(dict(item, before=None))["state_ok"])
            for change in [
                dict(job="b"),
                dict(calls=["0", "0", "1"]),
                dict(writes=["0", "0", "1"]),
                dict(output="other"),
                dict(confirmed={"0": "other", "1": "another"}),
            ]:
                with patch(
                    "tools.bookbridge.verify.snapshot",
                    return_value=dict(after, **change),
                ):
                    self.assertFalse(review(item)["state_ok"])


class Report(unittest.TestCase):
    def test_only_measured_metrics_count(self):
        from tools.lab.audit import coverage

        report = coverage(
            {
                "mixed": {
                    "card_time_scenario": {"value": 10},
                    "answer_metrics": {
                        "x": {"AG-1": {"value": 0}, "A03": {"value": None}}
                    },
                    "cost_metrics": {"mixed": {"AG-3": {"value": None}}},
                }
            }
        )
        self.assertEqual(report["measured"], ["AG-1"])
        self.assertIn("AG-3", report["unavailable"])
        self.assertEqual(report["scenarios"]["AG-3"]["missing"], ["mixed/cost"])

    def test_missing_receipt_does_not_remove_billing(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)
            save(
                path / "bill.json",
                dict(
                    source="test",
                    verified=True,
                    kind="paid",
                    currency="CNY",
                    lines=[dict(trial="A", id="1", amount=0, category="free")],
                ),
            )
            evidence = account_files(
                {"bills": path / "bill.json", "leases": path / "missing.json"},
                [dict(trial="A")],
                path,
            )
            self.assertEqual(evidence["bills"], {"A": 0})
            self.assertFalse(evidence["leases"])
            self.assertIn("leases", evidence["issues"])
