"""Read-only diagnostics are selected from observations. Never retry live writes."""

from .common import append, load, rows, save

ADVICE = {
    "AG-1": "检查 quality.json 的契约、计量、轨迹和评分表",
    "A02": "补充 grader.native_pass 和按时可取判定",
    "A03": "核对每个 trial 的实付金额，包括失败和重试",
    "AG-3": "核验混合负载卡号、份额和租约区间",
    "INF-1": "匹配计划、发送、终态 ID，检查断流及最终用量",
    "INF-2": "检查首个有效正文、推理或工具参数增量",
    "INF-7": "检查有效首末块累计 token 或逐块 token_ids/logprobs",
    "INF-6": "复核联合时限、终态和排空时间",
    "KV-2": "检查配对覆盖、清理预热、关组真实命中量及配置凭据",
    "KV-4": "核实首次恢复标记和实际等待结束时刻",
    "E3.4": "检查首次回答、最新版本与跨会话混用",
    "RES-1": "核对背景实发和基准前景窗口是否有效",
    "RES-2": "检查撤压后连续完整窗口的达标记录",
    "AG-4": "核对健康对照、工具或上下文故障生效和最终状态",
    "AG-5": "核对中断前提交凭证、实际续跑和外部副作用键",
}


def investigate(root, name, observation, tool):
    evidence = root / name / "evidence"
    gaps = observation.get("missing", tool.metrics)
    actions = {k: ADVICE[k] for k in gaps}
    detail = {}
    if evidence.is_dir():
        for label in ("", "on", "off"):
            base = evidence / label
            if not (base / "sent.jsonl").is_file():
                continue
            sent = rows(base / "sent.jsonl")
            end = rows(base / "terminal.jsonl") if (base / "terminal.jsonl").is_file() else []
            missing = set(r["id"] for r in sent) - set(r["id"] for r in end)
            detail[label or "stream"] = dict(
                sent=len(sent),
                terminal=len(end),
                lost=sorted(missing),
                no_done=[r["id"] for r in end if not r.get("done")],
                no_counts=[
                    r["id"]
                    for r in end
                    if r.get("chunks", 0) > 1 and None in (r.get("first_tokens"), r.get("last_tokens"))
                ],
            )
        if "AG-1" in gaps or "A02" in gaps:
            audits = []
            for f in evidence.glob("trial-*/quality.json"):
                q = load(f)
                audits.append(
                    dict(
                        id=f.parent.name,
                        contract=q["contract"]["problems"],
                        accounting=q["accounting"]["problems"],
                        verdict=q["audit"]["verdict"],
                        score=q["grade"].get("quality_score"),
                        native=q["grade"].get("native_pass"),
                    )
                )
            detail["artifacts"] = audits
    return dict(reason=observation.get("reason"), checks=actions, evidence=detail)


def diagnostics(root, plan, issues):
    results = {}
    for name, obs in issues.items():
        if obs["state"] == "pending":
            continue
        path = root / name / "diagnosis.json"
        if not path.is_file():
            try:
                result = investigate(root, name, obs, plan[name])
            except (KeyError, OSError, ValueError) as e:
                result = dict(unreadable=str(e))
            save(path, result)
            append(root / "events.jsonl", dict(tool="diagnose", trigger=name, state="complete"))
        results[name] = str(path.relative_to(root))
    return results
