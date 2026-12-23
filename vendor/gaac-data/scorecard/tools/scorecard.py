#!/usr/bin/env python3
"""GAAC 单队得分卡与横向帕累托前沿图（vNext P12 / P22 / P23）。

只用标准库（Python 3.9+），图直接写 SVG。

  python3 scorecard/tools/scorecard.py card   --run RUN.json [--config CFG.json] --out DIR
  python3 scorecard/tools/scorecard.py pareto --cards DIR1/scorecard.json DIR2/scorecard.json ... --out DIR

card：读一次评测的输入清单（RUN.json，格式见 scorecard/README.md 第 2 节），产出
  scorecard.json（机器可读）、scorecard.md（表格）、scorecard.svg（一页卡片）、
  points.json（帕累托用的测点）。
pareto：读一张或多张 scorecard.json，产出 pareto_dollar.svg（每美元总 token）、
  pareto_gpuh.svg（每 GPU 小时总 token）与 pareto.md。
"""
import argparse
import glob
import html
import json
import math
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(HERE, "..", "config", "scorecard-0.json")

TRACK_NAMES = {"ppt": "PPT-Bench", "finance": "FA-Bench（财报）", "deep-research": "DR-Bench（深研）"}
TRACK_ORDER = ["ppt", "finance", "deep-research"]
CARD_TRACK_ORDER = ["finance", "deep-research", "ppt"]
CARD_TRACK_LABELS = {"finance": "财报分析", "deep-research": "深度研究", "ppt": "PPT 制作"}
VERDICT_LABELS = {
    "valid": ("正常完成", "#16A34A", "#15803D"),
    "lucky": ("过程存疑", "#D97706", "#B45309"),
    "incomplete": ("未完整完成", "#D97706", "#B45309"),
    "truncated": ("输出截断", "#EA580C", "#C2410C"),
    "loop": ("陷入死循环", "#DC2626", "#B91C1C"),
    "env_broken": ("环境报错", "#DC2626", "#B91C1C"),
}
SCENARIO_LABELS = {
    "prefix": "前缀复用",
    "long": "长对话",
    "long256": "超长上下文",
    "short": "短对话",
    "decode": "长生成",
    "compile_test": "代码编译",
    "pause_resume": "暂停续跑",
    "ppt": "PPT 制作",
    "finance": "财报分析",
    "deep-research": "深度研究",
}
SERIES_LABELS = {
    "realload 缓存开": "真实负载 · 缓存开",
    "realload 缓存关": "真实负载 · 缓存关",
    "B0 合成 缓存开": "合成基准 · 缓存开",
    "B0 合成 缓存关": "合成基准 · 缓存关",
}
TIER_STATUS = {"超标": "good", "达标": "warning", "不达标": "critical", "无数据": "none"}
STATUS_HEX = {"good": "#16A34A", "warning": "#D97706", "serious": "#EA580C", "critical": "#DC2626", "none": "#94A3B8"}
STATUS_ICON = {"good": "✓", "warning": "●", "serious": "!", "critical": "✕", "none": "–"}
# 克制高对比编辑色板（无通用 AI 蓝紫）：深青、焦橙、石墨灰
SERIES_STYLE = [
    {"color": "#0F766E", "dash": "", "marker": "circle", "width": 3.2},
    {"color": "#EA580C", "dash": "8,5", "marker": "square", "width": 2.7},
    {"color": "#334155", "dash": "", "marker": "diamond", "width": 2.6},
]
BG_CANVAS, BG_CARD, BG_HERO, BG_SUBTLE = "#F5F5F2", "#FFFFFF", "#16181C", "#F8F8F5"
BORDER, BORDER_LIGHT, BORDER_HERO = "#E2E2DC", "#EFECE6", "#2B3038"
INK, INK2, INK3, GRID, AXIS, SURF = "#141619", "#5B626D", "#8B929E", "#ECECE7", "#C8C8C0", "#FFFFFF"
ACCENT_TEAL, ACCENT_HERO = "#0F766E", "#14B8A6"
FONT = "PingFang SC, Hiragino Sans GB, Noto Sans SC, Noto Sans CJK SC, Microsoft YaHei, sans-serif"


# ---------------------------------------------------------------- 通用

def load_json_or_jsonl(path):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    text = text.strip()
    if not text:
        return []
    if path.endswith(".jsonl"):
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    obj = json.loads(text)
    return obj if isinstance(obj, list) else [obj]


def expand(base, patterns):
    if isinstance(patterns, str):
        patterns = [patterns]
    out = []
    for p in patterns or []:
        p = os.path.expanduser(p)
        if not os.path.isabs(p):
            p = os.path.join(base, p)
        hits = sorted(glob.glob(p))
        if not hits:
            print(f"[警告] 没有匹配的文件：{p}", file=sys.stderr)
        out.extend(hits)
    return out


def pct(values, p):
    """线性插值分位数，索引 p×(n−1)，与 gaac-evals 指标口径一致。"""
    xs = sorted(v for v in values if v is not None)
    if not xs:
        return None
    k = p * (len(xs) - 1)
    lo, hi = math.floor(k), math.ceil(k)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def rnd(v, n=2):
    return None if v is None else round(v, n)


def fmt(v, n=1, unit=""):
    if v is None:
        return "—"
    if abs(v) >= 1e6:
        return f"{v / 1e6:.{n}f}M{unit}"
    if abs(v) >= 1e4:
        return f"{v / 1e3:.{n}f}K{unit}"
    return f"{v:.{n}f}{unit}"


# ---------------------------------------------------------------- 赛道结果

TRACK_ALIAS = {"pptx": "ppt", "ppt": "ppt", "finance": "finance", "deep-research": "deep-research"}


def track_of(task_id, fallback=None):
    for prefix, t in TRACK_ALIAS.items():
        if task_id and task_id.startswith(prefix + "-"):
            return t
    return TRACK_ALIAS.get(fallback, fallback)


def read_track_runs(files, track_hint, process_index):
    """读结果分。支持三种输入：
    gaac-foundation-row/0（结果+过程+负载一行）、gaac-foundation-result/0、
    赛道判分器原样的 score.json（gaac-score/0.x，取 aggregate_result.results[0]）。"""
    runs = []
    for path in files:
        for rec in load_json_or_jsonl(path):
            schema = rec.get("schema") or rec.get("schema_version") or ""
            if schema.startswith("gaac-foundation-row"):
                res, proc, wl = rec.get("result") or {}, rec.get("process") or {}, rec.get("workload") or {}
                verdict = ((proc.get("record") or {}).get("verdict")) if proc.get("status") == "scored" else None
                if verdict is None and rec.get("session_key") in process_index:
                    verdict = process_index[rec["session_key"]]
                runs.append({
                    "task_id": rec.get("task_id"), "run_id": rec.get("run_id"),
                    "track": track_of(rec.get("task_id"), rec.get("track_id") or track_hint),
                    "quality": res.get("quality_score"), "verdict": verdict,
                    "duration_s": (wl.get("metrics") or {}).get("duration_s"),
                    "tokens_in": (wl.get("metrics") or {}).get("in_total"),
                    "tokens_out": (wl.get("metrics") or {}).get("out_total"),
                    "model_ok": (wl.get("metrics") or {}).get("model_ok"),
                    "gates": rec.get("gates"),
                    "source": os.path.basename(path)})
            elif schema.startswith("gaac-foundation-result"):
                runs.append({
                    "task_id": rec.get("task_id"), "run_id": rec.get("run_id"),
                    "track": track_of(rec.get("task_id"), rec.get("track_id") or track_hint),
                    "quality": rec.get("quality_score"), "verdict": None, "duration_s": None,
                    "tokens_in": None, "tokens_out": None, "source": os.path.basename(path)})
            elif schema.startswith("gaac-") and "score" in schema:
                # 赛道判分器原样输出（gaac-score/0.1、gaac-pptx-score/0.1）。PPT 质量分满分 15，
                # 按各 criteria 的 max_value 之和折成 0–100；判分器给了 quality_pass 时以它为准。
                agg = ((rec.get("aggregate_result") or {}).get("results") or [{}])[0]
                q = agg.get("quality_score")
                full = sum(c.get("max_value") or 0 for c in agg.get("criteria") or [] if isinstance(c, dict))
                if q is not None and full and full != 100:
                    q = 100.0 * q / full
                runs.append({
                    "task_id": rec.get("task_id"), "run_id": rec.get("run_id") or os.path.basename(os.path.dirname(path)),
                    "track": track_of(rec.get("task_id"), rec.get("track_id") or track_hint),
                    "quality": q, "grader_pass": agg.get("quality_pass"), "verdict": None, "duration_s": None,
                    "tokens_in": None, "tokens_out": None, "source": os.path.basename(path)})
    return runs


def read_process_index(files):
    idx, counts = {}, {}
    for path in files:
        for rec in load_json_or_jsonl(path):
            if not str(rec.get("schema", "")).startswith("gaac-trace-quality"):
                continue
            idx[rec["session_key"]] = rec["verdict"]
            counts[rec["verdict"]] = counts.get(rec["verdict"], 0) + 1
    return idx, counts


def qualify(run, cfg):
    tcfg = cfg["tracks"].get(run["track"], {})
    line = tcfg.get("pass_score", cfg["default_pass_score"])
    gates = run.get("gates") or {}
    if gates.get("contract") is False or gates.get("accounting") is False:
        return False, "准入未过：" + "；".join(gates.get("reasons") or ["交付物契约或计量对账未通过"])
    if run["quality"] is None:
        return False, "无结果分"
    if "grader_pass" in run and run["grader_pass"] is None and tcfg.get("require_grader_pass"):
        return False, "判分器未给及格结论（待复核），不计合格"
    if run.get("grader_pass") is False:
        return False, f"判分器判不及格（结果分 {run['quality']:.1f}）"
    if run.get("grader_pass") is None and run["quality"] < line:
        return False, f"结果分 {run['quality']:.1f} < 及格线 {line}"
    if run["verdict"] is not None and run["verdict"] not in cfg["qualified_verdicts"]:
        return False, f"过程判定 {run['verdict']}"
    return True, "合格" if run["verdict"] else "合格（无过程分，未核过程）"


def tier_of(rate, mean_q, cfg):
    t = cfg["tiers"]
    if rate is None:
        return "无数据"
    if rate >= t["exceed_rate"] and (mean_q or 0) >= t["exceed_mean_quality"]:
        return "超标"
    if rate >= t["meet_rate"]:
        return "达标"
    return "不达标"


def summarize_tracks(runs, cfg):
    out = {}
    for t in TRACK_ORDER:
        rs = [r for r in runs if r["track"] == t]
        tasks = {}
        for r in rs:
            ok, why = qualify(r, cfg)
            r["qualified"], r["why"] = ok, why
            tasks.setdefault(r["task_id"], []).append(ok)
        n_q = sum(1 for r in rs if r["qualified"])
        qs = [r["quality"] for r in rs if r["quality"] is not None]
        rate = n_q / len(rs) if rs else None
        mean_q = sum(qs) / len(qs) if qs else None
        multi = [v for v in tasks.values() if len(v) >= 2]
        out[t] = {
            "name": TRACK_NAMES[t], "n_tasks": len(tasks), "n_runs": len(rs), "qualified_runs": n_q,
            "qualified_rate": rnd(rate, 4), "quality_mean": rnd(mean_q, 2),
            "tier": tier_of(rate, mean_q, cfg),
            "all_runs_qualified_share": rnd(sum(all(v) for v in multi) / len(multi), 4) if multi else None,
            "runs_per_task_max": max((len(v) for v in tasks.values()), default=0),
            "duration_s": rnd(sum(r["duration_s"] for r in rs if r["duration_s"]), 1) if rs else None,
            "unqualified": [{"task_id": r["task_id"], "run_id": r["run_id"], "why": r["why"]} for r in rs if not r["qualified"]],
        }
    return out


# ---------------------------------------------------------------- 推理与 KV

