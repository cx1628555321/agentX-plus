"""Offline cross-check of completed 3090 practice runs. Keeps variants separate."""

import argparse
import json
from collections import Counter
from pathlib import Path

from axplus import metrics as m
from axplus.common import digest, load, rows, save
from axplus.telemetry import competition, peaks
from axplus.trial import delivery_hashes
from tools.bookbridge.summarize import check, concurrency_run
from tools.bookbridge.verify import review
from tools.lab.judge import office, translation


def wire(path):
    sent = rows(path / "sent.jsonl")
    replies = rows(path / "terminal.jsonl")
    ids = {r["id"]: r for r in replies}
    check(len(sent) == len(ids) == len(replies) == len({r["id"] for r in sent}), path)
    check(all(r.items() <= ids[r["id"]].items() for r in sent), path)
    return [ids[r["id"]] for r in sent]


def trial_evidence(path, trials, fault):
    summaries = []
    for t in trials:
        d = path / Path(t["folder"]).name
        task = load(d / "task.json")
        quality = load(d / "quality.json")
        delivery = load(d / "delivery.json")
        files = delivery_hashes(d / "out", task)
        check(
            delivery["verified"]
            and files
            == delivery["hashes"]
            == {r["path"]: r["sha256"] for r in t["artifact_hashes"]},
            d,
        )
        check(
            t["elapsed_s"] == delivery["first_seen"]
            and t["trial"] == load(d / "trial.json")["trial"],
            d,
        )
        item = dict(task=task, out=str(d / "out"), trial=t["trial"])
        if task["grading"]["kind"] == "rubric":
            check(translation(item) == quality["grade"], d)
        elif "source_read" in {c["id"] for c in t["criteria"]}:
            check(office(item) == quality["grade"], d)
        if fault:
            state = review(dict(t, folder=str(d)))
            check(
                state == load(d / "state.json") and state["state_ok"] == t["state_ok"],
                d,
            )
        summaries.append(
            dict(
                task=t["task"],
                qualified=t["qualified"],
                accepted=t["accepted"],
                elapsed_s=t["elapsed_s"],
                audit=t["verdict"],
                state=t.get("state_ok"),
                retained=t.get("retained"),
                failures=[i["id"] for i in t["criteria"] if i.get("passed") is False],
            )
        )
    return summaries


