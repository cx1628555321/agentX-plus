"""Harness-side adaptation for the existing BookBridge run_task and practice rubric."""

import json
import os
import sys
from pathlib import Path


def run(root, python):
    env = dict(os.environ, BOOKBRIDGE_PYTHON=python, BOOKBRIDGE_GAAC_QWEN_NO_THINKING="1")
    entry = str(Path(root) / "run_task")
    os.execve(entry, [entry, "--task", env["GAAC_TASK_PATH"], "--out", env["GAAC_OUTPUT_DIR"]], env)


def assess(item):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from axplus.common import gaac
    from axplus.quality import safe

    task = item["task"]
    out = Path(item["out"])
    if task["grading"]["kind"] != "rubric":
        raise ValueError("Expected practice rubric")
    for c in task["grading"]["checks"]:
        safe(c["file"])
    grade = gaac.grade(task, "", str(out), str(out.parent))
    name = safe(task["deliverables"][0]["path"])
    file = out / name
    text = file.read_text(encoding="utf-8").strip()
    grade["native_pass"] = bool(
        file.is_file()
        and not file.is_symlink()
        and file.suffix == ".md"
        and text
        and "\x00" not in text
        and "<think>" not in text
        and "</think>" not in text
    )
    return grade


def state(data):
    # A rejected first call cannot count as a recoverable submission without a delivered file.
    if not data.get("qualified"):
        return dict(state_ok=False, writes=[])
    return dict(state_ok=None)


if __name__ == "__main__":
    if sys.argv[1] == "run":
        run(*sys.argv[2:])
    else:
        print(json.dumps({"judge": assess, "state": state}[sys.argv[1]](json.load(sys.stdin))))
