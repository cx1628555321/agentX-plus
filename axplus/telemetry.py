"""Independent vLLM samples, private single GPU allocation and bounded calibration."""

import contextlib
import math
import os
import subprocess
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .common import append, load, rows, save
from .metrics import ok
from .wire import Meter

FIELDS = (
    "kv_cache_usage_perc",
    "num_requests_running",
    "num_requests_waiting",
    "num_preemptions_total",
    "request_success_total",
)


def scrape(cfg):
    with urllib.request.urlopen(
        cfg["upstream"].rstrip("/") + "/metrics", timeout=2
    ) as r:
        lines = r.read().decode().splitlines()
    data = {"at": time.monotonic()}
    for key in FIELDS:
        vals = [
            float(s.split()[-1])
            for s in lines
            if s.startswith(("vllm:" + key + "{", "vllm:" + key + " "))
        ]
        if vals and all(math.isfinite(x) for x in vals):
            data[key] = sum(vals)
    if not set(FIELDS) <= data.keys():
        raise ValueError("vLLM 指标缺失")
    return data


def gpu():
    key = "uuid,memory.used,temperature.gpu,power.draw"
    info = (
        subprocess.check_output(
            ["nvidia-smi", "--query-gpu=" + key, "--format=csv,noheader,nounits"],
            text=True,
            timeout=5,
        )
        .strip()
        .splitlines()
    )
    if len(info) != 1:
        raise ValueError("仅支持单卡独立分配")
    uid, used, temp, power = info[0].split(", ")
    return dict(gpu=uid, used_mib=float(used), temp_c=float(temp), power_w=float(power))


def reserved(cfg, service):
    state = load(service)
    if state.get("state") != "ready" or state.get("mode") != "on":
        raise ValueError("私有推理服务未就绪")
    device = gpu()
    pid = state["pid"]
    procs = subprocess.check_output(
        ["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader,nounits"],
        text=True,
        timeout=5,
    ).splitlines()
    owned = [p for p in procs if os.getpgid(int(p)) == pid or os.getsid(int(p)) == pid]
    if not owned:
        raise ValueError("未能关联服务和卡上进程")
    others = sorted(set(procs) - set(owned))
    reading = scrape(cfg)
    if reading["num_requests_running"] or reading["num_requests_waiting"]:
        raise ValueError("分配边界存在活动请求")
    return dict(
        **device, pids=procs, other_pids=others, server_pid=pid, metrics=reading
    )


def measured_batch(folder, cfg, run):
    spec = cfg.get("gpu_observer")
    if not spec:
        return run()
    path = folder / "allocation.json"
    before = reserved(cfg, spec["service"])
    left = time.time()
    trials = run()
    right = time.time()
    after = reserved(cfg, spec["service"])
    expected = sum(
        sum(
            r["kind"] == "model" and r["status"] == "ok"
            for r in rows(Path(t["folder"]) / "gateway/requests.jsonl")
        )
        for t in trials
    )
    seen = (
        after["metrics"]["request_success_total"]
        - before["metrics"]["request_success_total"]
    )
    verified = (
        expected == seen
        and expected > 0
        and all(before[k] == after[k] for k in ("gpu", "pids", "server_pid"))
    )
    item = dict(
        source="single-GPU-vLLM-process-session",
        before=before,
        after=after,
        observed_calls=seen,
        expected_calls=expected,
        observed_consistent=verified,
        verified=False,
        trials=[x["trial"] for x in trials],
        window=[left, right],
        leases=[
            dict(
                gpu=before["gpu"],
                lease_id=f"{before['server_pid']}-{left}",
                start=left,
                end=right,
                share=1,
            )
        ],
    )
    save(path, item)
    if verified:
        from .metrics import tasks

        scenario = tasks(trials, item)["mixed"]["AG-3"]
        scenario.update(kind="one_card_time_proxy", formal=False)
        rate = (
            cfg.get("accounting", {}).get("scenario_cny_per_gpu_hour")
            if isinstance(cfg.get("accounting"), dict)
            else None
        )
        if rate is not None:
            from .metrics import number

            if not number(rate):
                raise ValueError("单价无效")
            accepted = sum(x.get("accepted") is True for x in trials)
            amount = scenario["gpu_hours"] * rate
            scenario.update(
                assumed_rate=rate,
                batch_gpu_cny=amount,
                per_accepted_cny=amount / accepted if accepted else None,
            )
        save(folder / "card-time-scenario.json", scenario)
    return trials


@contextlib.contextmanager
def watch(folder, cfg):
    log = folder / "vllm.jsonl"
    stop = threading.Event()
    samples = []

    def capture():
        data = scrape(cfg)
        samples.append(data)
        append(log, data)

    def loop():
        while not stop.wait(0.10):
            try:
                capture()
            except Exception as e:
                append(log, dict(at=time.monotonic(), error=type(e).__name__))

    capture()
    t = threading.Thread(target=loop, daemon=True)
    t.start()
    try:
        yield samples
    finally:
        stop.set()
        t.join()
        capture()