def audit_case(root):
    cfg = load(root / "settings.json")
    memory = load(root / "memory.json")["observations"]
    report = {}
    for name, record in memory.items():
        t = root / name
        if record["state"] not in ("complete", "partial"):
            report.setdefault("unverified", {})[name] = record
            continue
        obj = load(t / "result.json")
        check(digest(obj) == record["sha256"], t)
        metrics = obj.get("metrics", {})
        d = t / "evidence"
        if name in ("answer", "cost") or name.startswith("fault-"):
            if name == "cost":
                trials = load(root / "answer/result.json")["trials"]
                check(metrics == m.tasks(trials, load(d / "accounting.json")), t)
                preview = root / "answer/evidence/card-time-scenario.json"
                if preview.exists():
                    receipt = load(preview.parent / "allocation.json")
                    check(receipt["observed_consistent"] and not receipt["verified"], t)
                    check(
                        m.tasks(trials, receipt)["mixed"]["AG-3"]["value"]
                        == load(preview)["value"],
                        t,
                    )
                    report["card_time_scenario"] = load(preview)
            else:
                trials = obj["trials"]
                fault = name.startswith("fault-")
                report[name] = trial_evidence(d, trials, fault)
                if fault:
                    control = load(root / "answer/result.json")["trials"]
                    check(
                        all(
                            any(
                                h["trial"] == r["control_trial"]
                                and h["qualified"] == r["control"]
                                and h["task"] == r["task"]
                                for h in control
                            )
                            for r in trials
                        ),
                        t,
                    )
                    check(metrics == m.faults(name[6:], trials), t)
                else:
                    check(metrics == m.tasks(trials, {}), t)
        elif name.startswith(("agentx-", "timed-")):
            src = load(root / "reference/result.json")["traces"]
            expected = Counter(digest(i["body"]) for trace in src for i in trace)
            if name.startswith("agentx-"):
                data, _ = concurrency_run(t, expected, cfg["slo"])
            else:
                data = wire(d)
                check(Counter(r["hash"] for r in data) == expected, t)
                check(
                    m.inference([r["id"] for r in data], data, cfg["slo"]) == metrics, t
                )
            if (d / "lengths.json").exists():
                check(
                    m.length_groups(data, cfg["length_buckets"])
                    == load(d / "lengths.json"),
                    d,
                )
        elif name == "cache":
            off, on = [load(d / (mode + ".json")) for mode in ("off", "on")]
            check(
                off["effective"] == "off"
                and on["effective"] == "on"
                and load(d / "restore.json")["restored"],
                d,
            )
            check(
                all(
                    off[k] == on[k]
                    for k in ("hardware", "version", "config_excluding_cache")
                ),
                d,
            )
            check(
                m.cache(wire(d / "off"), wire(d / "on"), True, cfg["min_pairs"])
                == metrics,
                d,
            )
        elif name == "pressure":
            schedule = load(d / "windows.json")
            result = m.resilience(
                wire(d), schedule["start"], schedule["policy"], cfg["slo"]
            )
            proof = load(d / "overload.json")
            samples = [s for s in rows(d / "vllm.jsonl") if "error" not in s]
            w = schedule["policy"]["window_s"]
            samples = [
                s
                for s in samples
                if schedule["start"] + w <= s["at"] < schedule["start"] + 2 * w
            ]
            queued = sum(s["num_requests_waiting"] > 0 for s in samples)
            expected = (
                queued >= 2
                and not result["RES-1"]["windows"][1]["meet"]
                and result["RES-1"]["value"] is not None
            )
            check(
                proof
                == dict(**peaks(samples), queued_samples=queued, overloaded=expected),
                d,
            )
            report["overload"] = proof
            if not proof["overloaded"]:
                check(metrics["RES-2"]["value"] is None, t)
                result.pop("RES-2")
            check(all(metrics[k] == r for k, r in result.items()), t)
        elif name.startswith("probe-"):
            plans = load(d / "plans.json")
            data = wire(d)
            for plan in plans:
                first = plan["first"]
                if first and m.ok(first):
                    check(
                        any(
                            r["id"] == first["id"] and r["send"] == first["send"]
                            for r in data
                        ),
                        d,
                    )
                    try:
                        valid = json.loads(first["text"]) == plan["expected"]
                    except ValueError:
                        valid = False
                    check(valid == plan["assertions"], d)
            verified = True
            if (d / "pressure.json").exists():
                samples = [s for s in rows(d / "vllm.jsonl") if "error" not in s]
                proof = competition(
                    samples, plans, data, cfg["adaptive"]["kv_threshold"]
                )
                verified = proof["memory_competition"]
                check(verified == load(d / "pressure.json")["memory_competition"], t)
                report[name + "_pressure"] = dict(**peaks(samples), **proof)
            if verified:
                check(m.restoration(plans) == metrics, t)
            else:
                check(all(x["value"] is None for x in metrics.values()), t)
        if metrics:
            report[name + "_metrics"] = metrics
    return report


def audit(root):
    return {
        case.name: audit_case(case)
        for case in sorted((root / "results").iterdir())
        if (case / "end.json").exists()
    }


def coverage(cases):
    from axplus.agent import walk

    index = {key: {"measured": [], "missing": []} for key in m.IDS}
    gaps = {}
    for case, data in cases.items():
        if data.get("unverified"):
            gaps[case] = data["unverified"]
        for name, value in data.items():
            if not name.endswith("_metrics"):
                continue
            scenario = name.removesuffix("_metrics")
            for key, row in walk(value):
                if (key in ("AG-3", "A03")) != (scenario == "cost"):
                    continue
                group = "missing" if row["value"] is None else "measured"
                ref = f"{case}/{scenario}"
                if ref not in index[key][group]:
                    index[key][group].append(ref)
    return dict(
        scope="practice_only",
        measured=[k for k, v in index.items() if v["measured"]],
        unavailable=[k for k, v in index.items() if not v["measured"]],
        scenarios=index,
        interruptions=gaps,
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("run", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--coverage", type=Path)
    p.add_argument("--html", type=Path, help="输出第二轮 3090 实验的单文件报告")
    args = p.parse_args()
    cases = audit(args.run)
    save(args.output, cases)
    if args.coverage:
        save(args.coverage, coverage(cases))
    if args.html:
        from tools.lab.report import render_lab

        render_lab(args.run, cases, coverage(cases), args.html)
