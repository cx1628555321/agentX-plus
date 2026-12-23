"""Resolve BookBridge without searching the user's filesystem or importing the agent."""

import os
from pathlib import Path

from axplus.common import ROOT

DEFAULT_BOOKBRIDGE = ROOT / "agents" / "bookbridge-agent"
PYTHON = Path(".venv/bin/python")


def missing_files(root: Path, *, require_entry=True):
    needed = [PYTHON, Path("run_task")] if require_entry else [PYTHON]
    return [
        str(name)
        for name in needed
        if not (root / name).is_file() or not os.access(root / name, os.X_OK)
    ]


def interpreter(root: Path, *, require_entry=True):
    root = root.resolve()
    missing = missing_files(root, require_entry=require_entry)
    if missing:
        raise ValueError(
            f"BookBridge {root} 缺少可执行文件 {', '.join(missing)}。"
            "请按 agents/bookbridge-agent/README.md 准备独立环境，或用 --bb 指定已有工程。"
        )
    # Keep the venv path intact. Resolving this symlink would bypass its site-packages.
    return root / PYTHON
