"""Exercise the actual pinned AgentX binary against synthetic loopback fixtures only."""

import os
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from test_engine import tiny
from test_workflow import Local, configure

from axplus.agent import Harness
from axplus.common import save
from axplus.wire import serve


def main():
    os.umask(0o077)
    if version("agentx-harness") != "1.0.14":
        raise SystemExit("需要 agentx-harness 1.0.14")
    (ROOT / ".runs").mkdir(exist_ok=True)
    folder = Path(tempfile.mkdtemp(dir=ROOT / ".runs", prefix="synthetic-"))
    print(folder, flush=True)
    with serve(Local) as url:
        cfg = configure(folder, url)
        cfg.update(
            mode="synthetic",
            model="mock",
            aiperf=str(Path(sys.executable).parent / "aiperf"),
            tokenizer=str(tiny(folder)),
            engine_timeout_s=120,
        )
        reference = Harness(cfg, ["quality"], folder / "reference")
        reference.run()
        cfg["frozen_traces"] = reference.result("answer")["trials"]
        save(folder / "synthetic.json", cfg)
        harness = Harness(cfg, ["all"], folder / "run")
        report = harness.run()
        print("本机合成流程，真实 AgentX CLI。业务、评分、资源凭据均为测试替身。")
        print("有值指标", len(report["measured"]), "缺口", report["gaps"])
        return 2 if report["gaps"] or report["unmeasured"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
