"""Pure GAAC A v0.2 aggregations. Every number has its own denominator."""

from collections import defaultdict
from math import isfinite

IDS = (
    "AG-1",
    "A02",
    "A03",
    "AG-3",
    "INF-1",
    "INF-2",
    "INF-7",
    "INF-6",
    "KV-2",
    "KV-4",
    "E3.4",
    "RES-1",
    "RES-2",
    "AG-4",
    "AG-5",
)


def number(x):
    return type(x) in (int, float) and isfinite(x) and x >= 0


def rate(a, b):
    return 100 * a / b if b else None


def pct(xs, p):
    if not xs or not all(map(number, xs)):
        return None
    xs = sorted(xs)
    i = (len(xs) - 1) * p / 100
    j = int(i)
    return xs[j] + (i - j) * (xs[min(j + 1, len(xs) - 1)] - xs[j])


def metric(value, unit, n, why="", **evidence):
    return dict(
        value=value,
        unit=unit,
        n=n,
        missing=(why or "无有效分母") if value is None else None,
        **evidence,
    )


def ok(row):
    return (
        row.get("status") == "ok"
        and row.get("done") is True
        and type(row.get("output_tokens")) is int
        and row["output_tokens"] > 0
        and row["output_tokens"] == row.get("fixed_output", row["output_tokens"])
        and row.get("finish") in ("stop", "tool_calls", "length", "function_call")
        and number(row.get("ttft_ms"))
    )


def good(row, slo):
    return (
        ok(row)
        and number(row.get("e2e_ms"))
        and row["ttft_ms"] <= slo["ttft_ms"]
        and row["e2e_ms"] <= slo["e2e_ms"]
    )


def tpot(row):
    a, b = row.get("first_tokens"), row.get("last_tokens")
    t, u = row.get("ttft_ms"), row.get("last_ms")
    if (
        ok(row)
        and type(a) is int
        and type(b) is int
        and 0 < a < b
        and number(u)
        and u >= t
        and row.get("chunks", 0) >= 2
    ):
        return (u - t) / (b - a)


def inference(sent, records, slo):
    ids = [r["id"] for r in records]
    if len(set(ids)) != len(ids) or sorted(ids) != sorted(sent):
        raise ValueError("发送与终态台账不一致")
    success = [x for x in records if ok(x)]
    n = len(success)
    tt = [x["ttft_ms"] for x in success]
    tp = [tpot(x) for x in success if x.get("chunks") != 1]
    exact = [x for x in tp if x is not None]
    secs = (max(x["end"] for x in records) - min(x["send"] for x in records)) if records else 0
    count = (
        sum(good(x, slo) for x in success)
        if slo and all(number(x.get("e2e_ms")) for x in success)
        else None
    )
    return {
        "INF-1": metric(rate(n, len(sent)), "%", len(sent), success=n),
        "INF-2": metric(pct(tt, 95), "ms", n, p50=pct(tt, 50), p95=pct(tt, 95)),
        "INF-7": metric(
            pct(tp, 90),
            "ms/token",
            len(exact),
            "缺首末精确计数或无多块样本",
            p50=pct(tp, 50),
            p90=pct(tp, 90),
            single=n - len(tp),
            unmeasured=len(tp) - len(exact),
        ),
        "INF-6": metric(
            count / secs if count is not None and secs > 0 else None,
            "req/s",
            len(sent),
            "缺时限、完整处理耗时或窗口",
            joint=count,
            seconds=secs,
            slo=slo,
        ),
    }