COUNTER_PAIRS = [  # (命中 token 计数器, 查询 token 计数器)
    ("vllm:prefix_cache_hits_total", "vllm:prefix_cache_queries_total"),
    ("vllm:prefix_cache_hits", "vllm:prefix_cache_queries"),
]


def read_prom(path):
    vals = {}
    if not path or not os.path.exists(path):
        return vals
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.startswith("#") or not line.strip():
                continue
            m = re.match(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+([-+0-9.eEnaNinf]+)", line)
            if m:
                try:
                    vals[m.group(1)] = vals.get(m.group(1), 0.0) + float(m.group(3))
                except ValueError:
                    pass
    return vals


def counter_delta(before, after):
    b, a = read_prom(before), read_prom(after)
    for hit, query in COUNTER_PAIRS:
        if hit in a and query in a and hit in b and query in b:
            return a[hit] - b[hit], a[query] - b[query]
    return None, None


def metric_files(d, group, conc, repeat):
    """realload（metrics/<组>_c<并发>_r<轮>_before.txt）与 B0（metrics_<组>_c<并发>_before.txt）两种命名。"""
    cands = []
    if repeat is not None:
        cands.append((os.path.join(d, "metrics", f"{group}_c{conc}_r{repeat}_before.txt"),
                      os.path.join(d, "metrics", f"{group}_c{conc}_r{repeat}_after.txt")))
    cands.append((os.path.join(d, f"metrics_{group}_c{conc}_before.txt"),
                  os.path.join(d, f"metrics_{group}_c{conc}_after.txt")))
    for b, a in cands:
        if os.path.exists(b) and os.path.exists(a):
            return b, a
    return None, None


def read_inference_source(src, base):
    """一个推理测量源：realload / B0 结果目录（summary.json + requests.jsonl），
    或无侵入网关日志（gateway，逐请求 JSONL，字段与 requests.jsonl 同名）。
    返回 {测点键: {requests:[...], window_s, kv_peak, hits, queries, inflight_ok}}。"""
    kind = src.get("kind", "realload")
    path = src["path"] if os.path.isabs(os.path.expanduser(src["path"])) else os.path.join(base, src["path"])
    path = os.path.expanduser(path)
    points = {}
    if kind == "gateway":
        reqs = []
        for f in sorted(glob.glob(path)):
            reqs.extend(load_json_or_jsonl(f))
        reqs = [r for r in reqs if r.get("kind", "model") == "model"]  # 计量网关 v1 另记搜索请求，不计入推理指标
        lo, hi = src.get("since_unix") or 0, src.get("until_unix") or float("inf")
        reqs = [r for r in reqs if lo <= (r.get("started_unix") or 0) <= hi]  # 网关日志按轮次时间窗切
        for r in reqs:
            key = (r.get("track") or "all", int(src.get("concurrency", 0)) or None)
            p = points.setdefault(key, {"requests": [], "window_s": 0.0, "kv_peak": None,
                                        "hits": None, "queries": None, "inflight_ok": None})
            p["requests"].append(r)
        for p in points.values():
            st = [r["started_unix"] for r in p["requests"] if r.get("started_unix") is not None]
            en = [r["started_unix"] + (r.get("e2e_s") or 0) for r in p["requests"] if r.get("started_unix") is not None]
            p["window_s"] = (max(en) - min(st)) if st else 0.0
        return points
    summary = load_json_or_jsonl(os.path.join(path, "summary.json"))
    reqs = load_json_or_jsonl(os.path.join(path, "requests.jsonl"))
    for row in summary:
        key = (row["group"], row["concurrency"])
        p = points.setdefault(key, {"requests": [], "window_s": 0.0, "kv_peak": None, "hits": None,
                                    "queries": None, "inflight_ok": True, "quality": None})
        p["window_s"] += row.get("window_s") or 0.0
        kv = row.get("kv_cache_usage_perc_peak")
        if kv is not None:
            p["kv_peak"] = max(p["kv_peak"] or 0.0, kv)
        if (row.get("peak_client_inflight") or 0) < row["concurrency"]:
            p["inflight_ok"] = False
        if row.get("quality_checked"):
            q = p["quality"] or [0, 0]
            p["quality"] = [q[0] + (row.get("passed") or 0), q[1] + (row.get("requests") or 0)]
        b, a = metric_files(path, row["group"], row["concurrency"], row.get("repeat"))
        h, qn = counter_delta(b, a)
        if h is not None:
            p["hits"] = (p["hits"] or 0.0) + h
            p["queries"] = (p["queries"] or 0.0) + qn
    for r in reqs:
        key = (r.get("group"), r.get("concurrency"))
        if key in points:
            points[key]["requests"].append(r)
    return points


def ptname(key):
    return f"{key[0]}/c{key[1]}" if key[1] else f"{key[0]}/实跑"


APPROX_TPOT_NOTE = "既有 tpot_s 可能包含流结束开销并假设首块仅含 1 个 Token，仅作近似诊断值"


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def exact_tpot_from_request(r):
    """计算单条成功请求的精确 INF-7 TPOT（秒/Token）。

    公式：(最后一个有效输出块到达时刻 − 首个有效输出块到达时刻) ÷ 首块后至末块实际新增输出 Token 数。
    缺可核验计数时返回 None（不可测），不以 SSE 块数或 (output_tokens - 1) 推算。
    """
    dt = None
    t_first, t_last = r.get("first_output_chunk_s"), r.get("last_output_chunk_s")
    if _is_num(t_first) and _is_num(t_last) and t_first >= 0 and t_last >= t_first:
        dt = float(t_last) - float(t_first)
    elif _is_num(r.get("decode_span_s")) and r["decode_span_s"] >= 0:
        dt = float(r["decode_span_s"])
    else:
        arr = r.get("chunk_arrivals_s")
        if isinstance(arr, list) and arr and all(_is_num(x) for x in arr) and arr[-1] >= arr[0]:
            dt = float(arr[-1]) - float(arr[0])

    out_total = r.get("output_tokens")
    out_total_ok = _is_int(out_total) and out_total >= 0

    first_tok = r.get("first_chunk_output_tokens")
    last_tok = r.get("last_chunk_output_tokens")
    if first_tok is not None or last_tok is not None:
        if not (_is_int(first_tok) and _is_int(last_tok) and first_tok >= 1 and last_tok >= first_tok):
            return None, "inconsistent_token_counts", None
        if out_total_ok and last_tok > out_total:
            return None, "inconsistent_token_counts", None
        delta = last_tok - first_tok
        if delta <= 0:
            return None, "insufficient_tokens", r.get("tpot_exact_source") or "chunk_usage"
        if dt is None:
            return None, "missing_chunk_timestamps", None
        return dt / delta, "exact", r.get("tpot_exact_source") or "chunk_usage"

    chunk_toks = r.get("chunk_output_tokens")
    if isinstance(chunk_toks, list) and chunk_toks:
        if not all(_is_int(c) and c >= 1 for c in chunk_toks):
            return None, "inconsistent_token_counts", None
        arr = r.get("chunk_arrivals_s")
        if isinstance(arr, list) and arr and len(arr) != len(chunk_toks):
            return None, "inconsistent_token_counts", None
        last_tok = sum(chunk_toks)
        if out_total_ok and last_tok > out_total:
            return None, "inconsistent_token_counts", None
        delta = last_tok - chunk_toks[0]
        if delta <= 0:
            return None, "insufficient_tokens", r.get("tpot_exact_source") or "logprobs"
        if dt is None:
            return None, "missing_chunk_timestamps", None
        return dt / delta, "exact", r.get("tpot_exact_source") or "logprobs"

    after_first = r.get("output_tokens_after_first_chunk")
    if after_first is not None:
        if not (_is_int(after_first) and after_first >= 0):
            return None, "inconsistent_token_counts", None
        if out_total_ok and after_first >= out_total and out_total > 0:
            return None, "inconsistent_token_counts", None
        if after_first == 0:
            return None, "insufficient_tokens", r.get("tpot_exact_source") or "verified_delta"
        if dt is None:
            return None, "missing_chunk_timestamps", None
        return dt / after_first, "exact", r.get("tpot_exact_source") or "verified_delta"

    if r.get("tpot_exact_quality") == "exact" and _is_num(r.get("tpot_exact_s")) and r["tpot_exact_s"] >= 0:
        return float(r["tpot_exact_s"]), "exact", r.get("tpot_exact_source") or "explicit_exact"

    return None, "missing_verifiable_token_counts", None


def summarize_inf7_tpot(ok_reqs):
    exact_ms = []
    reasons = set()
    sources = set()
    n_unmeasurable = 0
    n_insufficient = 0
    for r in ok_reqs:
        val_s, status, src = exact_tpot_from_request(r)
        if status == "exact" and val_s is not None:
            exact_ms.append(val_s * 1000.0)
            if src:
                sources.add(src)
        elif status == "insufficient_tokens":
            n_insufficient += 1
            reasons.add(status)
        else:
            n_unmeasurable += 1
            reasons.add(status)
    n_ok = len(ok_reqs)
    n_exact = len(exact_ms)
    if n_exact == 0:
        q_status = "unmeasurable"
    elif n_unmeasurable == 0:
        q_status = "exact"
    else:
        q_status = "partial"
    p50 = rnd(pct(exact_ms, 0.5), 3) if exact_ms else None
    p90 = rnd(pct(exact_ms, 0.9), 3) if exact_ms else None
    return {
        "p50_ms": p50,
        "p90_ms": p90,
        "quality": {
            "status": q_status,
            "measurable": n_exact > 0,
            "n_ok": n_ok,
            "n_exact": n_exact,
            "n_unmeasurable": n_unmeasurable,
            "n_insufficient_tokens": n_insufficient,
            "coverage": rnd(n_exact / n_ok, 4) if n_ok else None,
            "reasons": sorted(reasons),
            "sources": sorted(sources),
            "approx_tpot_s_note": APPROX_TPOT_NOTE,
        },
    }


def ag_c2_from_runs(runs):
    """AG-C2：每合格任务总 Token 消耗（计入范围内逻辑输入 + 输出 Token ÷ 合格任务数）。"""
    n_q = sum(1 for r in runs if r.get("qualified"))
    in_sum = 0
    out_sum = 0
    for r in runs:
        mok = r.get("model_ok")
        inp = r.get("tokens_in")
        out = r.get("tokens_out")
        if mok == 0 and inp is None and out is None:
            continue
        if not (_is_num(inp) and inp >= 0 and _is_num(out) and out >= 0):
            return {
                "tokens_per_qualified_task": None,
                "counted_input_tokens": None,
                "counted_output_tokens": None,
                "counted_total_tokens": None,
                "counted_qualified_runs": n_q,
                "counted_runs": len(runs),
                "status": "missing_usage",
            }
        in_sum += inp
        out_sum += out
    total_tok = in_sum + out_sum
    if n_q <= 0:
        return {
            "tokens_per_qualified_task": None,
            "counted_input_tokens": in_sum,
            "counted_output_tokens": out_sum,
            "counted_total_tokens": total_tok,
            "counted_qualified_runs": 0,
            "counted_runs": len(runs),
            "status": "no_qualified_tasks",
        }
    return {
        "tokens_per_qualified_task": rnd(total_tok / n_q, 4),
        "counted_input_tokens": in_sum,
        "counted_output_tokens": out_sum,
        "counted_total_tokens": total_tok,
        "counted_qualified_runs": n_q,
        "counted_runs": len(runs),
        "status": "ok",
    }


def point_metrics(p, gpus):
    reqs = p["requests"]
    ok = [r for r in reqs if r.get("status") == "ok"]
    out_tok = sum(r.get("output_tokens") or 0 for r in ok)
    in_tok = sum(r.get("input_tokens") or 0 for r in ok)
    cached = sum(r.get("cached_tokens") or 0 for r in ok)
    w = p["window_s"]
    ttft = [r["ttft_s"] * 1000 for r in ok if r.get("ttft_s") is not None]
    approx_tpot = [r["tpot_s"] * 1000 for r in ok if r.get("tpot_s") is not None]
    approx_p50 = rnd(pct(approx_tpot, 0.5), 3)
    approx_p90_raw = pct(approx_tpot, 0.9)
    approx_p90 = rnd(approx_p90_raw, 3)
    inf7 = summarize_inf7_tpot(ok)
    if inf7["p50_ms"] is not None:
        i03a_p50, i03a_p90 = inf7["p50_ms"], inf7["p90_ms"]
        i03a_basis = "exact"
        inter_p90 = rnd(1000.0 / inf7["p90_ms"], 2) if inf7["p90_ms"] else None
    else:
        i03a_p50, i03a_p90 = approx_p50, approx_p90
        i03a_basis = "approx_tpot_s" if approx_p50 is not None else None
        inter_p90 = rnd(1000.0 / approx_p90_raw, 2) if approx_p90_raw else None
    m = {
        "n_sent": len(reqs), "n_ok": len(ok), "window_s": rnd(w, 3), "gpus": gpus,
        "I01": rnd(100.0 * len(ok) / len(reqs), 2) if reqs else None,
        "I02_p50": rnd(pct(ttft, 0.5)), "I02_p90": rnd(pct(ttft, 0.9)),
        "INF7_p50": inf7["p50_ms"], "INF7_p90": inf7["p90_ms"],
        "INF7_quality": inf7["quality"],
        "I03a_p50": i03a_p50, "I03a_p90": i03a_p90,
        "I03a_basis": i03a_basis,
        "I03a_approx_p50": approx_p50, "I03a_approx_p90": approx_p90,
        "tpot_s_is_approx": True,
        "I04a": rnd(out_tok / w / gpus, 2) if w > 0 else None,
        "I04b": rnd((in_tok + out_tok) / w / gpus, 2) if w > 0 else None,
        "I05": rnd(100.0 * p["quality"][0] / p["quality"][1], 2) if p.get("quality") and p["quality"][1] else None,
        "K01a": rnd(100.0 * p["hits"] / p["queries"], 2) if p.get("queries") else None,
        "K01b": rnd(100.0 * cached / in_tok, 2) if in_tok else None,
        "K03": rnd(100.0 * p["kv_peak"], 2) if p.get("kv_peak") is not None else None,
        "interactivity_p90": inter_p90,
        "inflight_ok": p.get("inflight_ok"),
        "expected_pass": rnd(100.0 * sum(1 for r in reqs if r.get("pass")) / len(reqs), 2) if reqs and any("pass" in r for r in reqs) else None,
        "_ttft_ms": ttft,
    }
    return m


def pooled(points, gpus):
    merged = {"requests": [], "window_s": 0.0, "kv_peak": None, "hits": None, "queries": None, "quality": None}
    for p in points:
        merged["requests"].extend(p["requests"])
        merged["window_s"] += p["window_s"]
        if p.get("kv_peak") is not None:
            merged["kv_peak"] = max(merged["kv_peak"] or 0.0, p["kv_peak"])
        if p.get("queries"):
            merged["hits"] = (merged["hits"] or 0.0) + p["hits"]
            merged["queries"] = (merged["queries"] or 0.0) + p["queries"]
        if p.get("quality"):
            q = merged["quality"] or [0, 0]
            merged["quality"] = [q[0] + p["quality"][0], q[1] + p["quality"][1]]
    return point_metrics(merged, gpus)


def summarize_inference(run, base, cfg):
    usd = run.get("cost", {}).get("usd_per_gpu_hour") or cfg["cost"]["usd_per_gpu_hour"]
    sources = {s["name"]: s for s in run.get("inference", [])}
    raw = {n: read_inference_source(s, base) for n, s in sources.items()}
    configs, points_out = {}, []
    excl = set(cfg.get("headline_exclude_groups", []))
    for name, s in sources.items():
        gpus = s.get("gpus", 1)
        per_point = {}
        for key, p in sorted(raw[name].items(), key=lambda kv: (str(kv[0][0]), kv[0][1] or 0)):
            m = point_metrics(p, gpus)
            per_point[key] = m
            if key[0] in excl:
                continue
            if m["I04b"] is not None and m["interactivity_p90"] is not None:
                points_out.append({
                    "team": run["team"], "config": s.get("label", name), "scenario": key[0], "concurrency": key[1],
                    "cache": s.get("cache"), "interactivity_p90": m["interactivity_p90"],
                    "tokens_per_gpu_hour": rnd(m["I04b"] * 3600, 1),
                    "tokens_per_usd": rnd(m["I04b"] * 3600 / usd, 1), "I01": m["I01"],
                    "I02_p90": m["I02_p90"], "n_ok": m["n_ok"]})
        main_pts = {k: v for k, v in raw[name].items() if k[0] not in excl}
        head = pooled(list(main_pts.values()), gpus)
        head["n_points"] = len(main_pts)
        # K04：与 pair 指向的缓存关组按同测点配对，汇总 TTFT 后取 P90
        k04, k04_points = None, {}
        pair = s.get("pair")
        if pair and pair in raw and s.get("cache") == "on":
            on_all, off_all = [], []
            for key, m in per_point.items():
                if key in raw[pair] and key[0] not in excl:
                    off_m = point_metrics(raw[pair][key], gpus)
                    on90, off90 = pct(m["_ttft_ms"], 0.9), pct(off_m["_ttft_ms"], 0.9)
                    if on90 is not None and off90:
                        k04_points[ptname(key)] = rnd(100.0 * (off90 - on90) / off90, 2)
                    on_all += m["_ttft_ms"]
                    off_all += off_m["_ttft_ms"]
            on90, off90 = pct(on_all, 0.9), pct(off_all, 0.9)
            if on90 is not None and off90:
                k04 = rnd(100.0 * (off90 - on90) / off90, 2)
        head["K04"] = k04
        c8 = [m for (g, c), m in per_point.items() if c == 8 and g not in excl]
        head["I01_c8"] = rnd(100.0 * sum(m["n_ok"] for m in c8) / sum(m["n_sent"] for m in c8), 2) if c8 else None
        conc_pts = [m for (g, c), m in per_point.items() if m["I01"] is not None and g not in excl]
        head["concurrency_ok_share"] = rnd(sum(1 for m in conc_pts if m["I01"] >= cfg["gates"]["I01_min"] and m["inflight_ok"] is not False) / len(conc_pts), 4) if conc_pts else None
        head["tokens_per_gpu_hour"] = rnd(head["I04b"] * 3600, 1) if head["I04b"] else None
        head["tokens_per_usd"] = rnd(head["I04b"] * 3600 / usd, 1) if head["I04b"] else None
        head.pop("_ttft_ms", None)
        configs[name] = {
            "label": s.get("label", name), "kind": s.get("kind", "realload"), "cache": s.get("cache"),
            "gpus": gpus, "headline": head, "K04_points": k04_points,
            "points": {ptname(k): {kk: vv for kk, vv in v.items() if kk != "_ttft_ms"} for k, v in per_point.items()},
        }
    return configs, points_out, usd


# ---------------------------------------------------------------- 卡片

def build_card(run_path, cfg):
    base = os.path.dirname(os.path.abspath(run_path))
    run = json.load(open(run_path, encoding="utf-8"))
    proc_files = expand(base, run.get("trace_quality", []))
    proc_idx, verdict_counts = read_process_index(proc_files)
    runs = []
    for t, spec in (run.get("tracks") or {}).items():
        runs += read_track_runs(expand(base, spec.get("results", [])), t, proc_idx)
    tracks = summarize_tracks(runs, cfg)
    # 过程判定分布只统计本次评测涉及的会话（行里带的），没有时退回到给定过程分文件全集
    verdicts = {}
    for r in runs:
        if r["verdict"]:
            verdicts[r["verdict"]] = verdicts.get(r["verdict"], 0) + 1
    if not verdicts:
        verdicts = verdict_counts
    gpu = run.get("gpu", {})
    gcount = gpu.get("count", cfg["edgepod_gpus"])
    if gpu.get("hours") is not None:
        gpu_hours, basis = gpu["hours"], gpu.get("basis", "清单直接给出")
    else:
        secs = sum(r["duration_s"] for r in runs if r["duration_s"])
        gpu_hours = gcount * secs / 3600 if secs else None
        basis = gpu.get("basis", f"{gcount} 卡 × 各次运行墙钟时长之和")
    n_q = sum(1 for r in runs if r.get("qualified"))
    ag_c2 = ag_c2_from_runs(runs)
    configs, points, usd = summarize_inference(run, base, cfg)
    headline_name = run.get("headline_inference") or (next(iter(configs)) if configs else None)
    card = {
        "schema": "gaac-scorecard/0",
        "team": run["team"], "label": run.get("label", ""), "date": run.get("date"),
        "note": run.get("note"),
        "source_note": run.get("source_note"),
        "config_version": cfg["version"],
        "tracks": tracks,
        "core": {
            "qualified_runs": n_q, "total_runs": len(runs),
            "gpu_count": gcount, "gpu_hours": rnd(gpu_hours, 3), "gpu_hours_basis": basis,
            "qualified_per_gpu_hour": rnd(n_q / gpu_hours, 3) if gpu_hours else None,
            "usd_per_gpu_hour": usd, "usd_basis": run.get("cost", {}).get("basis") or cfg["cost"]["basis"],
            "qualified_per_usd": rnd(n_q / (gpu_hours * usd), 4) if gpu_hours else None,
            "tokens_per_qualified_task": ag_c2["tokens_per_qualified_task"],
            "ag_c2": ag_c2,
        },
        "trace_verdicts": verdicts,
        "inference_headline": headline_name,
        "inference": configs,
        "kv_hard_gates": run.get("kv_hard_gates") or {"wrong_hit": None, "cross_tenant_leak": None,
                                                        "note": "需注入用例实测，本次未测"},
    }
    return card, points


# ---------------------------------------------------------------- Markdown

def card_md(card, cfg):
    c = card["core"]
    L = [f"# 单队得分卡：{card['team']}", ""]
    if card.get("label"):
        L += [f"{card['label']}（{card.get('date') or ''}）", ""]
    if card.get("note"):
        L += [f"> {card['note']}", ""]
    L += ["## 第一行：三领域质量分档", "",
          "| 领域 | 档位 | 合格次数 / 运行次数 | 合格率 | 平均结果分 | 多次运行全合格占比 |", "|---|---|---:|---:|---:|---:|"]
    for t in TRACK_ORDER:
        s = card["tracks"][t]
        rate = "—" if s["qualified_rate"] is None else f"{100 * s['qualified_rate']:.1f}%"
        allq = "—" if s["all_runs_qualified_share"] is None else f"{100 * s['all_runs_qualified_share']:.0f}%"
        L.append(f"| {s['name']} | {s['tier']} | {s['qualified_runs']} / {s['n_runs']} | {rate} | {fmt(s['quality_mean'])} | {allq} |")
    tc = cfg["tiers"]
    L += ["", f"分档线（{cfg['version']}，暂定）：合格率 ≥{100 * tc['meet_rate']:.0f}% 为达标；合格率 ≥{100 * tc['exceed_rate']:.0f}% 且平均结果分 ≥{tc['exceed_mean_quality']} 为超标；单次合格 = 结果分 ≥ 赛道及格线且过程判定为 {'/'.join(cfg['qualified_verdicts'])}。", ""]
    unq = [(t, u) for t in TRACK_ORDER for u in card["tracks"][t]["unqualified"]]
    if unq:
        L += ["不合格明细：", ""] + [f"- {u['task_id']}（{u['run_id']}）：{u['why']}" for t, u in unq] + [""]
    L += ["## 第二行：核心效率指标", "",
          "| 指标 | 值 | 口径 |", "|---|---:|---|",
          f"| 合格任务数 / GPU 小时 | {fmt(c['qualified_per_gpu_hour'], 3)} | {c['qualified_runs']} 次合格 ÷ {fmt(c['gpu_hours'], 2)} GPU 小时（{c['gpu_hours_basis']}） |",
          f"| 合格任务数 / 美元 | {fmt(c['qualified_per_usd'], 4)} | 按 {c['usd_per_gpu_hour']} 美元 / GPU 小时（{c['usd_basis']}） |",
          f"| AG-C2 每合格任务总 Token 消耗（辅助） | {fmt(c.get('tokens_per_qualified_task'), 1)} | 计入范围已记录成功调用（逻辑输入 + 输出，缓存不重复加）÷ {c['qualified_runs']} 次合格；缺用量或无合格任务为 — |"]
    h = (card["inference"].get(card["inference_headline"]) or {}).get("headline") if card["inference_headline"] else None
    if h:
        L += [f"| 固定负载每 GPU 小时总 token | {fmt(h['tokens_per_gpu_hour'])} | 主测量源 {card['inference'][card['inference_headline']]['label']}，I04b × 3600 |",
              f"| 固定负载每美元总 token | {fmt(h['tokens_per_usd'])} | 同上 ÷ 美元 / GPU 小时 |"]
    L += ["", "## 第三行：推理与 KV Cache 指标", ""]
    names = list(card["inference"])
    if names:
        L += ["| 编号 | 指标 | " + " | ".join(card["inference"][n]["label"] for n in names) + " |",
              "|---|---|" + "---:|" * len(names)]
        rows = [("—", "计入汇总的测点数", "n_points"), ("—", "成功 / 发送请求", "n_ok"),
                ("I01", "推理请求成功率 %", "I01"), ("I01@c8", "并发 8 成功率 %（门槛 ≥98）", "I01_c8"),
                ("I02", "TTFT P50 ms", "I02_p50"), ("I02", "TTFT P90 ms", "I02_p90"),
                ("INF-7", "精确 TPOT P50 ms/Token", "INF7_p50"), ("INF-7", "精确 TPOT P90 ms/Token", "INF7_p90"),
                ("I03a", "TPOT P50 ms（近似 tpot_s 兼容）", "I03a_p50"), ("I03a", "TPOT P90 ms（近似 tpot_s 兼容）", "I03a_p90"),
                ("I04a", "每 GPU 输出吞吐 tok/s", "I04a"), ("I04b", "每 GPU 总吞吐 tok/s", "I04b"),
                ("I05", "质量回归通过率 %", "I05"), ("K01a", "前缀缓存查询命中率 %", "K01a"),
                ("K01b", "API 缓存输入占比 %", "K01b"), ("K03", "KV 池峰值占用率 %", "K03"),
                ("K04", "缓存开启 P90 TTFT 降幅 %", "K04"),
                ("—", "P90 交互速度 tok/s/user", "interactivity_p90"),
                ("—", "并发达标率", "concurrency_ok_share")]
        for code, label, k in rows:
            vals = []
            for n in names:
                hh = card["inference"][n]["headline"]
                v = hh.get(k)
                if k == "n_ok":
                    vals.append(f"{hh['n_ok']} / {hh['n_sent']}")
                    continue
                if k in ("INF7_p50", "INF7_p90") and v is None:
                    vals.append("—（不可测）")
                    continue
                if k in ("I03a_p50", "I03a_p90") and v is not None and hh.get("I03a_basis") == "approx_tpot_s":
                    vals.append(f"{v:g}（近似）")
                    continue
                vals.append("—" if v is None else (f"{100 * v:.0f}%" if k == "concurrency_ok_share" else f"{v:g}"))
            L.append(f"| {code} | {label} | " + " | ".join(vals) + " |")
        L += ["", "汇总不含注入故障的负向组（" + "、".join(cfg.get("headline_exclude_groups", [])) + "），其预期行为见明细「预期行为通过」列。各测量源的测点集合可能不同，横比看同名测点或 K04。",
              "",
              "「—」表示该测量源没有对应输入（如未接固定质量用例、引擎没有暴露前缀缓存计数器、没有缓存关对照组、没有并发 8 测点），不填 0。", ""]
        for n in names:
            pts = card["inference"][n]["points"]
            L += [f"### 测点明细：{card['inference'][n]['label']}", "",
                  "| 测点 | 成功/发送 | 预期行为通过 % | TTFT P50/P90 ms | TPOT P50/P90 ms | I04a | I04b | K01a | K01b | K03 | K04 |",
                  "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
            for k, m in pts.items():
                k04 = card["inference"][n]["K04_points"].get(k)
                L.append(f"| {k} | {m['n_ok']}/{m['n_sent']} | {fmt(m['expected_pass'])} | {fmt(m['I02_p50'], 0)} / {fmt(m['I02_p90'], 0)} | {fmt(m['I03a_p50'])} / {fmt(m['I03a_p90'])} | {fmt(m['I04a'])} | {fmt(m['I04b'])} | {fmt(m['K01a'])} | {fmt(m['K01b'])} | {fmt(m['K03'])} | {fmt(k04)} |")
            L.append("")
    g = card["kv_hard_gates"]
    L += ["## KV 零容忍门槛与轨迹质量", "",
          f"- 错误 KV 命中：{'未测' if g.get('wrong_hit') is None else g['wrong_hit']}；跨租户泄露：{'未测' if g.get('cross_tenant_leak') is None else g['cross_tenant_leak']}（{g.get('note', '')}）",
          "- 轨迹质量判定分布：" + ("、".join(f"{k} {v}" for k, v in sorted(card["trace_verdicts"].items(), key=lambda kv: -kv[1])) or "无"), ""]
    return "\n".join(L)


# ---------------------------------------------------------------- SVG

def esc(s):
    return html.escape(str(s), quote=True)


def text(x, y, s, size=14, fill=INK, weight="normal", anchor="start", extra=""):
    return f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}" font-weight="{weight}" text-anchor="{anchor}" {extra}>{esc(s)}</text>'


def est_width(s, size=12):
    """估算中英文混排文字宽度（px），用于徽章与标签防重叠布局。"""
    w = 0.0
    for ch in str(s):
        if ord(ch) > 127:
            w += 1.06
        elif ch in "ilI1.,:|· ":
            w += 0.40
        elif ch in "MWmw":
            w += 0.88
        else:
            w += 0.62
    return w * size


def pill(x, y, label, text_col, bg_col, border_col, anchor="start", size=11.5, h=22, pad=9):
    """绘制克制的直角圆角（rx=3）状态标签，返回 (svg_elems, width)。"""
    pw = max(est_width(label, size) + pad * 2, 42)
    rx = x if anchor == "start" else (x - pw if anchor == "end" else x - pw / 2)
    elems = [
        f'<rect x="{rx:.1f}" y="{y:.1f}" width="{pw:.1f}" height="{h:.1f}" rx="3" fill="{bg_col}" stroke="{border_col}" stroke-width="1"/>',
        text(rx + pw / 2, y + h * 0.70, label, size, text_col, "bold", "middle"),
    ]
    return elems, pw


def fmt_sec(ms):
    if ms is None:
        return "待测"
    s = ms / 1000.0
    if s < 1.0:
        return f"{s:.2f} 秒"
    if s < 10.0:
        return f"{s:.1f} 秒"
    return f"{s:.0f} 秒"


def pretty_series(name):
    return SERIES_LABELS.get(name, name)


def pretty_scenario(sc):
    return SCENARIO_LABELS.get(sc, sc)


def pretty_conc(c, compact=False):
    if not c:
        return "实跑"
    if c == 1:
        return "单路" if compact else "单路低并发"
    return f"{c}并发"


def svg_wrap(w, h, body, title, bg=BG_CANVAS):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" '
            f'font-family="{FONT}" role="img" aria-label="{esc(title)}">\n<title>{esc(title)}</title>\n'
            f'<rect width="{w}" height="{h}" fill="{bg}"/>\n' + "\n".join(body) + "\n</svg>\n")


