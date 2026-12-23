import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from axplus.common import append, digest
from axplus.replay import freeze, timed
from tools.bookbridge.adapter import assess, run, state


class BookBridgeIntegration(unittest.TestCase):
    def test_nonstream_requires_opt_in_and_leaves_source_untouched(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "capture").mkdir()
            original = dict(
                stream=False,
                model="test",
                messages=[{"role": "user", "content": "abc"}],
            )
            record = dict(
                session_id="s",
                request_id="r",
                id="r",
                kind="model",
                status="ok",
                started_unix=0,
                ended_unix=1,
            )
            append(p / "requests.jsonl", record)
            cap = p / "capture/s.jsonl"
            append(
                cap,
                dict(
                    **record,
                    request={
                        "method": "POST",
                        "upstream_path": "/v1/chat/completions",
                        "body": json.dumps(original),
                    },
                ),
            )
            with self.assertRaises(ValueError):
                freeze(p, "s")
            (part,) = freeze(p, "s", streaming_copy=True)
            self.assertEqual(part["source_hash"], digest(original))
            self.assertEqual(
                json.loads(json.loads(cap.read_text())["request"]["body"]), original
            )
            self.assertTrue(part["body"]["stream"])
            self.assertEqual(part["body"]["messages"], original["messages"])
            self.assertNotEqual(part["source_hash"], part["replay_hash"])
            self.assertTrue(part["body"]["stream_options"]["continuous_usage_stats"])

    def test_fast_server_preserves_only_end_to_start_delay(self):
        mock = Mock()
        mock.send.side_effect = [{"end": 100.2}, {"end": 101}, {"end": 103}]
        seq = [
            dict(id="1", start=0, end=10, body={}),
            dict(id="2", start=10.5, end=15, body={}),
            dict(id="3", start=16, end=20, body={}),
        ]
        with (
            patch("axplus.replay.time.monotonic", return_value=100),
            patch("axplus.replay.sleep_until") as wait,
        ):
            timed(mock, [seq], 1)
        self.assertEqual([x.args[0] for x in wait.call_args_list], [100, 100.7, 102])

    def test_entry_and_checks(self):
        with (
            patch.dict(
                "os.environ", {"GAAC_TASK_PATH": "task", "GAAC_OUTPUT_DIR": "out"}
            ),
            patch("os.execve") as spawn,
        ):
            run("/demo", "/bin/python")
        self.assertEqual(
            spawn.call_args.args[1],
            ["/demo/run_task", "--task", "task", "--out", "out"],
        )
        self.assertEqual(
            spawn.call_args.args[2]["BOOKBRIDGE_GAAC_QWEN_NO_THINKING"], "1"
        )
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "story.md"
            f.write_text("Hello")
            item = dict(
                out=d,
                task=dict(
                    deliverables=[dict(path=f.name)],
                    grading=dict(
                        kind="rubric",
                        checks=[
                            dict(
                                file=f.name,
                                id="a",
                                type="contains_all",
                                values=["Hello"],
                            )
                        ],
                    ),
                ),
            )
            self.assertEqual(assess(item)["quality_score"], 100)
            self.assertTrue(assess(item)["native_pass"])
            f.write_text("<think>private</think> Hello")
            self.assertFalse(assess(item)["native_pass"])
        self.assertIsNone(state({"qualified": True})["state_ok"])

    def test_interruption_is_not_a_leftover(self):
        from axplus.trial import wait_for_killed_group

        with patch(
            "axplus.trial.os.killpg", side_effect=[None, ProcessLookupError()]
        ) as probe:
            wait_for_killed_group(417)
        self.assertEqual(probe.call_count, 2)
        probe.assert_called_with(417, 0)
        with patch("axplus.trial.os.killpg", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                wait_for_killed_group(417)

    def test_committed_translation_recomputed_by_new_job(self):
        import sqlite3
        from contextlib import closing

        from tools.bookbridge.observe import atomic, key, review, snapshot

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            db = root / "task.sqlite3"
            with closing(sqlite3.connect(db)) as c:
                c.executescript("""
                    CREATE TABLE chunks(job_id,idx,source,translation,status);
                    CREATE TABLE calls(chunk_idx, stage);
                    INSERT INTO chunks VALUES ('old',0,'a','A','done'), ('old',1,'b','','pending');
                    INSERT INTO calls VALUES (0,'translate'), (1,'review');
                """)
            before = snapshot(db)
            self.assertEqual(before["committed"], [key("a")])
            self.assertEqual(before["called"], [key("a")])
            trial = dict(folder=d, checkpoint=[key("a")], resumed=True)
            for i in range(2):
                (root / f"cli-{i}").mkdir()
            atomic(root / "cli-0/observed.json", before)
            self.assertIsNone(review(trial)["state_ok"])
            atomic(
                root / "cli-1/observed.json", dict(before, job="new", called=[key("b")])
            )
            self.assertIsNone(review(trial)["state_ok"])
            atomic(root / "cli-1/observed.json", dict(before, job="new"))
            self.assertFalse(review(trial)["state_ok"])
            self.assertEqual(review(trial)["retranslated"], [key("a")])

    def test_cli_export_must_match_the_wire_ids(self):
        from axplus import metrics
        from axplus.common import save
        from tools.bookbridge.summarize import concurrency_run

        with tempfile.TemporaryDirectory() as d:
            path = Path(d)
            raw = path / "evidence"
            (raw / "aiperf").mkdir(parents=True)
            row = dict(id="a", key="b", hash="z")
            terminal = dict(
                row,
                send=1,
                end=2,
                done=True,
                status="ok",
                output_tokens=3,
                finish="stop",
                ttft_ms=5,
                e2e_ms=1000,
                chunks=1,
            )
            slo = dict(ttft_ms=500, e2e_ms=3000)
            append(raw / "sent.jsonl", row)
            append(raw / "terminal.jsonl", terminal)
            exported = raw / "aiperf/profile_export.jsonl"
            append(exported, dict(metadata=dict(x_request_id="b")))
            save(
                path / "result.json",
                dict(metrics=metrics.inference(["a"], [terminal], slo)),
            )
            self.assertEqual(concurrency_run(path, {"z": 1}, slo)[1]["peak"], 1)
            append(exported, dict(metadata=dict(x_request_id="b")))
            with self.assertRaises(ValueError):
                concurrency_run(path, {"z": 1}, slo)