def length_groups(records, limits):
    if (
        not limits
        or any(type(n) is not int or n < 1 for n in limits)
        or sorted(set(limits)) != limits
    ):
        raise ValueError("需提供升序输入 Token 分档")
    groups = defaultdict(list)
    for r in records:
        n = r.get("input_tokens")
        key = (
            "unknown"
            if type(n) is not int or n < 1
            else next((f"to_{k}" for k in limits if n <= k), f"above_{limits[-1]}")
        )
        groups[key].append(r)
    result = {}
    for group, items in groups.items():
        passed = [r for r in items if ok(r)]
        tt = [r["ttft_ms"] for r in passed]
        tp = [tpot(r) for r in passed if r.get("chunks") != 1]
        result[group] = dict(
            sent=len(items),
            success=len(passed),
            ttft_p50=pct(tt, 50),
            ttft_p95=pct(tt, 95),
            tpot_p50=pct(tp, 50),
            tpot_p90=pct(tp, 90),
            e2e_p95=pct([r.get("e2e_ms") for r in passed], 95),
        )
    return dict(upper_inclusive=limits, groups=result)


def cache(off, on, verified, minimum=1):
    def index(rows):
        return {r["key"]: r for r in rows}

    a, b = index(off), index(on)
    matched = (
        verified
        and len(a) == len(off) == len(on) == len(b)
        and a.keys() == b.keys()
        and all(a[k]["hash"] == b[k]["hash"] for k in a)
    )
    pairs = [k for k in a if k in b and ok(a[k]) and ok(b[k])]
    hits = all(a[k].get("cached") == 0 and number(b[k].get("cached")) for k in pairs)
    x, y = [pct([src[k]["ttft_ms"] for k in pairs], 90) for src in (a, b)]
    value = rate(x - y, x) if matched and hits and x and len(pairs) >= minimum else None
    return {
        "KV-2": metric(
            value,
            "%",
            len(pairs),
            "开关生效、命中计量、配对条件或样本不足",
            off_p90=x,
            on_p90=y,
            planned=len(off),
            verified=bool(matched and hits),
        )
    }


def restoration(plans):
    first = [p.get("first") for p in plans]
    times = [r["ttft_ms"] for r in first if r and ok(r)]
    valid = sum(
        bool(
            r
            and ok(r)
            and number(r.get("e2e_ms"))
            and r["e2e_ms"] <= p["limit_ms"]
            and p.get("assertions") is True
        )
        for p, r in zip(plans, first)
    )
    return {
        "KV-4": metric(
            pct(times, 90), "ms", len(times), p50=pct(times, 50), p90=pct(times, 90), planned=len(plans)
        ),
        "E3.4": metric(rate(valid, len(plans)), "%", len(plans), correct=valid, successful=len(times)),
    }


def resilience(records, start, policy, slo):
    # The caller keeps the dispatch schedule unchanged until all recovery windows finish.
    width = policy["window_s"]
    k = policy["k"]
    bins = []
    for i in range(2 + policy["observe"]):
        lo = start + i * width
        group = [r for r in records if r["role"] == "fg" and lo <= r["send"] < start + (i + 1) * width]
        passed = [r for r in group if ok(r)]
        p95 = pct([r["ttft_ms"] for r in passed], 95)
        valid = bool(slo and group and all(number(r.get("e2e_ms")) for r in passed))
        g = sum(good(r, slo) for r in passed) / width if valid else None
        success = rate(len(passed), len(group))
        meet = (
            valid
            and g >= policy["min_rps"]
            and success >= policy["success_pct"]
            and p95 is not None
            and p95 <= policy["p95_ms"]
        )
        bins.append(dict(n=len(group), goodput=g, success=success, p95_ms=p95, meet=meet))
    pressure = sum(
        r["role"] == "bg" and start + width <= r["send"] < start + 2 * width for r in records
    )
    base, peak, *post = bins
    valid = (
        base["meet"]
        and base["goodput"] > 0
        and pressure >= policy["min_bg"]
        and peak["goodput"] is not None
    )
    recovery = next(
        (i * width for i in range(len(post) - k + 1) if all(x["meet"] for x in post[i : i + k])), None
    )
    return {
        "RES-1": metric(
            rate(peak["goodput"], base["goodput"]) if valid else None,
            "%",
            peak["n"],
            "基线、施压或时序证据不足",
            background=pressure,
            windows=bins,
        ),
        "RES-2": metric(
            recovery if valid else None,
            "s",
            len(post),
            "基线或施压未验证" if not valid else "观察期未连续达标",
            k=k,
        ),
    }


