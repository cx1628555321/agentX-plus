import json
import tempfile
import unittest
from pathlib import Path

from axplus import metrics as m
from axplus.common import append
from axplus.replay import freeze
from axplus.wire import Stream


def event(d, usage=None, finish=None):
    return (
        b"data: "
        + json.dumps(dict(choices=[dict(delta=d, finish_reason=finish)], usage=usage)).encode()
    )


def wire(i=0, tt=120, end=300):
    return dict(
        id=str(i),
        key=str(i),
        send=i,
        end=i + end / 1000,
        status="ok",
        done=True,
        finish="stop",
        ttft_ms=tt,
        last_ms=300,
        output_tokens=12,
        first_tokens=3,
        last_tokens=12,
        chunks=2,
        e2e_ms=end,
        hash="a",
        cached=0,
        role="fg",
    )


class Metrics(unittest.TestCase):
    def test_stream_exact(self):
        s = Stream()
        s.feed(event(dict(role="assistant")), 10)
        s.feed(event(dict(tool_calls=[dict(function=dict(arguments=""))])), 20)
        s.feed(event(dict(reasoning_content="thinking"), {"completion_tokens": 3}), 120)
        s.feed(
            event(
                dict(tool_calls=[dict(function=dict(arguments="{}"))]),
                {"completion_tokens": 12},
                "tool_calls",
            ),
            300,
        )
        s.feed(b'data: {"choices":[],"usage":{"completion_tokens":12}}', 320)
        self.assertFalse(m.ok(s.summary()))
        s.feed(b"data: [DONE]", 350)
        self.assertTrue(m.ok(s.summary()))
        self.assertEqual(m.tpot(s.summary()), 20)

    def test_usage_only_is_not_exact(self):
        s = Stream()
        s.feed(event(dict(content="hi")), 120)
        s.feed(event(dict(content="!"), finish="stop"), 300)
        s.feed(b'data: {"choices":[],"usage":{"completion_tokens":12}}', 350)
        s.feed(b"data: [DONE]", 355)
        self.assertTrue(m.ok(s.summary()))
        self.assertIsNone(m.tpot(s.summary()))
        self.assertFalse(m.ok(dict(wire(), fixed_output=13)))
        self.assertFalse(m.ok(dict(wire(), output_tokens=None)))

    def test_joint_limits_and_denominator(self):
        data = [wire(), wire(1, tt=600), wire(2, end=3400), dict(wire(3), done=False)]
        keys = [r["id"] for r in data]
        slo = dict(ttft_ms=500, e2e_ms=3000)
        result = m.inference(keys, data, slo)
        self.assertEqual(result["INF-1"]["value"], 75)
        self.assertAlmostEqual(result["INF-6"]["value"], 1 / 5.4)
        self.assertEqual(result["INF-2"]["p50"], 120)
        data[0]["e2e_ms"] = None
        self.assertIsNone(m.inference(keys, data, slo)["INF-6"]["value"])
        with self.assertRaises(ValueError):
            m.inference(keys, data[:3] + [wire()], slo)

    def test_latency_percentile_and_single(self):
        self.assertEqual(m.pct([100, 200, 400], 90), 360)
        self.assertEqual(m.tpot(wire()), 20)
        self.assertIsNone(m.tpot(dict(wire(), chunks=1)))
        self.assertIsNone(m.tpot(dict(wire(), first_tokens=None)))

    def test_cache_pair(self):
        off = [wire(tt=1000)]
        on = [wire(tt=600)]
        self.assertEqual(m.cache(off, on, True)["KV-2"]["value"], 40)
        self.assertLess(m.cache(on, off, True)["KV-2"]["value"], 0)
        for bad in [dict(off[0], cached=100), dict(off[0], hash="b")]:
            self.assertIsNone(m.cache([bad], on, True)["KV-2"]["value"])

    def test_first_not_retry(self):
        record = dict(first=wire(), assertions=True, limit_ms=500)
        result = m.restoration(
            [record, dict(record, assertions=False, retry=wire()), dict(record, first=None)]
        )
        self.assertEqual(result["KV-4"]["n"], 2)
        self.assertAlmostEqual(result["E3.4"]["value"], 100 / 3)

    def test_resilience(self):
        policy = dict(k=3, window_s=10, observe=5, min_rps=0.1, success_pct=99, p95_ms=500, min_bg=1)
        data = [wire(i) for i in (0, 1, 10, 20, 30, 40, 50, 60)]
        data.extend([dict(wire(15), role="bg")])
        for i in [3, 4]:
            data[i]["done"] = False
        result = m.resilience(data, 0, policy, dict(ttft_ms=500, e2e_ms=500))
        self.assertEqual(result["RES-1"]["value"], 50)
        self.assertEqual(result["RES-2"]["value"], 20)

    def test_contract_cost_and_gpu(self):
        attempts = [
            dict(
                round=i,
                track="ppt",
                task="t",
                trial=str(i),
                elapsed_s=t,
                accepted=i < 2,
                budget_s=300,
                qualified=True,
            )
            for i, t in enumerate([80, 100, 1])
        ]
        results = m.tasks(attempts, dict(bills={"0": 8, "1": 9, "2": 3}))["ppt/t"]
        self.assertEqual(results["AG-1"]["value"], 100)
        self.assertEqual(results["A02"]["value"], 160)
        self.assertEqual(results["A03"]["value"], 10)
        self.assertIsNone(m.tasks(attempts, {})["ppt/t"]["A03"]["value"])
        lease = dict(gpu=0, lease_id="a", start=0, end=3600, share=0.75)
        self.assertEqual(m.gpu_hours([lease, lease]), 0.75)
        self.assertIsNone(m.gpu_hours([lease, dict(lease, lease_id="b")]))

    def test_faults(self):
        x = dict(
            control=True,
            injected=True,
            qualified=True,
            elapsed_s=1,
            budget_s=3,
            state_ok=True,
            writes=["a"],
            retained=["a"],
            checkpoint=["a"],
            resumed=True,
        )
        data = [x, dict(x, writes=["a", "a"]), dict(x, retained=[]), dict(x, injected=False)]
        self.assertAlmostEqual(m.faults("interrupt", data)["AG-5"]["value"], 100 / 3)
        self.assertAlmostEqual(m.faults("context", data)["AG-4"]["value"], 200 / 3)
        self.assertIsNone(m.faults("context", [dict(x, state_ok=None)])["AG-4"]["value"])

    def test_duplicate_capture(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "capture").mkdir()
            for i in range(2):
                append(p / "requests.jsonl", dict(request_id=i, session_id="s"))
                append(p / "capture/s.jsonl", dict(request_id=0, session_id="s"))
            with self.assertRaisesRegex(ValueError, "重复"):
                freeze(p, "s")
