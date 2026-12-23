"""Reproducible closed-loop demo. Only the model responses and usage are simulated."""

import json
import re
from http.server import BaseHTTPRequestHandler

from axplus.agent import Harness
from axplus.common import load, save
from axplus.wire import serve

from .agent import EXAMPLES, build, bundled, configure, require
from .participant import chapters
from .report import audit, render


def handler(bank, idx):
    records = load(EXAMPLES / "recorded-translations.json")
    outputs = {}
    for e in idx["items"]:
        source = chapters(json.loads(load(bank / e["id"] / "task.json")["prompt"]))
        texts = re.split(r"(?m)(?=^Chapter (?:One|Two|Three)\b)", records[e["id"]])
        outputs.update(zip(source, [t.strip() for t in texts if t.strip()], strict=True))

    class RecordedModel(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            source = request["messages"][-1]["content"]
            if self.path != "/v1/chat/completions" or source not in outputs:
                self.send_error(400)
                return
            usage = {
                "prompt_tokens": 64,
                "completion_tokens": 32,
                "total_tokens": 96,
                "prompt_tokens_details": {"cached_tokens": 0},
            }
            data = json.dumps(
                {
                    "id": "demo",
                    "object": "chat.completion",
                    "model": "recorded-demo",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": outputs[source]},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": usage,
                },
                ensure_ascii=False,
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return RecordedModel


def demo(out):
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    bank = out / "bank"
    plan, session = bundled(True)
    items = {r["id"]: r for r in session.pop("items")}
    idx = build(plan, lambda message: items[message["goal"]["id"]], session, bank, None)
    with serve(handler(bank, idx)) as url:
        cfg = configure(bank, None, url, "recorded-demo", None, 0)
        cfg["mode"] = "synthetic"
        run = out / "run"
        review = Harness(cfg, ["quality"], run).run()
    data = audit(bank, run)
    render(data, out / "report.html")
    records = data["records"]
    summary = {
        "mode": "synthetic",
        "tasks": len(records),
        "delivered": sum("actual" in r for r in records),
        "scores": [r.get("points") for r in records],
        "qualified": sum(r.get("qualified") is True for r in records),
        "requests": sum(r.get("requests", 0) for r in records),
        "gaps": review["gaps"],
    }
    save(out / "summary.json", summary)
    require(
        summary["delivered"] == 5
        and summary["requests"] == 7
        and not review["gaps"]
        and all(r.get("accounting") for r in records)
        and summary["scores"] == [70, 75, 85, 75, 100]
        and [r.get("qualified") for r in records] == [False, False, False, False, True],
        "模拟运行不符合预期，请查看运行目录",
    )
    print(json.dumps(summary, ensure_ascii=False))
    print(out / "report.html")
