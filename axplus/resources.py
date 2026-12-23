"""Import settlement rows and allocation receipts without converting estimates to bills."""

from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from .common import load, save
from .metrics import gpu_hours, number


def settlement(trials, receipt):
    ids = {x["trial"] for x in trials if not x.get("infra_excluded")}
    if len(ids) != sum(not t.get("infra_excluded") for t in trials):
        raise ValueError("重复试次")
    if (
        receipt.get("currency") != "CNY"
        or receipt.get("kind") != "paid"
        or receipt.get("verified") is not True
        or not receipt.get("source")
    ):
        raise ValueError("需要已对账的人民币实付凭证")
    totals = defaultdict(Decimal)
    seen = set()
    for x in receipt["lines"]:
        if (
            x["trial"] not in ids
            or not x["id"]
            or x["id"] in seen
            or not number(x["amount"])
            or not x.get("category")
        ):
            raise ValueError("账单重复、缺类别、未归属或金额无效")
        seen.add(x["id"])
        totals[x["trial"]] += Decimal(str(x["amount"]))
    if set(totals) != ids:
        raise ValueError("实付明细未覆盖全部尝试，零费用需显式列出")
    return {key: float(total) for key, total in totals.items()}


def allocate(trials, receipt):
    if not trials or not receipt.get("source") or receipt.get("verified") is not True:
        raise ValueError("无核验过的分配凭证")
    left, right = receipt["window"]
    if not number(left) or not number(right) or left >= right:
        raise ValueError("分配窗口无效")
    if set(receipt["trials"]) != {x["trial"] for x in trials}:
        raise ValueError("试次与租约不符")
    leases = receipt["leases"]
    if not gpu_hours(leases) or any(
        not x["gpu"] or not x["lease_id"] or x["start"] < left or x["end"] > right
        for x in leases
    ):
        raise ValueError("租约重叠超配或超出有效窗口")
    spans = sorted((s["start"], s["end"]) for s in leases)
    for x in trials:
        end = x["issued_unix"]
        if not left <= end <= x["available_unix"] <= right:
            raise ValueError("计量窗口未包含交付")
        for a, b in spans:
            if a <= end:
                end = max(b, end)
        if end < x["available_unix"]:
            raise ValueError("计量区间缺失")
    return leases


def account_files(spec, trials, folder):
    evidence = {"bills": {}, "leases": [], "issues": {}}
    for key, func in (("bills", settlement), ("leases", allocate)):
        if not spec.get(key):
            evidence["issues"][key] = "未提供"
            continue
        try:
            record = load(Path(spec[key]))
            save(folder / (key + ".json"), record)
            evidence[key] = func(trials, record)
        except (ValueError, TypeError, KeyError, OSError) as e:
            evidence["issues"][key] = str(e)
    if "scenario_cny_per_gpu_hour" in spec and evidence["leases"]:
        rate = spec["scenario_cny_per_gpu_hour"]
        if not number(rate):
            raise ValueError("情景单价无效")
        accepted = sum(
            t.get("accepted") is True for t in trials if not t.get("infra_excluded")
        )
        total = rate * gpu_hours(evidence["leases"])
        save(
            folder / "estimate.json",
            dict(
                kind="sensitivity_only",
                scope="batch_gpu_only",
                rate=rate,
                total_cny=total,
                accepted=accepted,
                per_accepted=total / accepted if accepted else None,
            ),
        )
    return evidence