def protect(cfg, folder):
    if any((p / "STOP").exists() for p in (folder, *list(folder.parents)[:4])):
        raise RuntimeError("已请求停止")
    if cfg["adaptive"].get("max_temp_c"):
        data = gpu()
        append(folder / "gpu.jsonl", dict(**data, at=time.monotonic()))
        if data["temp_c"] >= cfg["adaptive"]["max_temp_c"]:
            raise RuntimeError("已达温度上限")


@contextlib.contextmanager
def thermal_guard(folder, cfg):
    if not cfg.get("adaptive", {}).get("max_temp_c"):
        yield
        return
    stop = threading.Event()
    reason = []

    def poll():
        while not stop.wait(0.75):
            try:
                protect(cfg, folder)
            except Exception as e:
                reason.append(str(e))
                save(folder / "THERMAL_STOP", dict(reason=str(e), at=time.time()))
                return

    folder.mkdir(parents=True, exist_ok=True)
    protect(cfg, folder)
    t = threading.Thread(target=poll, daemon=True)
    t.start()
    try:
        yield
    finally:
        stop.set()
        t.join()
    if reason:
        raise RuntimeError(reason[0])


def payload(cfg, worker, index, phase):
    a = cfg["adaptive"]
    length = a[phase + "_words"]
    if not 1 <= length <= a["max_prompt_words"] or not 1 <= a[phase + "_tokens"] <= 512:
        raise ValueError("负载长度越界")
    return dict(
        model=cfg["model"],
        messages=[
            dict(
                role="user",
                content=f"{phase}-{worker}-{index} "
                + (" blue" * length)
                + " Continue the sequence.",
            )
        ],
        chat_template_kwargs={"enable_thinking": False},
        stream=True,
        temperature=0,
        ignore_eos=True,
        max_tokens=a[phase + "_tokens"],
        stream_options=dict(include_usage=True, continuous_usage_stats=True),
    )


def peaks(samples):
    return dict(
        kv=max((i["kv_cache_usage_perc"] for i in samples), default=0),
        waiting=max((i["num_requests_waiting"] for i in samples), default=0),
        preemptions=samples[-1]["num_preemptions_total"]
        - samples[0]["num_preemptions_total"]
        if samples
        else 0,
    )


def calibrate(folder, cfg, phase):
    a = cfg["adaptive"]
    if phase not in ("kv", "load"):
        raise ValueError("未知校准场景")
    cap = a[phase + "_max_workers"]
    if (
        not 1 <= cap <= a["client_limit"]
        or cap
        + (
            cfg.get("probe_sessions", 0)
            if phase == "kv"
            else cfg.get("resilience", {}).get("max_inflight", 0)
        )
        > a["client_limit"]
        or not 0 < a["kv_threshold"] <= 1
    ):
        raise ValueError("非法并发或压力上限")
    meter = Meter(folder / "calibration", cfg)
    decisions = []
    for n in range(1, cap + 1):
        protect(cfg, folder)
        with watch(meter.folder, cfg) as samples, ThreadPoolExecutor(n) as pool:
            jobs = [
                pool.submit(meter.send, payload(cfg, j, n, phase), f"cal-{n}-{j}", "bg")
                for j in range(n)
            ]
            sent = [f.result() for f in jobs]
        if not all(ok(x) for x in sent):
            raise ValueError("校准负载失败，停止升级")
        peak = peaks(samples)
        reached = (
            peak["kv"] >= a["kv_threshold"] if phase == "kv" else peak["waiting"] > 0
        )
        decisions.append(dict(workers=n, **peak, reached=reached))
        save(folder / "calibration.json", decisions)
        if reached:
            break
    protect(cfg, folder)
    return n


def competition(samples, plans, records, threshold):
    bg = [r for r in records if r.get("role") == "bg" and ok(r)]
    proof = []
    for plan in plans:
        r = plan.get("first")
        if not r:
            proof.append(dict(verified=False))
            continue
        group = [
            s
            for s in samples
            if r["send"] <= s["at"] <= r["end"]
            and any(b["send"] <= s["at"] <= b["end"] for b in bg)
        ]
        peak = peaks(group)
        above = sum(i["kv_cache_usage_perc"] >= threshold for i in group)
        proof.append(
            dict(
                **peak,
                samples=len(group),
                high_samples=above,
                verified=above >= 2,
            )
        )
    return dict(
        memory_competition=bool(proof) and all(x["verified"] for x in proof),
        threshold=threshold,
        by_probe=proof,
    )


def verify_windows(folder, result, samples, start, policy):
    width = policy["window_s"]
    group = [s for s in samples if start + width <= s["at"] < start + 2 * width]
    queued = sum(s["num_requests_waiting"] > 0 for s in group)
    pressure = result["RES-1"]
    windows = pressure["windows"]
    overloaded = (
        queued >= 2 and not windows[1]["meet"] and pressure["value"] is not None
    )
    save(
        folder / "overload.json",
        dict(**peaks(group), queued_samples=queued, overloaded=overloaded),
    )
    if not overloaded:
        metric = result["RES-2"]
        metric.update(
            observed=metric["value"],
            value=None,
            missing="未同时观测到持续排队与前景失标",
        )
    return result