def card_svg(card, cfg):
    W = 1240
    PAD = 36
    CW = W - 2 * PAD
    body = []
    c = card["core"]
    h = (card["inference"].get(card["inference_headline"]) or {}).get("headline") if card["inference_headline"] else None
    hl_label = pretty_series(card["inference"][card["inference_headline"]]["label"]) if h else "未接入"

    # ---------------- 顶栏 Header ----------------
    body.append(f'<rect x="0" y="0" width="{W}" height="74" fill="{BG_CARD}"/>')
    body.append(f'<line x1="0" y1="74" x2="{W}" y2="74" stroke="{BORDER}" stroke-width="1"/>')
    body.append(f'<rect x="{PAD}" y="25" width="7" height="24" rx="1" fill="{ACCENT_TEAL}"/>')
    body.append(
        f'<text x="{PAD + 17}" y="45" font-size="21" fill="{INK}" font-weight="bold">'
        f'GAAC 单队成绩单<tspan dx="10" fill="{INK3}" font-weight="normal">·</tspan>'
        f'<tspan dx="10" fill="{INK}" font-weight="bold">{esc(card["team"])}</tspan></text>'
    )
    meta_parts = [p for p in [card.get("date"), f"推理主测源：{hl_label}" if h else None] if p]
    body.append(text(W - PAD, 43, "  ·  ".join(meta_parts), 12.5, INK2, anchor="end"))

    # ---------------- 核心总分卡 Hero ----------------
    hy, hh = 94, 166
    body.append(f'<rect x="{PAD}" y="{hy}" width="{CW}" height="{hh}" rx="4" fill="{BG_HERO}"/>')
    body.append(f'<rect x="{PAD}" y="{hy}" width="5" height="{hh}" rx="1" fill="{ACCENT_HERO}"/>')

    # 左区：唯一核心总尺子
    hx = PAD + 32
    body.append(text(hx, hy + 32, "核心总尺子 · 每张 GPU 每小时有效产出", 13, "#9CA3AF", "bold"))
    q_gpuh = fmt(c["qualified_per_gpu_hour"], 3) if c["qualified_per_gpu_hour"] is not None else "待测"
    body.append(
        f'<text x="{hx}" y="{hy + 102}" fill="#FFFFFF">'
        f'<tspan font-size="58" font-weight="bold">{esc(q_gpuh)}</tspan>'
        f'<tspan dx="12" font-size="18" fill="#D1D5DB" font-weight="normal">份合格任务 / GPU·小时</tspan>'
        f'</text>'
    )
    rule_main = "先过任务质量线，再比单位算力产出；越高越强"
    rule_extra = f"（{c['qualified_runs']} 份合格 ÷ {c['gpu_hours']:.1f} GPU·h）" if c.get("gpu_hours") else ""
    body.append(
        f'<text x="{hx}" y="{hy + 140}" font-size="13.5" fill="#A3AAB4">'
        f'{esc(rule_main)}'
        + (f'<tspan dx="6" font-size="12.5" fill="#6B7280">{esc(rule_extra)}</tspan>' if rule_extra else '')
        + '</text>'
    )

    # 右区：两项关键副尺子
    div_x = PAD + 706
    body.append(f'<line x1="{div_x}" y1="{hy + 26}" x2="{div_x}" y2="{hy + hh - 26}" stroke="{BORDER_HERO}" stroke-width="1"/>')

    # 副尺子 1：每 $1 产出
    s1x = div_x + 34
    q_usd = c.get("qualified_per_usd")
    q_usd_str = "待测" if q_usd is None else (f"{q_usd:.2f}" if q_usd >= 0.1 else f"{q_usd:.3f}")
    body.append(text(s1x, hy + 38, "每 $1 算力产出", 13, "#9CA3AF"))
    body.append(
        f'<text x="{s1x}" y="{hy + 94}" fill="#FFFFFF">'
        f'<tspan font-size="36" font-weight="bold">{esc(q_usd_str)}</tspan>'
        f'<tspan dx="7" font-size="16" fill="#CBD5E1">份合格任务</tspan>'
        f'</text>'
    )
    body.append(text(s1x, hy + 128, f"按 ${c['usd_per_gpu_hour']} / GPU·小时折算", 12, "#6B7280"))

    sub_div_x = div_x + 244
    body.append(f'<line x1="{sub_div_x}" y1="{hy + 34}" x2="{sub_div_x}" y2="{hy + hh - 34}" stroke="#232830" stroke-width="1"/>')

    # 副尺子 2：每 GPU 小时吞吐
    s2x = sub_div_x + 28
    tok_gpuh = fmt(h["tokens_per_gpu_hour"]) if h and h.get("tokens_per_gpu_hour") is not None else "待测"
    tok_usd = fmt(h["tokens_per_usd"]) if h and h.get("tokens_per_usd") is not None else None
    body.append(text(s2x, hy + 38, "每 GPU 小时吞吐", 13, "#9CA3AF"))
    body.append(
        f'<text x="{s2x}" y="{hy + 94}" fill="#FFFFFF">'
        f'<tspan font-size="36" font-weight="bold">{esc(tok_gpuh)}</tspan>'
        f'<tspan dx="6" font-size="15" fill="#CBD5E1">tokens</tspan>'
        f'</text>'
    )
    body.append(text(s2x, hy + 128, f"折合 {tok_usd} tokens / $1" if tok_usd else "固定并发基准测算", 12, "#6B7280"))

    # ---------------- 中段 3 块人话卡 ----------------
    my, mh = 282, 412
    gap = 20
    mw = (CW - 2 * gap) / 3  # 376px
    cx1, cx2, cx3 = PAD, PAD + mw + gap, PAD + 2 * (mw + gap)

    def draw_section_card(cx, num, title_txt, sub_txt, top_accent):
        body.append(f'<rect x="{cx:.1f}" y="{my}" width="{mw:.1f}" height="{mh}" rx="4" fill="{BG_CARD}" stroke="{BORDER}" stroke-width="1"/>')
        body.append(f'<rect x="{cx:.1f}" y="{my}" width="{mw:.1f}" height="3" rx="1" fill="{top_accent}"/>')
        body.append(
            f'<text x="{cx + 24:.1f}" y="{my + 38}" font-size="17" font-weight="bold" fill="{INK}">'
            f'<tspan fill="{top_accent}" font-size="13" font-weight="bold">{esc(num)}</tspan>'
            f'<tspan dx="8">{esc(title_txt)}</tspan></text>'
        )
        body.append(text(cx + 24, my + 60, sub_txt, 12.5, INK2))
        body.append(f'<line x1="{cx + 24:.1f}" y1="{my + 74}" x2="{cx + mw - 24:.1f}" y2="{my + 74}" stroke="{BORDER_LIGHT}" stroke-width="1"/>')

    # ---- 卡 ①：任务质量 ----
    draw_section_card(cx1, "01", "任务质量", "先过质量线，不过不算分", ACCENT_TEAL)
    inner_w = mw - 48  # 328px
    tier_palette = {
        "超标": ("#15803D", "#ECFDF3", "#BBF7D0", "#16A34A"),
        "达标": ("#B45309", "#FFFBEB", "#FDE68A", "#D97706"),
        "不达标": ("#B91C1C", "#FEF2F2", "#FECACA", "#DC2626"),
        "无数据": ("#64748B", "#F1F5F9", "#CBD5E1", "#CBD5E1"),
    }
    for idx, t in enumerate(CARD_TRACK_ORDER):
        s = card["tracks"][t]
        ry = my + 96 + idx * 102
        if idx > 0:
            body.append(f'<line x1="{cx1 + 24:.1f}" y1="{ry - 14}" x2="{cx1 + mw - 24:.1f}" y2="{ry - 14}" stroke="{BORDER_LIGHT}" stroke-width="1"/>')
        t_col, bg_col, bd_col, bar_col = tier_palette.get(s["tier"], tier_palette["无数据"])
        badge_lbl = "待实测" if s["n_runs"] == 0 else s["tier"]
        t_name = CARD_TRACK_LABELS.get(t, s["name"])
        body.append(text(cx1 + 24, ry + 14, t_name, 15, INK if s["n_runs"] else "#64748B", "bold"))
        p_elems, pw_b = pill(cx1 + mw - 24, ry - 2, badge_lbl, t_col, bg_col, bd_col, anchor="end")
        body += p_elems
        if s["n_runs"]:
            rate_pct = 100.0 * s["qualified_rate"]
            body.append(text(cx1 + mw - 24 - pw_b - 10, ry + 14, f"{s['qualified_runs']}/{s['n_runs']} 合格", 14, INK, "bold", "end"))
            # 进度条
            by = ry + 29
            body.append(f'<rect x="{cx1 + 24:.1f}" y="{by}" width="{inner_w:.1f}" height="10" rx="2" fill="#EFECE6"/>')
            fill_w = max(inner_w * s["qualified_rate"], 4) if s["qualified_rate"] > 0 else 0
            if fill_w:
                body.append(f'<rect x="{cx1 + 24:.1f}" y="{by}" width="{fill_w:.1f}" height="10" rx="2" fill="{bar_col}"/>')
            mean_str = f"平均结果分 {s['quality_mean']:.1f}" if s.get("quality_mean") is not None else ""
            sub_line = f"合格率 {rate_pct:.0f}% · {s['tier']}" + (f" · {mean_str}" if mean_str else "")
            body.append(text(cx1 + 24, ry + 61, sub_line, 12.5, INK2))
        else:
            by = ry + 29
            body.append(f'<rect x="{cx1 + 24:.1f}" y="{by}" width="{inner_w:.1f}" height="10" rx="2" fill="#F8FAFC" stroke="#CBD5E1" stroke-dasharray="4,3" stroke-width="1"/>')
            body.append(text(cx1 + 24, ry + 61, "尚未接入实测数据，暂不计入合格统计", 12, INK3))

    # ---- 卡 ②：用户体感与吞吐 ----
    draw_section_card(cx2, "02", "用户体感与吞吐", "直接反映排队等待、吐字流畅度与单卡产出", BG_HERO)
    if h:
        # 1. 首字等待（中位 / 最慢 10%）
        r1y = my + 90
        p50_ms, p90_ms = h.get("I02_p50"), h.get("I02_p90")
        body.append(text(cx2 + 24, r1y + 13, "首字等待（中位 / 最慢 10%）", 12.5, INK2))
        if p90_ms is not None:
            if p90_ms >= 10000:
                p_el, _ = pill(cx2 + mw - 24, r1y - 2, "高并发排队明显", "#B91C1C", "#FEF2F2", "#FECACA", anchor="end")
                p90_col = "#B91C1C"
            elif p90_ms >= 3000:
                p_el, _ = pill(cx2 + mw - 24, r1y - 2, "高并发略排队", "#B45309", "#FFFBEB", "#FDE68A", anchor="end")
                p90_col = "#B45309"
            else:
                p_el, _ = pill(cx2 + mw - 24, r1y - 2, "响应迅速", "#15803D", "#ECFDF3", "#BBF7D0", anchor="end")
                p90_col = "#15803D"
            body += p_el
        else:
            p90_col = INK2
        body.append(
            f'<text x="{cx2 + 24:.1f}" y="{r1y + 49}">'
            f'<tspan font-size="22" font-weight="bold" fill="{INK}">{esc(fmt_sec(p50_ms))}</tspan>'
            f'<tspan dx="8" font-size="16" fill="{INK3}">/</tspan>'
            f'<tspan dx="8" font-size="22" font-weight="bold" fill="{p90_col}">{esc(fmt_sec(p90_ms))}</tspan>'
            f'</text>'
        )

        # 2. 最慢 10% 吐字速度
        r2y = my + 168
        body.append(f'<line x1="{cx2 + 24:.1f}" y1="{r2y - 11}" x2="{cx2 + mw - 24:.1f}" y2="{r2y - 11}" stroke="{BORDER_LIGHT}" stroke-width="1"/>')
        inter = h.get("interactivity_p90")
        body.append(text(cx2 + 24, r2y + 13, "最慢 10% 吐字速度", 12.5, INK2))
        if inter is not None:
            if inter >= 15:
                p_el, _ = pill(cx2 + mw - 24, r2y - 2, "流畅", "#15803D", "#ECFDF3", "#BBF7D0", anchor="end")
                inter_note = "单用户连续阅读不卡顿"
            elif inter >= 8:
                p_el, _ = pill(cx2 + mw - 24, r2y - 2, "基本可用", "#B45309", "#FFFBEB", "#FDE68A", anchor="end")
                inter_note = "长文本输出略偏慢"
            else:
                p_el, _ = pill(cx2 + mw - 24, r2y - 2, "偏慢卡顿", "#B91C1C", "#FEF2F2", "#FECACA", anchor="end")
                inter_note = "高并发下明显掉速"
            body += p_el
            inter_str = f"{inter:.0f} 字/秒"
        else:
            inter_str, inter_note = "待测", ""
        body.append(
            f'<text x="{cx2 + 24:.1f}" y="{r2y + 49}">'
            f'<tspan font-size="22" font-weight="bold" fill="{INK}">{esc(inter_str)}</tspan>'
            f'<tspan dx="10" font-size="12" fill="{INK2}">{esc(inter_note)}</tspan>'
            f'</text>'
        )

        # 3. 单卡总吞吐
        r3y = my + 246
        body.append(f'<line x1="{cx2 + 24:.1f}" y1="{r3y - 11}" x2="{cx2 + mw - 24:.1f}" y2="{r3y - 11}" stroke="{BORDER_LIGHT}" stroke-width="1"/>')
        tps = h.get("I04b")
        gpu_lbl = "单卡总吞吐" if h.get("gpus", 1) == 1 else f"单卡均摊吞吐（{h['gpus']} 卡）"
        body.append(text(cx2 + 24, r3y + 13, gpu_lbl, 12.5, INK2))
        body.append(text(cx2 + mw - 24, r3y + 13, "含提示词 + 输出", 11.5, INK3, anchor="end"))
        tps_str = f"{tps:,.0f}" if tps is not None else "待测"
        body.append(
            f'<text x="{cx2 + 24:.1f}" y="{r3y + 49}">'
            f'<tspan font-size="22" font-weight="bold" fill="{INK}">{esc(tps_str)}</tspan>'
            f'<tspan dx="6" font-size="13.5" fill="{INK2}">tok/s</tspan>'
            f'</text>'
        )

        # 4. 请求成功率
        r4y = my + 324
        body.append(f'<line x1="{cx2 + 24:.1f}" y1="{r4y - 11}" x2="{cx2 + mw - 24:.1f}" y2="{r4y - 11}" stroke="{BORDER_LIGHT}" stroke-width="1"/>')
        ok_rate = h.get("I01")
        ok_min = cfg["gates"]["I01_min"]
        body.append(text(cx2 + 24, r4y + 13, "请求成功率", 12.5, INK2))
        if ok_rate is not None:
            ok_pass = ok_rate >= ok_min
            ok_str = f"{ok_rate:.0f}%" if abs(ok_rate - round(ok_rate)) < 0.05 else f"{ok_rate:.1f}%"
            p_el, _ = pill(
                cx2 + mw - 24, r4y - 2,
                "稳定达标" if ok_pass else "低于门槛",
                "#15803D" if ok_pass else "#B91C1C",
                "#ECFDF3" if ok_pass else "#FEF2F2",
                "#BBF7D0" if ok_pass else "#FECACA",
                anchor="end",
            )
            body += p_el
            ok_col = "#15803D" if ok_pass else "#B91C1C"
            ok_sub = f"{h['n_ok']} / {h['n_sent']} 次请求全部成功" if h["n_ok"] == h["n_sent"] else f"{h['n_ok']} / {h['n_sent']} 次成功"
        else:
            ok_str, ok_col, ok_sub = "待测", INK2, ""
        body.append(
            f'<text x="{cx2 + 24:.1f}" y="{r4y + 49}">'
            f'<tspan font-size="22" font-weight="bold" fill="{ok_col}">{esc(ok_str)}</tspan>'
            f'<tspan dx="10" font-size="12" fill="{INK2}">{esc(ok_sub)}</tspan>'
            f'</text>'
        )
    else:
        body.append(text(cx2 + 24, my + 130, "尚未接入推理实测数据", 14, INK3))

    # ---- 卡 ③：缓存与显存体检 ----
    k01 = (h.get("K01a") if h and h.get("K01a") is not None else (h.get("K01b") if h else None))
    k03 = h.get("K03") if h else None
    k04 = h.get("K04") if h else None
    card3_alert = (k04 is not None and k04 <= 0) or (k03 is not None and k03 >= 90)
    draw_section_card(cx3, "03", "缓存与显存体检", "上下文复用率、显存水位与加速归因", "#DC2626" if card3_alert else ACCENT_TEAL)

    if h:
        # 1. 历史上下文缓存命中
        c1y = my + 96
        body.append(text(cx3 + 24, c1y + 12, "历史上下文缓存命中", 13, INK2))
        k01_str = f"{k01:.1f}%" if k01 is not None else "待测"
        body.append(text(cx3 + mw - 24, c1y + 14, k01_str, 19, INK, "bold", "end"))
        body.append(f'<rect x="{cx3 + 24:.1f}" y="{c1y + 24}" width="{inner_w:.1f}" height="9" rx="2" fill="#EFECE6"/>')
        if k01 is not None and k01 > 0:
            body.append(f'<rect x="{cx3 + 24:.1f}" y="{c1y + 24}" width="{inner_w * min(k01, 100) / 100:.1f}" height="9" rx="2" fill="{ACCENT_TEAL}"/>')
        k01_sub = "复用历史前缀，避免重复计算" if (k01 or 0) >= 30 else ("缓存复用偏低" if k01 is not None else "未采集引擎缓存命中数据")
        body.append(text(cx3 + 24, c1y + 52, k01_sub, 12, INK2))

        # 2. 显存池峰值
        c2y = my + 168
        body.append(text(cx3 + 24, c2y + 12, "显存池峰值", 13, INK2))
        k03_str = f"{k03:.1f}%" if k03 is not None else "待测"
        k03_w = est_width(k03_str, 19)
        if k03 is not None and k03 >= 90:
            k03_col, k03_bar = "#B91C1C", "#DC2626"
            p_el, _ = pill(cx3 + mw - 24 - k03_w - 10, c2y - 3, "接近打满", "#B91C1C", "#FEF2F2", "#FECACA", anchor="end", size=11, h=20, pad=7)
            body += p_el
        elif k03 is not None and k03 >= 75:
            k03_col, k03_bar = "#B45309", "#D97706"
            p_el, _ = pill(cx3 + mw - 24 - k03_w - 10, c2y - 3, "水位偏高", "#B45309", "#FFFBEB", "#FDE68A", anchor="end", size=11, h=20, pad=7)
            body += p_el
        else:
            k03_col, k03_bar = "#15803D", "#16A34A"
        body.append(text(cx3 + mw - 24, c2y + 14, k03_str, 19, k03_col, "bold", "end"))
        body.append(f'<rect x="{cx3 + 24:.1f}" y="{c2y + 24}" width="{inner_w:.1f}" height="9" rx="2" fill="#EFECE6"/>')
        if k03 is not None and k03 > 0:
            body.append(f'<rect x="{cx3 + 24:.1f}" y="{c2y + 24}" width="{inner_w * min(k03, 100) / 100:.1f}" height="9" rx="2" fill="{k03_bar}"/>')
        k03_sub = "高并发下已逼近单卡显存池上限" if (k03 or 0) >= 90 else ("显存池余量可控" if k03 is not None else "未采集显存池峰值")
        body.append(text(cx3 + 24, c2y + 52, k03_sub, 12, INK2))

        # 3. 因果诊断框：开缓存后尾延迟变化
        bx, by, bw, bh = cx3 + 24, my + 242, inner_w, 146
        if k04 is None:
            box_bg, box_bd, box_bar, val_col, tag_lbl = BG_SUBTLE, BORDER, "#94A3B8", INK, "缺对照"
            k04_str = "待实测"
            diag_lines = ["暂无「缓存关闭」对照组，", "无法对比开缓存后的尾延迟变化。"]
        elif k04 > 0:
            box_bg, box_bd, box_bar, val_col, tag_lbl = "#ECFDF3", "#BBF7D0", "#16A34A", "#15803D", "提速生效"
            k04_str = f"+{k04:.1f}%"
            diag_lines = [f"开启缓存后最慢 10% 首字等待下降 {k04:.1f}%，", "历史上下文复用有效缓解了排队压力。"]
        else:
            box_bg, box_bd, box_bar, val_col, tag_lbl = "#FEF2F2", "#FECACA", "#DC2626", "#B91C1C", "警示 · 未提速"
            k04_str = f"{k04:+.1f}%"
            if k03 is not None and k03 >= 90:
                diag_lines = ["显存池接近打满触发驱逐，", "开缓存后未能带来尾延迟提速。"]
            else:
                diag_lines = ["开缓存后最慢 10% 首字等待未下降，", "需排查前缀复用命中与调度开销。"]

        body.append(f'<rect x="{bx:.1f}" y="{by}" width="{bw:.1f}" height="{bh}" rx="3" fill="{box_bg}" stroke="{box_bd}" stroke-width="1"/>')
        body.append(f'<rect x="{bx:.1f}" y="{by}" width="4" height="{bh}" rx="1" fill="{box_bar}"/>')
        body.append(text(bx + 16, by + 26, "开缓存后尾延迟变化", 12.5, val_col, "bold"))
        p_el, _ = pill(bx + bw - 12, by + 10, tag_lbl, val_col, BG_CARD, box_bd, anchor="end", size=11, h=20, pad=7)
        body += p_el
        body.append(text(bx + 16, by + 68, k04_str, 30, val_col, "bold"))
        for li, dl in enumerate(diag_lines):
            body.append(text(bx + 16, by + 98 + li * 21, dl, 12.5, "#7F1D1D" if (k04 is not None and k04 <= 0) else INK2))
    else:
        body.append(text(cx3 + 24, my + 130, "尚未接入缓存与显存诊断数据", 14, INK3))

    # ---------------- 底栏：过程体检条 + 诚实数据来源 ----------------
    py = 714
    v = card["trace_verdicts"]
    total = sum(v.values())
    if total:
        ph = 84
        body.append(f'<rect x="{PAD}" y="{py}" width="{CW}" height="{ph}" rx="4" fill="{BG_CARD}" stroke="{BORDER}" stroke-width="1"/>')
        body.append(
            f'<text x="{PAD + 24}" y="{py + 30}" font-size="14" font-weight="bold" fill="{INK}">'
            f'过程体检<tspan dx="10" font-size="12.5" font-weight="normal" fill="{INK2}">共 {total} 次评测运行</tspan></text>'
        )
        order = ["valid", "lucky", "incomplete", "truncated", "loop", "env_broken"]
        ordered_keys = [k for k in order + [k for k in v if k not in order] if v.get(k, 0) > 0]

        # 右侧图例（从右往左精准排布）
        lx = W - PAD - 24
        for k in reversed(ordered_keys):
            n = v[k]
            lbl, bar_c, txt_c = VERDICT_LABELS.get(k, (k, "#64748B", "#475569"))
            item_txt = f"{n} 次{lbl}（{100.0 * n / total:.1f}%）"
            iw = est_width(item_txt, 12.5)
            body.append(text(lx, py + 30, item_txt, 12.5, txt_c, "bold", "end"))
            body.append(f'<circle cx="{lx - iw - 12:.1f}" cy="{py + 25.5:.1f}" r="4.5" fill="{bar_c}"/>')
            lx -= iw + 36

        # 完整过程条
        bar_x, bar_y, bar_w, bar_h = PAD + 24, py + 48, CW - 48, 16
        cur_x = bar_x
        for i_k, k in enumerate(ordered_keys):
            n = v[k]
            lbl, bar_c, _ = VERDICT_LABELS.get(k, (k, "#64748B", "#475569"))
            seg_w = bar_w * n / total
            draw_w = max(seg_w - (3 if i_k < len(ordered_keys) - 1 else 0), 4)
            body.append(f'<rect x="{cur_x:.1f}" y="{bar_y}" width="{draw_w:.1f}" height="{bar_h}" rx="2" fill="{bar_c}"><title>{esc(lbl)} {n}</title></rect>')
            cur_x += seg_w
        py += ph + 26
    else:
        py += 10

    # 诚实数据来源条
    src_note = card.get("source_note") or card.get("note") or ""
    if src_note:
        prefix = "" if src_note.startswith("数据来源") or src_note.startswith("数据说明") else "数据来源："
        full_note = prefix + src_note
        # 按 88 字符软折行
        lines = [full_note[i:i + 88] for i in range(0, len(full_note), 88)]
        for li, ln in enumerate(lines):
            body.append(text(PAD, py + li * 20, ln, 12, INK2))
        py += len(lines) * 20

    return svg_wrap(W, py + 12, body, f"GAAC 单队成绩单 {card['team']}")


