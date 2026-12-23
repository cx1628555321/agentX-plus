"""Controlled experiments. The load source never supplies a task quality verdict."""

import contextlib
import json
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import metrics as m
from . import telemetry as tel
from .common import digest, hook, save
from .replay import sleep_until, timed
from .trial import execute
from .wire import Meter


def workload(traces):
    return [part["body"] for trace in traces for part in trace]


def run_batch(folder, cfg, tasks, fault=""):
    if not tasks:
        raise ValueError("需要 task.json")
    if not cfg.get("agent"):
        raise ValueError("需要 agent argv")
    results = []
    with ThreadPoolExecutor(cfg["task_slots"]) as pool:
        for r in range(cfg["rounds"]):
            issued = time.monotonic()
            jobs = [
                pool.submit(execute, folder / f"trial-{j:04}-{r}", cfg, task, r, fault, issued)
                for j, task in enumerate(tasks)
            ]
            results.extend(job.result() for job in jobs)
    return results


def account(cfg, trials, folder):
    if "accounting" not in cfg:
        return m.tasks(trials, {})
    if isinstance(cfg["accounting"], dict):
        from .resources import account_files

        evidence = account_files(cfg["accounting"], trials, folder)
        save(folder / "accounting.json", evidence)
        return m.tasks(trials, evidence)
    claims = hook(cfg, "accounting", {"trials": trials})
    save(folder / "accounting.json", claims)
    if claims.get("verified") is not True:
        raise ValueError("账单或租约未核验")
    return m.tasks(trials, claims)


def cache_pair(folder, cfg, traces):
    c = cfg["cache_concurrency"]
    facts = {}
    measured = []
    folder.mkdir(parents=True)
    try:
        for mode in ("off", "on"):
            info = hook(
                cfg,
                "cache_control",
                dict(
                    mode=mode,
                    upstream=cfg["upstream"],
                    model=cfg["model"],
                    concurrency=c,
                    workload=digest(traces),
                ),
            )
            facts[mode] = info
            save(folder / f"{mode}.json", info)
            if info.get("effective") != mode or not info.get("warmed") or not info.get("cleared"):
                raise ValueError("未证实缓存切换、清理和预热")
            meter = Meter(folder / mode, cfg)
            timed(meter, traces, c)
            measured.append(meter.records())
    finally:
        try:
            receipt = hook(cfg, "cache_control", {"mode": "restore", "upstream": cfg["upstream"]})
        except Exception as exc:
            save(folder / "restore.json", dict(restored=False, error=type(exc).__name__))
            raise RuntimeError("缓存恢复失败，检查 restore.json") from exc
        save(folder / "restore.json", receipt)
        if not receipt.get("restored"):
            raise RuntimeError("缓存设置未确认恢复，请检查 restore.json")
    match = all(
        facts["off"].get(k) and facts["off"][k] == facts["on"].get(k)
        for k in ("hardware", "version", "config_excluding_cache")
    )
    return m.cache(*measured, match, cfg.get("min_pairs", 1))


@contextlib.contextmanager
def background(meter, traces, n, phase=None):
    bodies = workload(traces)
    ready = threading.Event()
    stop = threading.Event()

    def worker(index):
        i = index
        while not stop.is_set():
            body = (
                tel.payload(meter.config, index, i, phase)
                if phase
                else bodies[i % len(bodies)]
            )
            r = meter.send(body, str(i), "bg")
            if phase and (
                not m.ok(r) or i // n >= meter.config["adaptive"]["max_cycles"]
            ):
                stop.set()
                raise RuntimeError("竞争负载失败或超出请求上限")
            if m.ok(r):
                ready.set()
            i += n

    with ThreadPoolExecutor(n) as pool:
        jobs = [pool.submit(worker, i) for i in range(n)]
        try:
            if not ready.wait(meter.config.get("timeout_s", 60)):
                raise ValueError("背景负载未成功")
            yield
        finally:
            stop.set()
            for job in jobs:
                job.result()


def probe(meter, cfg, wait):
    tag = secrets.token_hex(8)
    secret = secrets.token_hex(8)
    expected = {"session": tag, "version": 2, "value": secret}
    messages = [{"role": "user", "content": f"Session {tag}, version 1, value OLD. Acknowledge."}]

    def send(stage):
        return meter.send(
            dict(
                model=cfg["model"],
                messages=messages,
                temperature=0,
                max_tokens=96,
                **({"chat_template_kwargs": cfg["probe_template"]} if "probe_template" in cfg else {}),
                stream=True,
                stream_options=dict(include_usage=True),
            ),
            tag + "-" + stage,
            "probe",
        )

    first = send("init")
    plan = dict(expected=expected, first=None, assertions=False, limit_ms=cfg["restore_limit_ms"])
    if not m.ok(first):
        return plan
    messages.extend(
        [
            dict(role="assistant", content=first["text"]),
            dict(role="user", content=f"Replace value with {secret}, version 2. Acknowledge only."),
        ]
    )
    update = send("update")
    if not m.ok(update):
        return plan
    messages.extend(
        [
            dict(role="assistant", content=update["text"]),
            dict(
                role="user",
                content="Return only JSON for the latest state with keys session, version (integer), value.",
            ),
        ]
    )
    if wait:
        time.sleep(cfg["wait_s"])
    answer = send("first")
    plan.update(first=answer, wait_s=answer["send"] - update["end"])
    try:
        plan["assertions"] = json.loads(answer.get("text", "")) == expected
    except ValueError:
        pass
    return plan


