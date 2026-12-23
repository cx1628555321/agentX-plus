"""Write a private, single-task practice configuration. No service calls or model changes."""

import argparse
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

from axplus.common import ROOT, load
from tools.bookbridge.target import DEFAULT_BOOKBRIDGE, interpreter


def settings(
    bb: Path | None,
    upstream: str,
    model: str,
    tokenizer: Path | None = None,
    *,
    task_override: Path | None = None,
):
    parsed = urlsplit(upstream)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or parsed.path.rstrip("/")
        or any(c.isspace() for c in upstream)
        or parsed.port == 0
    ):
        raise ValueError("请填写推理服务根地址，省略 /v1、路径和认证信息")
    if not model.strip():
        raise ValueError("需要服务实际提供的模型名")
    adapter = [sys.executable, "-B", str(ROOT / "tools/bookbridge/adapter.py")]
    if bb is None:
        if task_override is None:
            raise ValueError("内置示例需要指定练习题")
        task = task_override
        agent = [sys.executable, "-B", str(ROOT / "taskforge/participant.py")]
    else:
        bb = bb.resolve()
        python = interpreter(bb)
        task = task_override or bb / "examples/gaac/core-metrics/scene.json"
        agent = [*adapter, "run", str(bb), str(python)]
    if load(task).get("track") != "deep-research":
        raise ValueError(f"请核对 BookBridge 练习题 {task}")
    cfg = load(ROOT / "config/development.json")
    cfg.update(
        mode="practice",
        model=model.strip(),
        upstream=upstream.rstrip("/"),
        task_tracks=["deep-research"],
        tasks=[str(task)],
        agent=agent,
        graders={"deep-research": [*adapter, "judge"]},
        rounds=1,
        task_slots=1,
        concurrency=[1],
        stress_concurrency=[1],
        background_c=1,
        probe_sessions=1,
        streaming_copy=True,
        aiperf=str(Path(sys.executable).parent / "aiperf"),
    )
    if tokenizer is not None:
        if not tokenizer.is_dir():
            raise ValueError("tokenizer 需要已备好的本地目录")
        cfg["tokenizer"] = str(tokenizer.resolve())
    return cfg


def main():
    p = argparse.ArgumentParser(description="仅生成 BookBridge 单题练习配置，不启动测试或服务")
    p.add_argument("--bb", type=Path, default=DEFAULT_BOOKBRIDGE, help="默认使用仓内 agents/bookbridge-agent")
    p.add_argument("--upstream", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--tokenizer", type=Path)
    p.add_argument("--out", type=Path, default=ROOT / "config/local.json")
    a = p.parse_args()
    os.umask(0o077)
    try:
        cfg = settings(a.bb, a.upstream, a.model, a.tokenizer)
        with a.out.open("x", encoding="utf-8") as fp:
            fp.write(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    except FileExistsError:
        p.error("文件已存在，请用 --out 指定新的配置文件")
    except (OSError, ValueError) as exc:
        p.error(str(exc))
    print(f"已生成 {a.out}，尚未连接推理服务。可用 --goals quality 检查单题计划。")


if __name__ == "__main__":
    main()