# ---------------------------------------------------------------- 帕累托

def pareto_front(pts, xk, yk):
    """两轴都是越大越好；返回不被支配的点，按 x 升序。"""
    front = []
    for p in pts:
        if not any(q[xk] >= p[xk] and q[yk] >= p[yk] and (q[xk] > p[xk] or q[yk] > p[yk]) for q in pts):
            front.append(p)
    return sorted(front, key=lambda p: p[xk])


def nice_ticks(lo, hi, n=5):
    span = hi - lo
    if span <= 0:
        return [lo]
    step = 10 ** math.floor(math.log10(span / n))
    for m in (1, 2, 5, 10):
        if span / (step * m) <= n:
            step *= m
            break
    t = math.ceil(lo / step) * step
    out = []
    while t <= hi + 1e-9:
        out.append(t)
        t += step
    return out


def nice_log_bounds_and_ticks(ymin, ymax):
    """生成紧凑的 1-2-5 对数刻度与上下界，避免曲线被压扁在窄带内。"""
    e_lo = math.floor(math.log10(ymin * 0.65))
    e_hi = math.ceil(math.log10(ymax * 2.2))
    cands = [m * (10 ** e) for e in range(e_lo - 1, e_hi + 2) for m in (1, 2, 5)]
    ylo = max([v for v in cands if v <= ymin * 0.72] or [10 ** e_lo])
    yhi = min([v for v in cands if v >= ymax * 2.1] or [10 ** e_hi])
    # 保证至少有清晰头部留白
    if yhi < ymax * 2.2:
        idx = cands.index(yhi)
        if idx + 1 < len(cands):
            yhi = cands[idx + 1]
    ticks = [v for v in cands if ylo <= v <= yhi]
    return ylo, yhi, ticks


