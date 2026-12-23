"""Build the portable guide and its standalone SVGs with the actual planner, entirely offline."""

import hashlib
import json
from html import escape
from pathlib import Path
from string import Template

from axplus.agent import plan
from axplus.common import ROOT, load
from axplus.html_report import CATALOG
from axplus.metrics import IDS

from .diagrams import GRAPHS

HERE = Path(__file__).parent
DOCS = ROOT / "docs"
GOALS = ["quality", "timed-freeze-1", "agentx-freeze-1", "all", *IDS]
COMPACT = {
    "01": [
        ("输入", "评测目标与配置"),
        ("控制器", "展开依赖 → 选择工具"),
        ("执行", "作答、回放或专项实验"),
        ("反馈", "记录结果，继续选择"),
        ("汇总", "质量与性能报告 → 人工复核"),
    ],
    "02": [
        ("准备", "展开计划，核验已有记录"),
        ("检查", "缺前置则阻塞，有 STOP 则汇总"),
        ("选择", "本地策略或可选规划模型"),
        ("执行", "运行一项工具并保存观测"),
        ("循环", "回到检查，完成后汇总"),
    ],
    "03": [
        ("控制器", "启动网关，向子进程发题"),
        ("作答者", "仓内 BookBridge 通过网关请求推理"),
        ("服务", "返回内容与用量，网关记账"),
        ("作答者", "交付文件并退出"),
        ("评审", "核对作品、计量与轨迹"),
    ],
    "04": [
        ("来源", "本轮作答或参考归档"),
        ("冻结", "核对身份、正文与终态"),
        ("引擎", "AgentX 或 timed 回放"),
        ("计量", "逐次核对发送与终态"),
        ("汇总", "成功率、TTFT、TPOT、达标吞吐"),
    ],
    "05": [
        ("日常 A", "在 Mac 或 Linux 启动测试"),
        ("本机", "控制器、仓内 BookBridge 和网关"),
        ("连接", "可达的推理服务"),
        ("专项 B", "在准备好的 Linux 主机启动"),
        ("本机", "Harness、vLLM 和 3090 采样"),
    ],
}


def snapshot():
    """Logical dependencies only. No private configuration, machine paths or credentials."""
    results = {}
    for kind in ["default", "reference"]:
        cfg = load(ROOT / "config/development.json")
        if kind == "reference":
            cfg["frozen_traces"] = [True]  # plan() tests presence, never reads a capture.
        results[kind] = {}
        for goal in GOALS:
            registry = plan(cfg, [goal])
            results[kind][goal] = [
                [t.name, list(t.requires), list(t.needs), list(t.metrics)] for t in registry.values()
            ]
    return results


def diagram(key, svg):
    compact = "".join(f"<li><b>{role}</b><span>{text}</span></li>" for role, text in COMPACT[key[:2]])
    return f'''<figure>
    <ol class="compact c{key[:2]}">{compact}</ol>
    <div class="picture">{svg}</div>
    <figcaption><span>图 {key[:2]}　·　{escape(svg.split("</title>")[0].split(">")[-1])}</span>
    <div><button type="button" class="enlarge enhanced">放大查看 ↗</button>
    <a class="download" href="figures/{key}.svg" download="{key}.svg">保存 SVG ↓</a></div></figcaption>
    </figure>'''


def files():
    graphs = {name: fn() for name, fn in GRAPHS.items()}
    for key, svg in graphs.items():
        yield DOCS / "figures" / (key + ".svg"), svg + "\n"
    entries = {f"figure{k[:2]}": diagram(k, s) for k, s in graphs.items()}
    src = [
        *sorted((ROOT / "axplus").glob("*.py")),
        ROOT / "config/development.json",
        ROOT / "tools/bookbridge/target.py",
        ROOT / "agents/bookbridge-agent/run_task",
        ROOT / "agents/bookbridge-agent/bookbridge/gaac_task.py",
        ROOT / "tools/bookbridge/quickstart.py",
        ROOT / "tools/bookbridge/adapter.py",
        ROOT / "tools/lab/run.py",
        ROOT / "tools/offline_demo.py",
        ROOT / "vendor/lock.json",
    ]
    sha = hashlib.sha256(b"".join(p.read_bytes() for p in src)).hexdigest()
    options = []
    for goal in GOALS:
        name = (
            CATALOG[goal][1]
            if goal in IDS
            else {
                "quality": "基准作答",
                "all": "全量目标",
                "timed-freeze-1": "时序回放",
                "agentx-freeze-1": "AgentX 回放",
            }[goal]
        )
        options.append(f'<option value="{goal}">{goal}　{escape(name)}</option>')
    page = Template((HERE / "page.html").read_text()).substitute(
        **entries,
        options="".join(options),
        sha=sha[:12],
        data=json.dumps(snapshot(), ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c"),
        css=(HERE / "layout.css").read_text(),
        script=(HERE / "guide.js").read_text(),
        vendor=load(ROOT / "vendor/lock.json")["commit"][:12],
    )
    yield DOCS / "architecture.html", page


if __name__ == "__main__":
    for path, text in files():
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text, encoding="utf-8")
        print(path.relative_to(ROOT))