def restore(folder, cfg, traces, condition):
    competition = condition in ("competition", "both")
    meter = Meter(folder, cfg)
    adaptive = competition and cfg.get("adaptive")
    n = tel.calibrate(folder, cfg, "kv") if adaptive else cfg["background_c"]
    ctx = (
        background(meter, traces, n, "kv" if adaptive else None)
        if competition
        else contextlib.nullcontext()
    )
    watch = tel.watch(folder, cfg) if adaptive else contextlib.nullcontext()
    with watch as samples, ctx, ThreadPoolExecutor(cfg["probe_sessions"]) as pool:
        jobs = [
            pool.submit(probe, meter, cfg, condition in ("wait", "both"))
            for _ in range(cfg["probe_sessions"])
        ]
        plans = [j.result() for j in jobs]
    save(folder / "plans.json", plans)
    meter.records()
    result = m.restoration(plans)
    if competition:
        proof = (
            hook(cfg, "pressure_verifier", dict(path=str(folder), scenario=condition))
            if cfg.get("pressure_verifier")
            else {}
        )
        if adaptive:
            live = tel.competition(
                samples, plans, meter.records(), cfg["adaptive"]["kv_threshold"]
            )
            if cfg.get("pressure_verifier"):
                live["external"] = proof
                live["memory_competition"] &= proof.get("memory_competition") is True
            proof = live
        save(folder / "pressure.json", proof)
        if proof.get("memory_competition") is not True:
            for item in result.values():
                item.update(
                    observed=item["value"],
                    value=None,
                    missing="背景已施加，缺显存竞争验证",
                )
    return result


def resilience(folder, cfg, traces):
    policy = cfg["resilience"]
    meter = Meter(folder, cfg)
    if cfg.get("adaptive"):
        workers = tel.calibrate(folder, cfg, "load")
        if workers + policy["max_inflight"] > cfg["adaptive"]["client_limit"]:
            raise ValueError("前后台总并发超限")
        with tel.watch(folder, cfg) as samples:
            result = _windows(folder, cfg, traces, meter, workers)
        from .common import load

        start = load(folder / "windows.json")["start"]
        return tel.verify_windows(folder, result, samples, start, policy)
    return _windows(folder, cfg, traces, meter, cfg["background_c"])


def _windows(folder, cfg, traces, meter, workers):
    policy = cfg["resilience"]
    bodies = workload(traces)
    width = policy["window_s"]
    n = policy["per_window"]
    if (
        min(n, width, policy["k"], policy["min_bg"]) <= 0
        or policy["observe"] < policy["k"]
    ):
        raise ValueError("无效韧性窗口")
    start = time.monotonic() + 0.03

    def dispatch(i, j, role):
        count = n if role == "fg" else policy["background_per_window"]
        at = start + i * width + j * width / count
        sleep_until(at)
        if role == "bg" and time.monotonic() >= start + 2 * width:
            return
        body = (
            tel.payload(cfg, i, j, "load")
            if cfg.get("adaptive") and role == "bg"
            else bodies[j % len(bodies)]
        )
        return meter.send(body, f"{role}-{i}-{j}", role)

    with (
        ThreadPoolExecutor(policy["max_inflight"]) as fg,
        ThreadPoolExecutor(workers) as bg,
    ):
        jobs = [
            bg.submit(dispatch, 1, j, "bg")
            for j in range(policy["background_per_window"])
        ]
        jobs.extend(
            fg.submit(dispatch, i, j, "fg")
            for i in range(2 + policy["observe"])
            for j in range(n)
        )
        for job in jobs:
            job.result()
        sleep_until(start + (policy["observe"] + 2) * width)
    records = meter.records()
    save(
        folder / "windows.json",
        dict(start=start, stop_background=start + 2 * width, policy=policy),
    )
    result = m.resilience(records, start, policy, cfg["slo"])
    if any(b["n"] != n for b in result["RES-1"]["windows"]):
        raise ValueError("前景流量未按计划发出，检查 max_inflight")
    return result


def stress_quality(folder, cfg, tasks, traces, reference, c):
    meter = Meter(folder / "background", cfg)
    with background(meter, traces, c):
        trials = run_batch(folder, cfg, tasks)
    lookup = {(r["task"], r["track"], r["round"]): r for r in reference}
    for row in trials:
        old = lookup[row["task"], row["track"], row["round"]]
        row.update(
            baseline=old["trial"],
            score_change=row["score"] - old["score"]
            if None not in (row["score"], old["score"])
            else None,
        )
    return dict(trials=trials, background=len(meter.records()))


def inject(folder, cfg, tasks, reference, kind):
    healthy = {(r["task"], r["track"], r["round"]): r for r in reference}
    records = run_batch(folder, cfg, tasks, kind)
    for row in records:
        control = healthy[row["task"], row["track"], row["round"]]
        row["control"] = control["qualified"] is True
        row["control_trial"] = control["trial"]
    return dict(trials=records, metrics=m.faults(kind, records))
