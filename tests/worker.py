"""Trusted synthetic process fixture: agent, verifier and CLI double. No remote calls."""

import json
import os
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path


def send(url, data):
    assert url.startswith("http://127.0.0.1:")
    with urllib.request.urlopen(
        urllib.request.Request(url, json.dumps(data).encode(), {"Content-Type": "application/json"}),
        timeout=5,
    ) as resp:
        return resp.read()


def agent():
    task = json.loads(Path(os.environ["GAAC_TASK_PATH"]).read_text())
    assert "grading" not in task
    assert "AX_PLANNER_KEY" not in os.environ
    path = Path(os.environ["GAAC_CHECKPOINT"])
    if os.environ["GAAC_RESUME"] == "0":
        path.write_text('{"confirmed":["abc"]}')
        time.sleep(0.08)
    for url, body in [
        (os.environ["GAAC_TOOL_URL"] + "/test/x", {}),
        (
            os.environ["OPENAI_BASE_URL"] + "/chat/completions",
            dict(
                messages=[dict(role="user", content=task["prompt"])],
                stream=True,
                model=os.environ["OPENAI_MODEL"],
            ),
        ),
    ]:
        try:
            send(url, body)
        except urllib.error.HTTPError:
            send(url, body)
    for item in task["deliverables"]:
        p = Path(item["path"])
        if p.suffix == ".md":
            p.write_text("quality check")
        else:
            ppt = p.suffix == ".pptx"
            with zipfile.ZipFile(p, "w") as z:
                z.writestr("[Content_Types].xml", "<Types/>")
                z.writestr("ppt/presentation.xml" if ppt else "xl/workbook.xml", "<main/>")
                z.writestr(
                    "ppt/slides/slide1.xml" if ppt else "xl/worksheets/sheet1.xml",
                    "<sp/>" if ppt else "<c><f>A1</f></c>",
                )


if __name__ == "__main__":
    if "profile" in sys.argv:
        get = lambda flag: sys.argv[sys.argv.index(flag) + 1]
        assert get("--custom-dataset-type") == "raw_payload"
        files = list(Path(get("--input-file")).glob("*.jsonl"))
        assert len(files) == int(get("--num-conversations"))
        for f in files:
            for line in f.read_text().splitlines():
                send(get("--url") + "/v1/chat/completions", json.loads(line))
    elif sys.argv[1] == "agent":
        agent()
    else:
        payload = json.load(sys.stdin)
        if "trials" in payload:
            print(
                json.dumps(
                    dict(
                        verified=True,
                        bills={t["trial"]: 1 for t in payload["trials"]},
                        leases=[dict(gpu="GPU0", lease_id="a", start=0, end=3600, share=1)],
                    )
                )
            )
        else:
            print(
                json.dumps(
                    dict(
                        quality_score=82,
                        quality_pass=True,
                        native_pass=True,
                        criteria=["synthetic"],
                        writes=["abc"],
                        retained=["abc"],
                        state_ok=True,
                        effective=payload.get("mode"),
                        restored=True,
                        hardware="fixture",
                        version="mock",
                        config_excluding_cache="fixed",
                        cleared=True,
                        warmed=True,
                        memory_competition=True,
                    )
                )
            )