def gpu_hours(leases):
    # Sweep allocation changes, counting a repeated identical lease just once.
    events = defaultdict(lambda: defaultdict(float))
    seen = {}
    for x in leases:
        key = (x["gpu"], x["lease_id"])
        if key in seen:
            if x != seen[key]:
                return None
            continue
        seen[key] = x
        a, b, f = x["start"], x["end"], x["share"]
        if not all(map(number, (a, b, f))) or a >= b or not 0 < f <= 1:
            return None
        events[x["gpu"]][a] += f
        events[x["gpu"]][b] -= f
    total = 0
    for times in events.values():
        last = active = 0
        for t in sorted(times):
            total += (t - last) * active
            active += times[t]
            if active > 1 + 1e-9:
                return None
            last = t
    return total / 3600 or None


def tasks(trials, resources):
    counted = [r for r in trials if not r.get("infra_excluded")]
    ids = [(x["track"], x["task"], x["round"]) for x in counted]
    if len(set(ids)) != len(ids):
        raise ValueError("同题同轮重复")
    groups = defaultdict(list)
    for x in counted:
        groups[x["track"], x["task"]].append(x)
    out = {}
    bills = resources.get("bills", {})
    for (track, name), group in groups.items():
        n = len(group)
        known = all(type(x.get("qualified")) is bool for x in group)
        accepted = all(type(x.get("accepted")) is bool for x in group)
        a = sum(x.get("accepted") is True for x in group)
        times = [x["elapsed_s"] if x.get("accepted") else x["budget_s"] for x in group]
        costs = [bills.get(x["trial"]) for x in group]
        out[track + "/" + name] = {
            "AG-1": metric(
                rate(sum(x["qualified"] for x in group), n) if known else None,
                "%",
                n,
                "待核任务合格判定",
            ),
            "A02": metric(
                sum(times) / n if accepted and all(map(number, times)) else None,
                "s",
                n,
                "缺接受判定或时间",
            ),
            "A03": metric(
                sum(costs) / a if a and accepted and all(map(number, costs)) else None,
                "元/任务",
                n,
                "无接受记录或缺逐次实付账单",
                accepted=a,
            ),
        }
    for track in sorted({r["track"] for r in counted}):
        g = [x["qualified"] for x in counted if x["track"] == track]
        out[track] = {
            "AG-1": metric(rate(sum(g), len(g)) if None not in g else None, "%", len(g), "缺独立判定")
        }
    hours = gpu_hours(resources.get("leases", []))
    valid = (
        hours
        and len({x["track"] for x in counted}) >= 2
        and all(type(x.get("qualified")) is bool for x in counted)
    )
    out["mixed"] = {
        "AG-3": metric(
            sum(x["qualified"] for x in counted) / hours if valid else None,
            "任务/(GPU·h)",
            len(counted),
            "缺混合负载、合格判定或租约",
            gpu_hours=hours,
        )
    }
    return out


def faults(kind, records):
    effective = [r for r in records if r["injected"] and r["control"]]
    passed = sum(
        r["qualified"] is True
        and r["elapsed_s"] <= r["budget_s"]
        and r["state_ok"] is True
        and len(r["writes"]) == len(set(r["writes"]))
        and (
            kind != "interrupt"
            or (r["resumed"] and r["checkpoint"] and set(r["checkpoint"]) <= set(r["retained"]))
        )
        for r in effective
    )
    key = "AG-5" if kind == "interrupt" else "AG-4"
    known = all(r.get("state_ok") is not None and r.get("qualified") is not None for r in effective)
    return {
        key: metric(
            rate(passed, len(effective)) if known else None,
            "%",
            len(effective),
            "缺有效注入、对照或独立状态核验",
            planned=len(records),
            planned_pct=rate(passed, len(records)) if known else None,
        )
    }
