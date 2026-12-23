"""Goal-directed controller with a typed tool frontier, guarded actions and durable observations."""

import fcntl
import json
import os
import shutil
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import metrics as m
from . import replay
from . import scenarios as s
from .common import ROOT, append, digest, encode, load, save
from .review import diagnostics


@dataclass(frozen=True)
class Tool:
    name: str
    purpose: str
    metrics: tuple = ()
    requires: tuple = ()
    needs: tuple = ()


def catalog(cfg):
    answer = Tool(
        "answer", "真实作答、交付、轨迹审计及逐题判分", ("AG-1", "A02"), (), ("agent", "tasks")
    )
    tools = [
        answer,
        Tool("cost", "核对实付账单与 GPU 租约", ("A03", "AG-3"), ("answer",), ("accounting",)),
        Tool("freeze", "核对逐条 ID 和模型请求，冻结选手 Trace", (), ("answer",)),
        Tool("reference", "核对并载入统一的网关 Trace", (), (), ("frozen_traces",)),
    ]
    streams = ("freeze", "reference") if cfg.get("frozen_traces") else ("freeze",)
    source = "reference" if cfg.get("frozen_traces") else "freeze"
    for root in streams:
        for c in cfg["concurrency"]:
            for engine in ("agentx", "timed"):
                tools.append(
                    Tool(
                        f"{engine}-{root}-{c}",
                        f"{engine} C={c} {root} 请求计量",
                        m.IDS[4:8],
                        (root,),
                        ("tokenizer", "aiperf") if engine == "agentx" else (),
                    )
                )
    tools.append(Tool("cache", "前缀开关配对及恢复", ("KV-2",), (source,), ("cache_control",)))
    for case in ("plain", "wait", "competition", "both"):
        tools.append(
            Tool(
                "probe-" + case,
                "状态更新及首次恢复 " + case,
                ("KV-4", "E3.4"),
                (source,) if case in ("competition", "both") else (),
            )
        )
    tools.append(Tool("pressure", "固定前景、突发背景与连续恢复窗口", ("RES-1", "RES-2"), (source,)))
    for case in ("tool_timeout", "context", "interrupt"):
        tools.append(
            Tool(
                "fault-" + case,
                "健康对照及故障 " + case,
                ("AG-5" if case == "interrupt" else "AG-4",),
                ("answer",),
                ("state_verifier",),
            )
        )
    for c in cfg["stress_concurrency"]:
        tools.append(
            Tool(
                f"quality-{c}", f"背景并发 {c} 下重新作答与逐题质量差值", ("AG-1",), ("answer", source)
            )
        )
    return {t.name: t for t in tools}


def plan(cfg, goals):
    registry = catalog(cfg)
    targets = set()
    for g in goals:
        if g == "all":
            targets.update(registry)
        elif g == "quality":
            targets.add("answer")
        elif g in registry:
            targets.add(g)
        elif g in m.IDS:
            targets.update(t.name for t in registry.values() if g in t.metrics)
        else:
            raise ValueError(f"未知目标 {g}")

    def expand(name):
        targets.add(name)
        for p in registry[name].requires:
            expand(p)

    for name in list(targets):
        expand(name)
    return {n: t for n, t in registry.items() if n in targets}


def gaps(tool, cfg):
    missing = [k for k in tool.needs if not cfg.get(k)]
    if "aiperf" in tool.needs:
        if not shutil.which(cfg.get("aiperf", "aiperf")):
            missing.append("aiperf")
        if not Path(cfg.get("tokenizer") or "/nonexistent").is_dir():
            missing.append("tokenizer")
    return sorted(set(missing))


def choose(cfg, goals, ready, observations):
    """LLM can select exactly one legal tool. No task, credential or replay payload leaves the board."""
    planner = cfg.get("planner")
    if planner:
        names = {t.name.replace("-", "_"): t for t in ready}
        tools = [
            dict(
                type="function",
                function=dict(
                    name=n,
                    description=t.purpose,
                    parameters={"type": "object", "properties": {}, "additionalProperties": False},
                ),
            )
            for n, t in names.items()
        ]
        payload = dict(
            model=planner["model"],
            tools=tools,
            tool_choice="required",
            messages=[
                dict(
                    role="system",
                    content="Select one test capability to close evidence gaps. Prefer independent controls after failure.",
                ),
                dict(role="user", content=encode(dict(goals=goals, observations=observations))),
            ],
        )
        headers = {"Content-Type": "application/json"}
        if os.getenv("AX_PLANNER_KEY"):
            headers["Authorization"] = "Bearer " + os.environ["AX_PLANNER_KEY"]
        req = urllib.request.Request(planner["url"], encode(payload).encode(), headers)
        with urllib.request.urlopen(req, timeout=15) as response:
            calls = json.load(response)["choices"][0]["message"]["tool_calls"]
        fn = calls[0]["function"]
        if len(calls) != 1 or fn["name"] not in names or json.loads(fn["arguments"]) != {}:
            raise ValueError("规划器返回了未授权动作")
        return names[fn["name"]], "model"
    covered = {i for obs in observations.values() for i in obs.get("measured", [])}

    def benefit(t):
        downstream = sum(t.name in other.requires for other in catalog(cfg).values())
        return len(set(t.metrics) - covered), downstream, -len(t.needs)

    return max(ready, key=benefit), "policy"