def draw_marker(cx, cy, shape, color, r=6.5, halo=2.0):
    sw = f'stroke="#FFFFFF" stroke-width="{halo}"' if halo > 0 else 'stroke="none"'
    if shape == "square":
        s = r * 1.65
        return f'<rect x="{cx - s / 2:.1f}" y="{cy - s / 2:.1f}" width="{s:.1f}" height="{s:.1f}" rx="1.5" fill="{color}" {sw}/>'
    if shape == "diamond":
        d = r * 1.28
        pts = f"{cx:.1f},{cy - d:.1f} {cx + d:.1f},{cy:.1f} {cx:.1f},{cy + d:.1f} {cx - d:.1f},{cy:.1f}"
        return f'<polygon points="{pts}" fill="{color}" {sw} stroke-linejoin="round"/>'
    return f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="{color}" {sw}/>'


def rects_overlap(a, b, pad=6):
    return not (a[2] + pad <= b[0] or b[2] + pad <= a[0] or a[3] + pad <= b[1] or b[3] + pad <= a[1])


def seg_hits_rect(p1, p2, rect, pad=6):
    x1, y1 = p1
    x2, y2 = p2
    rx1, ry1, rx2, ry2 = rect[0] - pad, rect[1] - pad, rect[2] + pad, rect[3] + pad
    for k in range(13):
        t = k / 12.0
        px, py = x1 + (x2 - x1) * t, y1 + (y2 - y1) * t
        if rx1 <= px <= rx2 and ry1 <= py <= ry2:
            return True
    return False


def pareto_svg(points, series_key, yk, ylabel, title, subtitle):
    series = []
    for p in points:
        if p[series_key] not in series:
            series.append(p[series_key])
    panels = [series[i:i + 3] for i in range(0, len(series), 3)] or [[]]

    W = 1240
    PAD = 36
    CW = W - 2 * PAD
    HEADER_H = 102
    PANEL_H = 510
    GUIDE_H = 98
    H = HEADER_H + len(panels) * PANEL_H + GUIDE_H + 34
    body = []

    xs = [p["interactivity_p90"] for p in points]
    ys = [p[yk] for p in points]
    raw_xmax = max(xs) if xs else 100
    x_step = 30 if raw_xmax > 120 else (20 if raw_xmax > 60 else 10)
    xmax = math.ceil((raw_xmax * 1.10) / x_step) * x_step
    xt = list(range(0, int(xmax) + 1, x_step))
    ylog = bool(ys) and min(ys) > 0 and max(ys) / min(ys) > 15
    if ylog:
        ylo, yhi, yt = nice_log_bounds_and_ticks(min(ys), max(ys))
    else:
        ylo, yhi = 0, (max(ys) * 1.25 if ys else 1)
        yt = nice_ticks(ylo, yhi, 6)

    # ---------------- 顶栏 Header + 紧凑系列图例 ----------------
    body.append(f'<rect x="0" y="0" width="{W}" height="{HEADER_H}" fill="{BG_CARD}"/>')
    body.append(f'<line x1="0" y1="{HEADER_H}" x2="{W}" y2="{HEADER_H}" stroke="{BORDER}" stroke-width="1"/>')
    body.append(f'<rect x="{PAD}" y="20" width="7" height="24" rx="1" fill="{ACCENT_TEAL}"/>')
    body.append(
        f'<text x="{PAD + 17}" y="40" font-size="21" font-weight="bold" fill="{INK}">'
        f'{esc(title)}'
        f'<tspan dx="12" font-size="13.5" font-weight="normal" fill="{INK2}">{esc(subtitle)}</tspan></text>'
    )

    # 顶栏第二行：横向清晰系列图例
    lx = PAD + 17
    ly = 74
    for si, s in enumerate(panels[0]):
        st = SERIES_STYLE[si % len(SERIES_STYLE)]
        disp = pretty_series(s)
        dash_attr = 'stroke-dasharray="5,3"' if st["dash"] else ""
        body.append(f'<line x1="{lx}" y1="{ly}" x2="{lx + 36}" y2="{ly}" stroke="{st["color"]}" stroke-width="{st["width"]}" {dash_attr}/>')
        body.append(draw_marker(lx + 18, ly, st["marker"], st["color"], r=4.4, halo=1.2))
        body.append(text(lx + 44, ly + 4.5, disp, 13, INK, "bold"))
        lx += 44 + est_width(disp, 13) + 28
    # 右侧说明淡灰点（动态测宽，绝不重叠）
    gray_note = "极淡灰点 = 同组次优测点"
    gn_w = est_width(gray_note, 12)
    body.append(f'<circle cx="{W - PAD - gn_w - 12:.1f}" cy="{ly}" r="3.6" fill="#64748B" fill-opacity="0.30"/>')
    body.append(text(W - PAD, ly + 4, gray_note, 12, INK3, anchor="end"))

    # ---------------- 主绘图区 ----------------
    for pi_, sers in enumerate(panels):
        card_y = HEADER_H + 18 + pi_ * PANEL_H
        card_h = PANEL_H - 18
        body.append(f'<rect x="{PAD}" y="{card_y}" width="{CW}" height="{card_h}" rx="4" fill="{BG_CARD}" stroke="{BORDER}" stroke-width="1"/>')

        px0 = PAD + 108
        py0 = card_y + 34
        pw = CW - 144
        ph = card_h - 102

        def X(v):
            return px0 + pw * v / xmax

        def Y(v):
            if ylog:
                return py0 + ph - ph * (math.log10(v) - math.log10(ylo)) / (math.log10(yhi) - math.log10(ylo))
            return py0 + ph - ph * (v - ylo) / (yhi - ylo)

        # 右上角「又快又省」极浅淡色块 + 斜箭头（收紧高度避免与右中段前沿点相交）
        zx = px0 + pw * 0.67
        zy = py0 + 6
        zw = pw * 0.33 - 6
        zh = 76.0
        zone_sub = "单人阅读更流畅 + 每美元产出更高" if yk == "tokens_per_usd" else "单人阅读更流畅 + 每 GPU 小时产出更高"
        body.append(f'<rect x="{zx:.1f}" y="{zy:.1f}" width="{zw:.1f}" height="{zh:.1f}" rx="4" fill="#ECFDF5" fill-opacity="0.72" stroke="#A7F3D0" stroke-width="1" stroke-dasharray="4,3"/>')
        body.append(text(zx + zw - 16, zy + 31, "↗ 又快又省 · 越靠右上越强", 14, "#065F46", "bold", "end"))
        body.append(text(zx + zw - 16, zy + 54, zone_sub, 11.5, "#047857", anchor="end"))

        # 左下角「慢且费钱」
        body.append(text(px0 + 14, py0 + ph - 14, "↙ 慢且费钱", 12, "#94A3B8"))

        # 网格线与刻度
        for t in yt:
            yy = Y(t)
            body.append(f'<line x1="{px0}" x2="{px0 + pw}" y1="{yy:.1f}" y2="{yy:.1f}" stroke="{GRID}" stroke-width="1"/>')
            body.append(text(px0 - 12, yy + 4, fmt(t, 0), 11.5, INK2, anchor="end"))
        for t in xt:
            xx = X(t)
            body.append(f'<line x1="{xx:.1f}" x2="{xx:.1f}" y1="{py0}" y2="{py0 + ph}" stroke="{GRID}" stroke-width="1"/>')
            body.append(text(xx, py0 + ph + 20, str(t), 11.5, INK2, anchor="middle"))

        # 坐标轴线
        body.append(f'<line x1="{px0}" x2="{px0 + pw}" y1="{py0 + ph}" y2="{py0 + ph}" stroke="{AXIS}" stroke-width="1.2"/>')
        body.append(f'<line x1="{px0}" x2="{px0}" y1="{py0}" y2="{py0 + ph}" stroke="{AXIS}" stroke-width="1.2"/>')
        if ylog:
            body.append(text(px0 - 12, py0 - 10, "对数刻度", 10.5, INK3, anchor="end"))

        # 大白话坐标轴标题
        body.append(text(px0 + pw / 2, py0 + ph + 48, "单用户阅读流畅度（每秒输出 token 数，越往右越快 →）", 13.5, INK, "bold", "middle"))
        body.append(text(PAD + 30, py0 + ph / 2, ylabel, 13.5, INK, "bold", "middle",
                         extra=f'transform="rotate(-90 {PAD + 30} {py0 + ph / 2:.1f})"'))

        # 先计算各系列前沿
        front_data = []
        all_dominated = []
        for si, s in enumerate(sers):
            sp = [p for p in points if p[series_key] == s]
            fr = pareto_front(sp, "interactivity_p90", yk)
            front_data.append((si, s, sp, fr))
            for p in sp:
                if p not in fr:
                    all_dominated.append(p)

        # 第 1 层：极淡次优测点（20% 透明小灰点，不喧宾夺主）
        for p in all_dominated:
            cx, cy = X(p["interactivity_p90"]), Y(p[yk])
            tip = f"{pretty_series(p[series_key])} · {pretty_scenario(p['scenario'])} · {pretty_conc(p['concurrency'], True)}"
            body.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="3.4" fill="#64748B" fill-opacity="0.20"><title>{esc(tip)}</title></circle>')

        # 第 2 层：加粗前沿折线（虚实线区分局部重合，若第 2 组几乎重合则叠加轻微视觉区分）
        # 绘制顺序：先画实线，再画虚线，确保虚线清晰浮于实线之上可肉眼分辨
        draw_order = sorted(front_data, key=lambda item: 1 if SERIES_STYLE[item[0] % len(SERIES_STYLE)]["dash"] else 0)
        frontier_segs = []
        for si, s, sp, fr in draw_order:
            st = SERIES_STYLE[si % len(SERIES_STYLE)]
            if len(fr) >= 2:
                # 虚线系列若与前序实线近似重合，向上微偏 1.6px 增强双线分辨度
                dy_vis = -1.6 if st["dash"] else 0.0
                pts_xy = [(X(p["interactivity_p90"]), Y(p[yk]) + dy_vis) for p in fr]
                for k_seg in range(len(pts_xy) - 1):
                    frontier_segs.append((pts_xy[k_seg], pts_xy[k_seg + 1]))
                d = " ".join(f"{'M' if i == 0 else 'L'}{px:.1f},{py:.1f}" for i, (px, py) in enumerate(pts_xy))
                dash_attr = f'stroke-dasharray="{st["dash"]}"' if st["dash"] else ""
                # 白色细描边底衬，保证折线在交叉处依然锐利
                if not st["dash"]:
                    body.append(f'<path d="{d}" fill="none" stroke="#FFFFFF" stroke-width="{st["width"] + 2.4:.1f}" stroke-linejoin="round" stroke-linecap="round"/>')
                body.append(f'<path d="{d}" fill="none" stroke="{st["color"]}" stroke-width="{st["width"]}" {dash_attr} stroke-linejoin="round" stroke-linecap="round"/>')

        # 第 3 层：关键实心前沿点（重合点做对称微偏移，保证所有系列清晰可见）
        placed_dots = []
        front_nodes = []
        micro_shifts = [(0.0, 0.0), (3.0, -2.6), (-3.0, 2.6)]
        for si, s, sp, fr in draw_order:
            st = SERIES_STYLE[si % len(SERIES_STYLE)]
            for idx_p, p in enumerate(fr):
                cx, cy = X(p["interactivity_p90"]), Y(p[yk])
                overlap_cnt = sum(1 for (ox, oy) in placed_dots if math.hypot(cx - ox, cy - oy) < 8.0)
                dx_m, dy_m = micro_shifts[min(overlap_cnt, len(micro_shifts) - 1)]
                cx_d, cy_d = cx + dx_m, cy + dy_m
                placed_dots.append((cx_d, cy_d))
                tip = (f"{pretty_series(s)} · {pretty_scenario(p['scenario'])} · {pretty_conc(p['concurrency'], True)}\n"
                       f"流畅度 {p['interactivity_p90']:.1f} tok/s · 产出 {fmt(p[yk])}")
                body.append(f'<g><title>{esc(tip)}</title>{draw_marker(cx_d, cy_d, st["marker"], st["color"], r=6.2)}</g>')
                front_nodes.append({
                    "si": si, "series": s, "disp": pretty_series(s), "color": st["color"],
                    "p": p, "cx": cx, "cy": cy, "is_left": idx_p == 0, "is_right": idx_p == len(fr) - 1,
                })

        # 第 4 层：自动聚类 + 零重叠引线标注关键点与线尾标签
        # 1) 将屏幕距离 < 14px 的多系列汇合点合并为一个清晰标注，避免叠字
        clusters = []
        used = [False] * len(front_nodes)
        for i, nd in enumerate(front_nodes):
            if used[i]:
                continue
            grp = [nd]
            used[i] = True
            for j in range(i + 1, len(front_nodes)):
                if not used[j] and math.hypot(nd["cx"] - front_nodes[j]["cx"], nd["cy"] - front_nodes[j]["cy"]) < 15.0:
                    grp.append(front_nodes[j])
                    used[j] = True
            clusters.append(grp)

        # 为每个簇构造简洁人话双行标签（主标题 + 副注）
        callouts = []
        for grp in clusters:
            ax = sum(g["cx"] for g in grp) / len(grp)
            ay = sum(g["cy"] for g in grp) / len(grp)
            if len(grp) >= 2:
                # 多组汇合点（如单路低并发）
                p0 = grp[0]["p"]
                conc_txt = pretty_conc(p0["concurrency"])
                spd_avg = sum(g["p"]["interactivity_p90"] for g in grp) / len(grp)
                val_avg = sum(g["p"][yk] for g in grp) / len(grp)
                l1 = f"{conc_txt}（{len(grp)} 组汇合）"
                l2 = f"约 {spd_avg:.0f} tok/s · {fmt(val_avg)}"
                col = INK
                prio = 0
            else:
                g = grp[0]
                p0 = g["p"]
                sc_txt = pretty_scenario(p0["scenario"])
                conc_txt = pretty_conc(p0["concurrency"], compact=True)
                l1 = f"{sc_txt} · {conc_txt}"
                l2 = f"{g['disp']} · {fmt(p0[yk])}"
                col = g["color"]
                prio = 1 if (g["is_left"] or g["is_right"]) else 2
            callouts.append({"ax": ax, "ay": ay, "l1": l1, "l2": l2, "color": col, "prio": prio, "grp": grp})

        # 障碍物列表：右上象限区 + 左下角标签 + 所有前沿点圆盘
        obstacles = [
            (zx - 6, zy - 4, zx + zw + 4, zy + zh + 6),
            (px0, py0 + ph - 38, px0 + 110, py0 + ph),
        ]
        for (ox, oy) in placed_dots:
            obstacles.append((ox - 10, oy - 10, ox + 10, oy + 10))

        # 按优先级与从左到右顺序放置每个引线标签，保证零重叠、零压线、零出界
        callouts.sort(key=lambda c_: (c_["prio"], c_["ax"]))
        placed_boxes = []
        for co in callouts:
            bw_c = max(est_width(co["l1"], 12.5), est_width(co["l2"], 11.2)) + 20
            bh_c = 42
            # 候选偏移方向（dx, dy）从紧凑到宽裕
            cands = [
                (18, -58), (-bw_c - 18, -58), (18, 22), (-bw_c - 18, 22),
                (-bw_c / 2, -66), (-bw_c / 2, 28),
                (26, -24), (-bw_c - 26, -24),
                (20, -96), (-bw_c - 20, -96), (20, 56), (-bw_c - 20, 56),
                (-bw_c / 2, 66), (48, 42), (-bw_c - 48, 42),
            ]
            best_rect, best_score = None, float("inf")
            for dx, dy in cands:
                rx1 = co["ax"] + dx
                ry1 = co["ay"] + dy
                rx2 = rx1 + bw_c
                ry2 = ry1 + bh_c
                # 强约束：必须在绘图区内
                if rx1 < px0 + 6 or rx2 > px0 + pw - 6 or ry1 < py0 + 6 or ry2 > py0 + ph - 6:
                    continue
                rect = (rx1, ry1, rx2, ry2)
                pen = 0.0
                for ob in obstacles:
                    if rects_overlap(rect, ob, pad=4):
                        pen += 5000.0
                for pb in placed_boxes:
                    if rects_overlap(rect, pb, pad=8):
                        pen += 8000.0
                for seg in frontier_segs:
                    if seg_hits_rect(seg[0], seg[1], rect, pad=5):
                        pen += 1200.0
                # 偏好距离锚点适中且靠上的位置
                dist = math.hypot((rx1 + rx2) / 2 - co["ax"], (ry1 + ry2) / 2 - co["ay"])
                pen += dist * 0.6
                if pen < best_score:
                    best_score = pen
                    best_rect = rect
            if best_rect is None:
                rx1 = min(max(co["ax"] + 16, px0 + 8), px0 + pw - bw_c - 8)
                ry1 = min(max(co["ay"] - 54, py0 + 8), py0 + ph - bh_c - 8)
                best_rect = (rx1, ry1, rx1 + bw_c, ry1 + bh_c)
            placed_boxes.append(best_rect)

            rx1, ry1, rx2, ry2 = best_rect
            # 计算引线终点（标签框最近边中点）
            tx = min(max(co["ax"], rx1 + 8), rx2 - 8)
            ty = ry2 if ry2 < co["ay"] else (ry1 if ry1 > co["ay"] else (ry1 + ry2) / 2)
            # 从锚点留出 8px 呼吸间隙再画细引线
            vx, vy = tx - co["ax"], ty - co["ay"]
            vlen = math.hypot(vx, vy) or 1.0
            sx_l = co["ax"] + vx / vlen * 9.0
            sy_l = co["ay"] + vy / vlen * 9.0
            body.append(f'<line x1="{sx_l:.1f}" y1="{sy_l:.1f}" x2="{tx:.1f}" y2="{ty:.1f}" stroke="{co["color"]}" stroke-width="1.2" stroke-opacity="0.72"/>')
            body.append(f'<circle cx="{tx:.1f}" cy="{ty:.1f}" r="2.2" fill="{co["color"]}"/>')
            # 清晰白底标签卡片 + 左侧色条
            body.append(f'<rect x="{rx1:.1f}" y="{ry1:.1f}" width="{bw_c:.1f}" height="{bh_c:.1f}" rx="3" fill="#FFFFFF" fill-opacity="0.96" stroke="{BORDER}" stroke-width="1"/>')
            body.append(f'<rect x="{rx1:.1f}" y="{ry1:.1f}" width="3" height="{bh_c:.1f}" rx="1" fill="{co["color"]}"/>')
            body.append(text(rx1 + 10, ry1 + 17, co["l1"], 12.2, INK, "bold"))
            body.append(text(rx1 + 10, ry1 + 34, co["l2"], 11.0, co["color"] if co["color"] != INK else INK2))

    # ---------------- 底部 2 行「读图指南」框 ----------------
    gy = HEADER_H + len(panels) * PANEL_H + 14
    body.append(f'<rect x="{PAD}" y="{gy}" width="{CW}" height="{GUIDE_H}" rx="4" fill="{BG_CARD}" stroke="{BORDER}" stroke-width="1"/>')
    body.append(f'<rect x="{PAD}" y="{gy}" width="4" height="{GUIDE_H}" rx="1" fill="{BG_HERO}"/>')
    body.append(f'<rect x="{PAD + 22}" y="{gy + 20}" width="68" height="22" rx="3" fill="{BG_HERO}"/>')
    body.append(text(PAD + 56, gy + 35, "读图指南", 12, "#FFFFFF", "bold", "middle"))
    unit_hint = "每美元产出" if yk == "tokens_per_usd" else "每 GPU 小时产出"
    body.append(text(PAD + 106, gy + 36, f"为何曲线向右下斜：低并发时单人极快但卡没吃满（靠右下）；高并发时卡吃满{unit_hint}暴涨，但单人变慢（靠左上）。", 13.5, INK))
    body.append(text(PAD + 106, gy + 66, "正式比赛时每条线代表一支队伍，曲线压在最右上方的队伍综合优化最强。", 13.5, INK2))

    return svg_wrap(W, H, body, title)