def walk(obj):
    if isinstance(obj, dict):
        for key, val in obj.items():
            if key in m.IDS and isinstance(val, dict) and "value" in val:
                yield key, val
            else:
                yield from walk(val)


class Harness:
    def __init__(self, cfg, goals, root):
        self.cfg = cfg
        self.goals = goals
        self.root = Path(root).resolve()
        self.plan = plan(cfg, goals)
        self.memory = {}
        self.tasks = [load(path) for path in cfg["tasks"]]
        self.fingerprint = digest(
            [
                cfg,
                self.tasks,
                goals,
                load(ROOT / "vendor/lock.json"),
                {p.name: p.read_text() for p in (ROOT / "axplus").glob("*.py")},
                {p.name: p.read_text() for p in (ROOT / "taskforge").glob("*.py")}
                if any("taskforge.grade" in cmd for cmd in cfg.get("graders",{}).values()) else {},
            ]
        )

    def result(self, n):
        return load(self.root / n / "result.json")

    def invoke(self, t):
        cfg = self.cfg
        name = t.name
        folder = self.root / name / "evidence"
        if name == "answer":
            from .telemetry import measured_batch

            trials = measured_batch(
                folder, cfg, lambda: s.run_batch(folder, cfg, self.tasks)
            )
            return dict(trials=trials, metrics=m.tasks(trials, {}))
        if name == "cost":
            return dict(metrics=s.account(cfg, self.result("answer")["trials"], folder))
        if name in ("freeze", "reference"):
            items = (
                cfg["frozen_traces"]
                if name == "reference"
                else self.result("answer")["trials"]
            )
            traces = [
                replay.freeze(
                    Path(x["folder"]) / "gateway",
                    x["trial"],
                    streaming_copy=cfg.get("streaming_copy") is True,
                )
                for x in items
            ]
            if any(
                p["body"].get("model") != cfg["model"] for seq in traces for p in seq
            ):
                raise ValueError("请求模型与目标配置不一致")
            return dict(
                traces=traces, sha256=digest(traces), turns=sum(map(len, traces))
            )
        if name.startswith("fault-"):
            return s.inject(
                folder, cfg, self.tasks, self.result("answer")["trials"], name[6:]
            )
        traces = self.result(t.requires[-1])["traces"] if t.requires else []
        if name.startswith("quality-"):
            data = s.stress_quality(
                folder,
                cfg,
                self.tasks,
                traces,
                self.result("answer")["trials"],
                int(name[8:]),
            )
            return dict(**data, metrics=m.tasks(data["trials"], {}))
        if name == "cache":
            metrics = s.cache_pair(folder, cfg, traces)
        elif name == "pressure" or name.startswith("probe-"):
            from .telemetry import thermal_guard

            with thermal_guard(folder.parent, cfg):
                if name == "pressure":
                    metrics = s.resilience(folder, cfg, traces)
                else:
                    metrics = s.restore(folder, cfg, traces, name[6:])
        else:
            engine, _, c = name.split("-")
            metrics = replay.replay(folder, cfg, traces, int(c), engine)
        return dict(metrics=metrics)

    def note(self, name, state, **details):
        item = dict(tool=name, state=state, **details)
        self.memory[name] = item
        append(self.root / "events.jsonl", dict(at=time.time(), **item))
        save(
            self.root / "memory.json",
            dict(
                fingerprint=self.fingerprint,
                observations=self.memory,
                mode=self.cfg["mode"],
                model=self.cfg.get("model"),
                bank=self.cfg.get("bank_digest"),
                target=self.cfg.get("target_label"),
            ),
        )

    def run(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / ".lock").open("a") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self._loop()

    def _loop(self):
        state = self.root / "memory.json"
        if state.exists():
            prev = load(state)
            if prev["fingerprint"] != self.fingerprint:
                raise ValueError("目标或配置已变更，请使用新目录")
            self.memory = prev["observations"]
            for n, obs in list(self.memory.items()):
                if obs["state"] == "running":
                    self.note(n, "interrupted", reason="未确认终态，禁止自动重复副作用")
                elif obs.get("sha256") and digest(self.result(n)) != obs["sha256"]:
                    raise ValueError("证据被修改 " + n)
        if self.memory.get("cache", {}).get("state") in ("interrupted", "failed"):
            receipt = self.root / "cache/evidence/restore.json"
            if not receipt.exists() or not load(receipt).get("restored"):
                return self.reports()
        while len(self.memory) < len(self.plan):
            if (self.root / "STOP").exists():
                break
            ready = []
            for n, t in self.plan.items():
                if n in self.memory:
                    continue
                unavailable = gaps(t, self.cfg)
                bad = [
                    p
                    for p in t.requires
                    if p in self.memory and self.memory[p]["state"] not in ("complete", "partial")
                ]
                if unavailable or bad:
                    self.note(n, "blocked", reason="缺少 " + ",".join(unavailable + bad))
                elif all(p in self.memory for p in t.requires):
                    ready.append(t)
            if not ready:
                if len(self.memory) < len(self.plan):
                    raise RuntimeError("不可达目标")
                break
            try:
                t, policy = choose(
                    self.cfg,
                    self.goals,
                    ready,
                    {
                        n: {k: v for k, v in o.items() if k in ("state", "measured", "missing")}
                        for n, o in self.memory.items()
                    },
                )
            except Exception as exc:
                if not self.cfg.get("planner"):
                    raise
                append(self.root / "events.jsonl", dict(planner_error=type(exc).__name__))
                t, policy = choose({**self.cfg, "planner": None}, self.goals, ready, self.memory)
            self.note(t.name, "running", policy=policy)
            try:
                data = self.invoke(t)
                save(self.root / t.name / "result.json", data)
                points = [(k, v) for k, v in walk(data.get("metrics")) if k in t.metrics]
                missing = sorted(
                    set(k for k, v in points if v["value"] is None)
                    | (set(t.metrics) - {k for k, v in points})
                )
                measured = sorted({k for k, v in points if v["value"] is not None})
                self.note(
                    t.name,
                    "partial" if missing else "complete",
                    policy=policy,
                    missing=missing,
                    measured=measured,
                    sha256=digest(data),
                )
            except Exception as exc:  # noqa: BLE001 - isolate failures at the tool boundary
                self.note(t.name, "failed", reason=f"{type(exc).__name__} {exc}"[:350])
                if t.name == "cache" and "restore.json" in str(exc):
                    break
        return self.reports()

    def reports(self):
        quality = {}
        performance = {}
        gaps_by_tool = {}
        for n, t in self.plan.items():
            obs = self.memory.get(n, {"state": "pending"})
            if obs["state"] != "complete":
                gaps_by_tool[n] = obs
            if not obs.get("sha256"):
                continue
            result = self.result(n)
            if "trials" in result:
                quality[n] = result["trials"]
            if "metrics" in result:
                # Only include metrics owned by this experiment.
                def select(obj, owned=t.metrics):
                    return {
                        k: v if k in owned else select(v, owned)
                        for k, v in obj.items()
                        if k in owned or (k not in m.IDS and isinstance(v, dict))
                    }

                performance[n] = select(result["metrics"])
        trials = quality.get("answer", [])
        missing_tracks = [
            k
            for k in self.cfg["task_tracks"]
            if not any(x["track"] == k and x["accepted"] is True for x in trials)
        ]
        measured = {k for k, v in walk(performance) if v["value"] is not None}
        diagnostics_paths = diagnostics(self.root, self.plan, gaps_by_tool)
        by_track = {k: [x for x in trials if x["track"] == k] for k in self.cfg["task_tracks"]}
        distinct = {k: len({x["task"] for x in v}) for k, v in by_track.items()}
        sufficient = (
            self.cfg["mode"] != "synthetic"
            and not missing_tracks
            and {"ppt", "finance", "deep-research"} <= set(by_track)
            and set(self.plan) == set(catalog(self.cfg))
            and not gaps_by_tool
            and set(m.IDS) <= measured
            and "freeze" in self.memory
        )
        if self.cfg["mode"] == "formal":
            sufficient = sufficient and min(distinct.values(), default=0) >= 2
        summary = dict(
            diagnostics=diagnostics_paths,
            distinct_tasks=distinct,
            evidence_ready=bool(sufficient),
            mode=self.cfg["mode"],
            goals=self.goals,
            measured=sorted(measured),
            unmeasured=sorted(set(m.IDS) - measured),
            missing_tracks=missing_tracks,
            gaps=gaps_by_tool,
            review="待人工评审",
            thresholds="开发配置，未确定正式门槛",
        )
        save(
            self.root / "quality-report.json",
            dict(
                mode=self.cfg["mode"],
                trials=quality,
                missing_tracks=missing_tracks,
                gaps=gaps_by_tool,
                diagnostics=diagnostics_paths,
                distinct_tasks=distinct,
            ),
        )
        save(self.root / "performance-report.json", dict(results=performance, **summary))
        save(self.root / "review.json", summary)
        from .html_report import run_report

        context = {k: self.cfg[k] for k in ("model", "resilience") if k in self.cfg}
        save(self.root / "report-context.json", context)
        run_report(self.root, cfg=context)
        return summary