def pareto_md(points, series_key):
    L = ["# 横向帕累托前沿：测点表", "",
         "| 系列 | 场景 | 并发 | P90 交互速度 tok/s/user | 每 GPU 小时总 token | 每美元总 token | TTFT P90 ms | 成功率 % | 每美元前沿 |",
         "|---|---|---:|---:|---:|---:|---:|---:|---|"]
    by = {}
    for p in points:
        by.setdefault(p[series_key], []).append(p)
    for s, sp in by.items():
        fr = pareto_front(sp, "interactivity_p90", "tokens_per_usd")
        for p in sorted(sp, key=lambda p: (str(p["scenario"]), p["concurrency"] or 0)):
            L.append(f"| {s} | {p['scenario']} | {p['concurrency'] or '—'} | {p['interactivity_p90']} | {fmt(p['tokens_per_gpu_hour'])} | {fmt(p['tokens_per_usd'])} | {fmt(p['I02_p90'], 0)} | {p['I01']} | {'是' if p in fr else ''} |")
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- 入口

def cmd_card(a):
    cfg = json.load(open(a.config, encoding="utf-8"))
    card, points = build_card(a.run, cfg)
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "scorecard.json"), "w", encoding="utf-8") as f:
        json.dump(card, f, ensure_ascii=False, indent=1)
    with open(os.path.join(a.out, "points.json"), "w", encoding="utf-8") as f:
        json.dump(points, f, ensure_ascii=False, indent=1)
    with open(os.path.join(a.out, "scorecard.md"), "w", encoding="utf-8") as f:
        f.write(card_md(card, cfg))
    with open(os.path.join(a.out, "scorecard.svg"), "w", encoding="utf-8") as f:
        f.write(card_svg(card, cfg))
    c = card["core"]
    print(f"[得分卡] {card['team']}：合格 {c['qualified_runs']}/{c['total_runs']}，"
          f"合格任务数/GPU小时 {c['qualified_per_gpu_hour']}，"
          + "，".join(f"{card['tracks'][t]['name']} {card['tracks'][t]['tier']}" for t in TRACK_ORDER)
          + f"；推理测点 {len(points)} 个 → {a.out}")


def cmd_pareto(a):
    points = []
    for path in a.cards:
        d = os.path.dirname(os.path.abspath(path))
        pp = os.path.join(d, "points.json")
        points += json.load(open(pp, encoding="utf-8"))
    if a.scenarios:
        points = [p for p in points if p["scenario"] in a.scenarios]
    if a.configs:
        points = [p for p in points if p["config"] in a.configs]
    for p in points:
        p["series"] = p["team"] if a.series == "team" else (p["config"] if a.series == "config" else p["scenario"])
    os.makedirs(a.out, exist_ok=True)
    sub_dollar = a.subtitle or "每条折线代表该配置在「速度 vs 省钱」上的最优表现前沿"
    sub_gpuh = a.subtitle or "每条折线代表该配置在「速度 vs 省算力」上的最优表现前沿"
    with open(os.path.join(a.out, "pareto_dollar.svg"), "w", encoding="utf-8") as f:
        f.write(pareto_svg(points, "series", "tokens_per_usd", "每花 $1 算力处理的总 token 数（越往上越省钱 ↑）",
                           "GAAC 性价比前沿图", sub_dollar))
    with open(os.path.join(a.out, "pareto_gpuh.svg"), "w", encoding="utf-8") as f:
        f.write(pareto_svg(points, "series", "tokens_per_gpu_hour", "每张 GPU 每小时处理的总 token 数（越往上越省算力 ↑）",
                           "GAAC 算力产出前沿图", sub_gpuh))
    with open(os.path.join(a.out, "pareto.md"), "w", encoding="utf-8") as f:
        f.write(pareto_md(points, "series"))
    print(f"[帕累托] {len(points)} 个测点、{len(set(p['series'] for p in points))} 个系列 → {a.out}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    c = sp.add_parser("card", help="一次评测 → 单队得分卡")
    c.add_argument("--run", required=True, help="评测输入清单 JSON")
    c.add_argument("--config", default=DEFAULT_CONFIG)
    c.add_argument("--out", required=True)
    c.set_defaults(fn=cmd_card)
    p = sp.add_parser("pareto", help="多张得分卡 → 横向帕累托前沿图")
    p.add_argument("--cards", nargs="+", required=True, help="scorecard.json（同目录须有 points.json）")
    p.add_argument("--series", choices=["team", "config", "scenario"], default="team")
    p.add_argument("--scenarios", nargs="*", help="只画这些场景（负载组或赛道）")
    p.add_argument("--configs", nargs="*", help="只画这些测量源（按 label）")
    p.add_argument("--subtitle")
    p.add_argument("--out", required=True)
    p.set_defaults(fn=cmd_pareto)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
