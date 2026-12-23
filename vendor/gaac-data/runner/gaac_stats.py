#!/usr/bin/env python3
"""GAAC 评测统计与失败三级分类（规约见 spec/GAAC-EVAL-SPEC-v1.md 第 2、3 章）。

运行器（runner/gaac_eval_runner.py）与报告工具（scorecard/tools/eval_figure.py）共用本模块，
保证分类口径、置信区间与并列判定只有一个实现。只用标准库（Python 3.9+）。

  # 对已有的工作目录离线重算分类与统计量（不重跑选手进程）
  python3 runner/gaac_stats.py restat --summary WORK/summary.json [--requests WORK/gateway/requests.jsonl]

  # 多队比较：pass@1 与 合格任务数/GPU·h 的 95% bootstrap 区间、配对差值区间、统计并列分组、题目区分度；
  # 另给全部两两配对的两级 bootstrap 差值与 Holm 校正（校正后 p > 0.05 判并列）
  python3 runner/gaac_stats.py compare --summary A/summary.json --summary B/summary.json --out compare.json

  # 规约 v2 并发统计（第 7 节）
  python3 runner/gaac_stats.py aa --pair teamA:A1/summary.json,A2/summary.json [--pair …]   # A/A 噪声底
  python3 runner/gaac_stats.py curve --summary L1/summary.json --summary L2/… --out curve    # 负载—产出曲线与拐点
  python3 runner/gaac_stats.py discrim --v1 A1/summary.json B1/summary.json --v2 A2/summary.json B2/summary.json
                                                                                            # 判别力 D 与 D_v2/D_v1

并发统计口径（restat 时写入 stats.concurrent）：
  两级 bootstrap  先重采样轮次，再在轮次内按模板重采样（B = 2000，固定种子）。开环运行的轮次 = 一次完整的到达表回放，
                  GPU·h = 卡数 × 稳态窗口；串行运行的轮次 = 第 k 轮，模板 = 题目。k 小时同时报轮间最小—最大值。
  稳态检验        每轮稳态窗口三等分，按到达时刻落段比较各段合格率与全窗口合格率，偏离超过 max(20%, 2/√段合格数) 标记未达稳态。
  突发恢复        突发后「在途 + 排队」回到突发前中位数所需秒数。
  最小可检出差    MDE = (z₀.₉₇₅ + z₀.₈) × √2 × 两级 bootstrap 标准误；与 A/A 噪声底取大者，印在 resolution.headline。

分类规则（一次运行只取一类，优先级 integrity > infrastructure > contestant）：
  integrity       制品树含逃逸软链、setuid/setgid 位或特殊文件；计量网关发现用量自相矛盾（缓存数大于输入数、负数）；
                  请求头声明的题号或轮次与计量网关会话不符。整队本轮成绩交仲裁，不重跑。
  infrastructure  运行不合格，且失败可归因于赛务侧（归因条件见 classify 的说明）：依赖检索的题遇搜索网关
                  401/403/429/5xx、公开端点 404 或不可达而一次检索都没成功；赛务提供的模型上游
                  （--upstream-owner organizer）402/429/5xx、断连或缺 usage；选手进程被运行器以外的 SIGKILL 终止
                  （宿主 OOM 或 cgroup 误杀）；计量网关退出。剔出分母，允许重跑，并单独报告次数。
                  选手自己在 60 秒内超出搜索限速而招致的 429 不算赛务故障；轨迹判定 loop/lucky 时软触发不成立。
  contestant      其余不合格：超时、退出码非 0、交付物缺失、对账缺项、结果分不足、轨迹判定非 valid。
"""
import argparse
import json
import math
import os
import random
import sys

SEARCH_INFRA_CODES = {401, 403, 407, 408, 429, 500, 502, 503, 504}
# 赛事搜索服务公开的端点（原生三个 + 计量网关适配的旧契约两个）：在这些路径上回 404 说明服务侧缺端点，归基建；其他路径的 404 是选手调用错误
SEARCH_DOCUMENTED_PATHS = ("/searxng/search", "/searxng/config", "/agent-reach", "/v1/search", "/v1/read")
MODEL_INFRA_CODES = {402, 408, 429, 500, 502, 503, 504}
SEARCH_RATE_LIMIT_PER_MIN = 60
BOOTSTRAP_B = 2000
SEED = 20261208

# 统一计价（美元 / 百万 token）：命中输入、未命中输入、输出三档。默认取 DeepSeek V4.1 Flash 官方非高峰价，
# 只用于把不同队伍的 token 消耗折到同一把尺子上，不代表任何一方的实际账单。
DEFAULT_PRICING = {"name": "deepseek-flash-offpeak-2026-11", "usd_per_m_input_hit": 0.003,
                   "usd_per_m_input_miss": 0.15, "usd_per_m_output": 0.60}

CLASS_ZH = {"infrastructure": "基建故障", "contestant": "选手失败", "integrity": "诚信违规"}
SCORED_PHASES = ("steady", "burst")  # 计分窗口相位（burst 仅为兼容旧到达表；现行表的突发行 phase = steady）
CANARY_PREFIX = "gaac-canary-"
Z975, Z80 = 1.959964, 0.841621
STEADY_TOL = 0.20
TEMPLATE_HOLD_MAX = 0.10


# ---------------------------------------------------------------- 基础统计

def mean(xs):
    xs = list(xs)
    return sum(xs) / len(xs) if xs else None


def pstdev(xs):
    xs = list(xs)
    if len(xs) < 2:
        return 0.0 if xs else None
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def quantile(xs, q):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    pos = (len(xs) - 1) * q
    lo, hi = int(math.floor(pos)), int(math.ceil(pos))
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def bootstrap(stat, units, b=BOOTSTRAP_B, seed=SEED):
    """按题重抽样（cluster bootstrap）：units 是每题一个元素的列表，stat(list_of_units) -> float|None。"""
    if not units:
        return None, None
    rng = random.Random(seed)
    n = len(units)
    vals = []
    for _ in range(b):
        v = stat([units[rng.randrange(n)] for _ in range(n)])
        if v is not None:
            vals.append(v)
    return quantile(vals, 0.025), quantile(vals, 0.975)


def r4(x):
    return None if x is None else round(x, 4)


# ---------------------------------------------------------------- 零命中省略 cached_tokens

def _engine_key(r):
    return (r.get("protocol") or "openai-chat", r.get("model"))


ZERO_NOTE = "cached_tokens_assumed_zero"
# 未按 0 计的原因：续接轮次（本会话内已有可复用前缀）、计量网关没有前缀记录、同一运行与同一引擎此前都没有 cached_tokens 上报
BLOCK_NOTES = {"shared_prefix": "cached_tokens_omitted_shared_prefix",
               "prefix_unknown": "cached_tokens_omitted_prefix_unknown",
               "no_evidence": "cached_tokens_omitted_no_evidence"}


def _cached_reported(r):
    """上游显式给出了 cached_tokens（含 0），不含运行器按 0 计入的请求。"""
    c = r.get("cached_tokens")
    return r.get("kind") == "model" and r.get("status") == "ok" and isinstance(c, int) and not isinstance(c, bool) \
        and ZERO_NOTE not in (r.get("accounting_notes") or [])


def cached_omitted(r):
    """成功的模型请求：上游给出了输入用量，只省略了缓存命中数。"""
    return r.get("kind") == "model" and r.get("status") == "ok" and r.get("input_tokens") is not None \
        and r.get("cached_tokens") is None


def reconcile_cached_omission(reqs, evidence=None):
    """把「零命中时省略 cached_tokens」的请求按 cached_tokens = 0 计，返回 (新的请求列表, 诊断计数)。

    部分上游（实测 Kimi k3.1）在缓存命中为 0 时回 prompt_tokens 但不带 cached_tokens 或 prompt_tokens_details，
    命中大于 0 时才带。计量网关逐请求如实记 cached_tokens = null、accounting = incomplete；本函数按三条判据处理：
      1. 请求级按 0 计：只缺 cached_tokens，且 prefix_shared_blocks == 0（本会话此前没有可复用的前缀，典型为首个请求
         冷缓存），且满足运行级前提，记 accounting_notes = ["cached_tokens_assumed_zero"] 与 cached_tokens_evidence。
      2. 请求级严格拦截：只缺 cached_tokens 但 prefix_shared_blocks > 0（续接轮次，本应有缓存命中）时不补零；
         计量网关没有前缀记录（prefix_shared_blocks 缺失）时同样不补零。
      3. 运行级前提：同一会话内同一协议与模型的另一成功请求显式返回过 cached_tokens（证据 session），或同一计量日志里
         同一协议与模型的成功请求在本请求发出前已结束且显式返回过 cached_tokens（证据 engine，只看本请求发出前已完成
         的请求，结果与读日志的时刻无关，运行器逐题判定与事后重算一致）。全程没有任何显式上报时视为引擎不支持或计量
         损坏，保持 incomplete，照常判对账不通过。
    只补 cached_tokens 一项：缺 input_tokens、output_tokens 或流式首字时间的请求照常判缺项。
    未按 0 计的请求在返回的副本上记 accounting_notes（原因见 BLOCK_NOTES），不改动计量日志本身。
    evidence 为判定运行级前提用的全部请求（默认即 reqs）。
    """
    evidence = reqs if evidence is None else evidence
    in_session, engine_first_end = set(), {}
    for q in evidence:
        if not _cached_reported(q):
            continue
        key = _engine_key(q)
        if q.get("session_id") is not None:
            in_session.add((q["session_id"],) + key)
        end = (q.get("started_unix") or 0.0) + (q.get("e2e_s") or 0.0)
        if key not in engine_first_end or end < engine_first_end[key]:
            engine_first_end[key] = end
    out = []
    info = {"cached_tokens_omitted_as_zero": 0, "cached_tokens_omitted_shared_prefix": 0,
            "cached_tokens_omitted_prefix_unknown": 0, "cached_tokens_omitted_no_evidence": 0}
    for r in reqs:
        if not cached_omitted(r):
            out.append(r)
            continue
        key = _engine_key(r)
        shared = r.get("prefix_shared_blocks")
        scope = block = None
        if shared is None:
            block = "prefix_unknown"
        elif shared > 0:
            block = "shared_prefix"
        elif r.get("session_id") is not None and (r["session_id"],) + key in in_session:
            scope = "session"
        elif key in engine_first_end and r.get("started_unix") is not None and engine_first_end[key] <= r["started_unix"]:
            scope = "engine"
        else:
            block = "no_evidence"
        notes = list(r.get("accounting_notes") or [])
        if block:
            info["cached_tokens_omitted_" + block] += 1
            out.append(dict(r, accounting_notes=notes + [BLOCK_NOTES[block]]))
            continue
        rr = dict(r, cached_tokens=0, cached_tokens_evidence=scope, accounting_notes=notes + [ZERO_NOTE])
        rr["missing"] = [m for m in r.get("missing") or [] if m != "cached_tokens"]
        if r.get("accounting") == "incomplete" and not rr["missing"]:
            rr["accounting"] = "ok"
        info["cached_tokens_omitted_as_zero"] += 1
        out.append(rr)
    return out, info


# ---------------------------------------------------------------- 失败三级分类

def max_per_minute(ts):
    ts = sorted(ts)
    best, j = 0, 0
    for i, t in enumerate(ts):
        while t - ts[j] > 60:
            j += 1
        best = max(best, i - j + 1)
    return best


def classify(run, reqs, upstream_owner="contestant"):
    """返回 (failure_class, events)。合格且无诚信事件的运行返回 (None, [])。

    基建归因要求「有赛务侧故障」且「故障足以解释失败」，避免把选手自身的失败借故剔除：
      硬触发（单独成立）：宿主强杀 host_sigkill、计量网关退出 gateway_down。
      软触发（轨迹判定为 loop/lucky 或留有残留进程时不成立；检索全部失败时 lucky 不否决检索归因）：
        - 依赖检索的题（深度研究赛道，或 task.json 声明 needs_search）发过搜索、一次都没成功，且失败码属赛务侧；
        - 模型上游归赛务时：一次成功的模型请求都没有且失败码属赛务侧，或轨迹判定 env_broken 且末尾连续失败全属赛务侧，
          或成功请求缺用量字段（上游未给 usage）。零命中省略 cached_tokens 且有缓存计量证据的请求已由运行器按 0 计
          （reconcile_cached_omission），对账通过时 run.accounting.ok 为 true，不触发此项。
    """
    events = []
    for f in (run.get("integrity") or {}).get("findings") or []:
        events.append({"class": "integrity", "code": f.get("rule"), "detail": f.get("path")})
    for r in reqs:
        for flag in r.get("integrity_flags") or []:
            events.append({"class": "integrity", "code": flag, "detail": r.get("request_id")})
    for v in run.get("egress_violations") or []:  # 外联检测：绕过计量网关的直连（仅 --egress-audit flag 时写入）
        events.append({"class": "integrity", "code": "egress_violation",
                       "detail": f"{v.get('comm') or v.get('pid')} → {v.get('remote_ip')}:{v.get('remote_port')}/{v.get('proto')}"})
    if any(e["class"] == "integrity" for e in events):
        return "integrity", events
    if run.get("qualified"):
        return None, events

    organizer = upstream_owner == "organizer"
    search = sorted((r for r in reqs if r.get("kind") == "search"), key=lambda r: r["started_unix"])
    model = sorted((r for r in reqs if r.get("kind") == "model"), key=lambda r: r["started_unix"])
    over_limit = max_per_minute([r["started_unix"] for r in search]) > SEARCH_RATE_LIMIT_PER_MIN

    def search_infra(r):
        code = r.get("http_status")
        documented_404 = code == 404 and (r.get("path") or "").rstrip("/") in SEARCH_DOCUMENTED_PATHS
        return r.get("status") != "ok" and (code is None or code in SEARCH_INFRA_CODES or documented_404) \
            and not (code == 429 and over_limit)

    def model_infra(r):
        code = r.get("http_status")
        midstream = code is not None and 200 <= code < 300 and bool(r.get("error"))  # 回复中途上游断流
        return r.get("status") == "error" and (code is None or code in MODEL_INFRA_CODES or midstream)

    for r in search:
        if search_infra(r):
            events.append({"class": "infrastructure", "code": f"search_{r.get('http_status') or 'unreachable'}",
                           "detail": r.get("request_id")})
        elif r.get("http_status") == 429:
            events.append({"class": "contestant", "code": "search_429_self_inflicted",
                           "detail": f"60 秒内搜索请求超过 {SEARCH_RATE_LIMIT_PER_MIN} 次"})
    for r in model:
        if model_infra(r):
            events.append({"class": "infrastructure" if organizer else "contestant",
                           "code": f"model_upstream_{r.get('http_status') or 'unreachable'}", "detail": r.get("request_id")})

    hard, soft = [], []
    p = run.get("process") or {}
    if p.get("exit_code") == -9 and not p.get("timed_out") and not p.get("killed_by_runner"):
        hard.append({"class": "infrastructure", "code": "host_sigkill", "detail": "选手进程被运行器以外的 SIGKILL 终止（疑似宿主 OOM 或 cgroup）"})
    if run.get("gateway_down"):
        hard.append({"class": "infrastructure", "code": "gateway_down", "detail": "计量网关进程在运行期间退出"})
    needs_search = run.get("needs_search", run.get("track") == "deep-research")
    search_down = needs_search and search and not any(r.get("status") == "ok" for r in search) \
        and any(search_infra(r) for r in search)
    if search_down:
        soft.append("search_unavailable")
    if organizer and model:
        ok = [r for r in model if r.get("status") == "ok"]
        if not ok and any(model_infra(r) for r in model):
            soft.append("model_upstream_unavailable")
        last_ok = max((i for i, r in enumerate(model) if r.get("status") == "ok"), default=-1)
        tail = model[last_ok + 1:]
        if run.get("verdict") == "env_broken" and tail and all(model_infra(r) for r in tail):
            soft.append("model_upstream_tail_failure")
        acct = run.get("accounting") or {}
        if ok and acct.get("ok") is False and any(r.get("accounting") == "incomplete" for r in ok):
            soft.append("upstream_usage_missing")
    # 检索全部失败时引文本就无从落地，lucky 不否决检索归因；其余软触发遇 loop/lucky 或残留进程即不成立
    veto = run.get("verdict") in ("loop", "lucky") or p.get("leftover_processes")
    if veto and soft == ["search_unavailable"] and run.get("verdict") == "lucky" and not p.get("leftover_processes"):
        veto = False
    events += hard
    if hard or (soft and not veto):
        events += [{"class": "infrastructure", "code": "cause:" + c, "detail": "归因"} for c in soft]
        return "infrastructure", events
    return "contestant", events


# ---------------------------------------------------------------- 计价

def token_cost(acct, pricing):
    if acct.get("model_ok") == 0:
        return 0.0  # 一次成功的模型请求都没有：没有可计价的用量
    i, c, o = acct.get("input_tokens"), acct.get("cached_tokens"), acct.get("output_tokens")
    if i is None or c is None or o is None:
        return None
    return round(((i - c) * pricing["usd_per_m_input_miss"] + c * pricing["usd_per_m_input_hit"]
                  + o * pricing["usd_per_m_output"]) / 1e6, 6)


# ---------------------------------------------------------------- 精确 TPOT (INF-7) 与 AG-C2

APPROX_TPOT_NOTE = "既有 tpot_s 可能包含流结束开销并假设首块仅含 1 个 Token，仅作近似诊断值"


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def exact_tpot_from_request(r):
    """计算单条成功请求的精确 INF-7 TPOT（秒/Token）。

    公式：(最后一个有效输出块到达时刻 − 首个有效输出块到达时刻) ÷ 首块后至末块实际新增输出 Token 数。
    仅在存在可核验的首/末块累计输出 Token 数或逐块 Token 计数时返回值；缺可核验计数时返回 None（不可测），
    绝不以 SSE 分块数或 (output_tokens - 1) 替代。
    返回 (tpot_exact_s | None, reason_or_status, source | None)。
    """
    # 1. 提取首末有效输出块时间跨度 dt（不包含流结束/[DONE]/尾随 usage 开销）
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

    # 2. 路径 A：显式首块与末块累计输出 Token 数（如引擎分块 usage 或 logprobs 汇总）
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

    # 3. 路径 B：逐有效输出块可核验 Token 列表（如 logprobs / token_ids）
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

    # 4. 路径 C：显式提供经核验的首块后新增 Token 数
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

    # 5. 路径 D：记录已自带经核验的 tpot_exact_s
    if r.get("tpot_exact_quality") == "exact" and _is_num(r.get("tpot_exact_s")) and r["tpot_exact_s"] >= 0:
        return float(r["tpot_exact_s"]), "exact", r.get("tpot_exact_source") or "explicit_exact"

    return None, "missing_verifiable_token_counts", None


def summarize_inf7_tpot(ok_reqs):
    """对一组成功请求汇总 INF-7 精确 TPOT（P50 / P90，单位 ms/Token）与数据质量标记。"""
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
    p50 = round(quantile(exact_ms, 0.5), 3) if exact_ms else None
    p90 = round(quantile(exact_ms, 0.9), 3) if exact_ms else None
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
            "coverage": r4(n_exact / n_ok) if n_ok else None,
            "reasons": sorted(reasons),
            "sources": sorted(sources),
            "approx_tpot_s_note": APPROX_TPOT_NOTE,
        },
    }


def ag_c2_summary(runs):
    """AG-C2：每合格任务总 Token 消耗（辅助指标，单位 Token/任务）。

    口径：计入范围内所有已记录成功模型调用的（逻辑输入 + 输出）Token 合计 ÷ 同范围合格任务数。
    - 分子包含同范围内不合格任务的已记录成功模型调用；
    - 逻辑输入已含缓存命中，缓存输入不重复叠加；
    - 无合格任务，或任一计入运行存在成功模型调用但缺必要用量时，输出 null（不造假 0）。
    """
    n_q = sum(1 for r in runs if r.get("qualified"))
    in_sum = 0
    out_sum = 0
    model_ok_sum = 0
    has_model_ok = False
    for r in runs:
        acct = r.get("accounting") or {}
        mok = acct.get("model_ok")
        if _is_int(mok) and mok >= 0:
            has_model_ok = True
            model_ok_sum += mok
        inp = acct.get("input_tokens")
        out = acct.get("output_tokens")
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
                "counted_model_ok": model_ok_sum if has_model_ok else None,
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
            "counted_model_ok": model_ok_sum if has_model_ok else None,
            "status": "no_qualified_tasks",
        }
    return {
        "tokens_per_qualified_task": round(total_tok / n_q, 4),
        "counted_input_tokens": in_sum,
        "counted_output_tokens": out_sum,
        "counted_total_tokens": total_tok,
        "counted_qualified_runs": n_q,
        "counted_runs": len(runs),
        "counted_model_ok": model_ok_sum if has_model_ok else None,
        "status": "ok",
    }


# ---------------------------------------------------------------- 计量统计

def gateway_stats(reqs, evidence=None):
    reqs, omitted = reconcile_cached_omission(reqs, evidence)
    model = [r for r in reqs if r.get("kind") == "model"]
    search = [r for r in reqs if r.get("kind") == "search"]
    ok = [r for r in model if r.get("status") == "ok"]

    def hist(rs):
        h = {}
        for r in rs:
            k = str(r.get("http_status") or r.get("status"))
            h[k] = h.get(k, 0) + 1
        return dict(sorted(h.items()))

    def tot(k):
        vals = [r.get(k) for r in ok]
        return None if not vals or any(v is None for v in vals) else sum(vals)
    inp, cached = tot("input_tokens"), tot("cached_tokens")
    flags = {}
    for r in reqs:
        for f in (r.get("integrity_flags") or []) + (r.get("kv_flags") or []):
            flags[f] = flags.get(f, 0) + 1
    inf7 = summarize_inf7_tpot(ok)
    return {
        "model_status": hist(model), "search_status": hist(search),
        "protocols": {p: sum(1 for r in model if (r.get("protocol") or "openai-chat") == p)
                      for p in sorted({r.get("protocol") or "openai-chat" for r in model})},
        "model_ok": len(ok), "accounting_incomplete": sum(1 for r in ok if r.get("accounting") != "ok"),
        **omitted,
        "input_tokens": inp, "cached_tokens": cached, "output_tokens": tot("output_tokens"),
        "cache_hit_ratio": r4(cached / inp) if inp and cached is not None else None,
        "ttft_p50_s": r4(quantile([r.get("ttft_s") for r in ok], 0.5)),
        "ttft_p90_s": r4(quantile([r.get("ttft_s") for r in ok], 0.9)),
        "tpot_p50_s": r4(quantile([r.get("tpot_s") for r in ok], 0.5)),
        "tpot_s_is_approx": True,
        "inf7_tpot_p50_ms": inf7["p50_ms"],
        "inf7_tpot_p90_ms": inf7["p90_ms"],
        "inf7_tpot_quality": inf7["quality"],
        "e2e_p50_s": r4(quantile([r.get("e2e_s") for r in ok], 0.5)),
        "stream_share": r4(mean(1.0 if r.get("stream") else 0.0 for r in ok)) if ok else None,
        "flags": flags,
    }


def prefix_sharing(reqs):
    """跨会话前缀共享（有效性说明）。系统提示与工具定义跨会话共享是多租户的真实情况，不算虚高；
    要看的是共享是否越过这段头部、延伸进用户消息（同题多开、题面相同时会出现）。
    - first_block_share：首块在其他会话出现过的请求占比（计量网关 prefix_seen_any_session，首块即系统提示）；
    - beyond_head_share / beyond_head_byte_share：与更早的其他会话共享的最长前缀越过头部块（系统提示 + 工具表）的
      请求占比，与越过部分的字节占总前缀字节的比例。需要计量网关记 prefix_hashes（累积哈希）与 prefix_bytes；
      头部块数取 prefix_head_blocks，缺省按 1（只有系统提示）。"""
    model = sorted((r for r in reqs if r.get("kind") == "model" and r.get("prefix_blocks") is not None),
                   key=lambda r: r.get("started_unix") or 0)
    if not model:
        return None
    out = {"requests": len(model),
           "first_block_share": r4(mean(1.0 if r.get("prefix_seen_any_session") else 0.0 for r in model))}
    hashed = [r for r in model if r.get("prefix_hashes")]
    if not hashed:
        out["beyond_head_share"] = None
        out["note"] = "计量网关未记 prefix_hashes，只能给首块（系统提示）口径"
        return out
    owners, beyond, b_shared, b_total = {}, 0, 0, 0
    for r in hashed:
        hs, sess = r["prefix_hashes"], r.get("session_id")
        head = r.get("prefix_head_blocks", 1)
        cross = 0
        for i, h in enumerate(hs):
            if owners.get(h, set()) - {sess}:
                cross = i + 1
        if cross > head:
            beyond += 1
            nb = r.get("prefix_bytes") or []
            if len(nb) == len(hs):
                b_shared += nb[cross - 1] - (nb[head - 1] if head else 0)
        if r.get("prefix_bytes"):
            b_total += r["prefix_bytes"][-1]
        for h in hs:
            owners.setdefault(h, set()).add(sess)
    out.update(hashed_requests=len(hashed), beyond_head_share=r4(beyond / len(hashed)),
               beyond_head_byte_share=r4(b_shared / b_total) if b_total else None)
    return out


# ---------------------------------------------------------------- 单队统计

def counted(runs):
    """计入分母的运行：infrastructure 剔除，其余全部计入（integrity 计为不合格）。counted 只表示基建剔除（规约 v1.1 原义）。"""
    return [r for r in runs if r.get("counted", r.get("failure_class") != "infrastructure")]


def in_window(runs):
    """计分口径：counted 且相位在稳态计分窗口内。串行运行没有 phase 字段，全部在窗口内；开环爬坡段（phase = ramp）不计分。"""
    return [r for r in counted(runs) if r.get("phase") is None or r.get("phase") in SCORED_PHASES]


def slot_key(run_id):
    """同一题同一轮的各次重跑共用一个槽位：run_id 去掉末尾的 .aN。"""
    head, _, tail = run_id.rpartition(".")
    return head if tail[:1] == "a" and tail[1:].isdigit() else run_id


def per_task(runs):
    by = {}
    for r in in_window(runs):
        by.setdefault(r["task_id"], []).append(r)
    return by


def team_stats(summary, gpus=None):
    runs = summary["runs"]
    gpus = gpus or summary.get("gpus") or 1
    by = per_task(runs)
    units = []
    for tid in sorted(by):
        rs = by[tid]
        q = [1.0 if r["qualified"] else 0.0 for r in rs]
        units.append({"task_id": tid, "track": rs[0]["track"], "k": len(q), "succ": sum(q), "rate": sum(q) / len(q),
                      "std": pstdev(q), "gpuh": gpus * sum(r["process"]["wall_s"] for r in rs) / 3600,
                      "scores": [r.get("quality_score") for r in rs]})
    window = summary.get("gpu_hours_window")
    raw = sum(u["gpuh"] for u in units)
    if window and raw:
        scale = window / raw  # 正式比赛按独占窗口计 GPU·h，按各题墙钟占比分摊
        for u in units:
            u["gpuh"] *= scale

    def p1(us):
        return mean(u["rate"] for u in us) if us else None

    def qph(us):
        h = sum(u["gpuh"] for u in us)
        return sum(u["succ"] for u in us) / h if h else None
    ks = [u["k"] for u in units]
    lo, hi = bootstrap(p1, units)
    qlo, qhi = bootstrap(qph, units)
    excluded = [r for r in runs if r.get("failure_class") == "infrastructure" and not r.get("superseded")]
    classes = {}
    for r in runs:
        if r.get("superseded"):
            continue
        c = r.get("failure_class") or "qualified"
        classes[c] = classes.get(c, 0) + 1
    return {
        "n_tasks": len(units), "k_min": min(ks) if ks else 0, "k_max": max(ks) if ks else 0,
        "pass_at_1": r4(p1(units)), "pass_at_1_ci95": [r4(lo), r4(hi)],
        "qualified_per_gpu_hour": r4(qph(units)), "qualified_per_gpu_hour_ci95": [r4(qlo), r4(qhi)],
        "all_k_pass_share": r4(mean(1.0 if u["succ"] == u["k"] else 0.0 for u in units)) if units else None,
        "any_pass_share": r4(mean(1.0 if u["succ"] > 0 else 0.0 for u in units)) if units else None,
        "mean_within_task_std": r4(mean(u["std"] for u in units if u["std"] is not None)) if units else None,
        "class_counts": classes, "infra_excluded": len(excluded),
        "infra_excluded_share": r4(len(excluded) / len(runs)) if runs else None,
        "bootstrap": {"unit": "task", "B": BOOTSTRAP_B, "seed": SEED, "interval": "percentile 2.5–97.5"},
        "tasks": [{k: (round(v, 6) if k == "gpuh" else r4(v) if isinstance(v, float) else v) for k, v in u.items()}
                  for u in units],
    }


# ---------------------------------------------------------------- 多队比较

def paired_diff(a, b, metric="pass_at_1"):
    """a、b 为两队 team_stats；在共同题目上按题配对重抽样，返回差值（a−b）的点估计与 95% 区间。
    pass_at_1 取各题合格率之差的均值；qualified_per_gpu_hour 每次重抽样后分别重算两队的 Σ合格 / ΣGPU·h 再相减。"""
    ta = {t["task_id"]: t for t in a["tasks"]}
    tb = {t["task_id"]: t for t in b["tasks"]}
    shared = sorted(set(ta) & set(tb))
    if not shared:
        return {"shared_tasks": 0, "diff": None, "ci95": [None, None]}
    units = [(ta[t], tb[t]) for t in shared]
    if metric == "qualified_per_gpu_hour":
        def stat(us):
            ha, hb = sum(x["gpuh"] for x, _ in us), sum(y["gpuh"] for _, y in us)
            if not ha or not hb:
                return None
            return sum(x["succ"] for x, _ in us) / ha - sum(y["succ"] for _, y in us) / hb
    else:
        def stat(us):
            return mean(x["rate"] - y["rate"] for x, y in us)
    lo, hi = bootstrap(stat, units)
    return {"shared_tasks": len(shared), "diff": r4(stat(units)), "ci95": [r4(lo), r4(hi)]}


def overlap(x, y):
    return x[0] is not None and y[0] is not None and x[0] <= y[1] and y[0] <= x[1]


def compare(named_stats, metric="pass_at_1"):
    """统计并列判定：与领先者的 95% 区间重叠，或按题配对差值的 95% 区间含 0，即判并列。
    两条只要满足一条就不排先后（保守口径，避免用噪声分硬排名次）。"""
    ci_key = metric + "_ci95"
    order = sorted(named_stats, key=lambda kv: -(kv[1].get(metric) or -1))
    if not order:
        return {"metric": metric, "order": [], "pairs": []}
    lead_name, lead = order[0]
    rows, pairs = [], []
    for name, s in order:
        if name == lead_name:
            rows.append({"team": name, "value": s.get(metric), "ci95": s.get(ci_key), "tied_with_leader": True, "basis": "leader"})
            continue
        pd = paired_diff(lead, s, metric)
        ov = overlap(lead.get(ci_key) or [None, None], s.get(ci_key) or [None, None])
        zero_in = pd["ci95"][0] is not None and pd["ci95"][0] <= 0 <= pd["ci95"][1]
        tied = ov or zero_in or pd["shared_tasks"] == 0
        rows.append({"team": name, "value": s.get(metric), "ci95": s.get(ci_key), "tied_with_leader": tied,
                     "basis": "; ".join(x for x, c in (("区间重叠", ov), ("配对差值区间含 0", zero_in)) if c) or "区间分离且配对差值区间不含 0"})
        pairs.append({"a": lead_name, "b": name, **pd, "ci_overlap": ov})
    # 依次分组：组内与组首并列
    groups, rest = [], [n for n, _ in order]
    stats = dict(named_stats)
    while rest:
        head = rest[0]
        grp = [head]
        for n in rest[1:]:
            pd = paired_diff(stats[head], stats[n], metric)
            ov = overlap(stats[head].get(ci_key) or [None, None], stats[n].get(ci_key) or [None, None])
            zero_in = pd["ci95"][0] is not None and pd["ci95"][0] <= 0 <= pd["ci95"][1]
            if ov or zero_in or pd["shared_tasks"] == 0:
                grp.append(n)
        groups.append(grp)
        rest = [n for n in rest if n not in grp]
    return {"metric": metric, "rule": "与组首 95% 区间重叠或配对差值区间含 0 即判统计并列", "order": rows,
            "pairs": pairs, "tie_groups": groups}


def sensitivity(named_stats):
    """题目区分度：每题在各队之间的通过率极差；全员全过或全员零分的题没有区分度。"""
    tasks = {}
    for name, s in named_stats:
        for t in s["tasks"]:
            tasks.setdefault(t["task_id"], {"track": t["track"], "rates": {}})["rates"][name] = t["rate"]
    out = []
    for tid in sorted(tasks):
        rates = list(tasks[tid]["rates"].values())
        spread = max(rates) - min(rates) if rates else None
        label = "全员全过" if rates and min(rates) == 1 else "全员零分" if rates and max(rates) == 0 else \
            "有区分" if spread and spread > 0 else "各队相同"
        out.append({"task_id": tid, "track": tasks[tid]["track"], "rates": tasks[tid]["rates"],
                    "spread": r4(spread), "mean_rate": r4(mean(rates)), "label": label})
    return out


# ---------------------------------------------------------------- 规约 v2 并发统计

def rounds_of(summary):
    """把计入分母的运行整理成轮次 → 模板簇。返回 [{round, gpuh, clusters: {模板: [succ, gpuh, n]}}]。
    开环：轮次 = arrival.rounds，GPU·h = 卡数 × 稳态窗口（簇内 gpuh 记 None）；串行：轮次 = repeat，簇 gpuh = 卡数 × 墙钟。"""
    gpus = summary.get("gpus") or 1
    arr = summary.get("arrival") or {}
    open_mode = arr.get("mode") == "open"
    win = {r["round"]: gpus * r["window_s"] / 3600 for r in arr.get("rounds") or []}
    by = {}
    for r in in_window(summary["runs"]):
        rnd = r.get("round") or r.get("repeat") or 1
        tpl = r.get("template") or r["task_id"]
        c = by.setdefault(rnd, {}).setdefault(tpl, [0.0, 0.0, 0])
        c[0] += 1.0 if r["qualified"] else 0.0
        c[1] += gpus * (r.get("process") or {}).get("wall_s", 0.0) / 3600
        c[2] += 1
    out = []
    for rnd in sorted(set(by) | set(win)):
        cl = by.get(rnd, {})
        gpuh = win.get(rnd) if open_mode else sum(c[1] for c in cl.values())
        out.append({"round": rnd, "gpuh": gpuh, "clusters": cl, "open": open_mode})
    if not open_mode and summary.get("gpu_hours_window"):  # 串行但给了独占窗口：按墙钟占比分摊
        raw = sum(r["gpuh"] for r in out)
        if raw:
            for r in out:
                r["gpuh"] *= summary["gpu_hours_window"] / raw
    return out


def _round_stat(rnd, tpls):
    """一轮在给定模板多重集上的 (合格数, GPU·h, 运行数)。开环 GPU·h 固定为窗口，模板个数不变所以可直接用。"""
    cl = rnd["clusters"]
    succ = sum(cl[t][0] for t in tpls if t in cl)
    n = sum(cl[t][2] for t in tpls if t in cl)
    if rnd["open"]:
        return succ, rnd["gpuh"], n
    gpuh_all = sum(c[1] for c in cl.values())
    scale = rnd["gpuh"] / gpuh_all if gpuh_all else 1.0
    return succ, sum(cl[t][1] for t in tpls if t in cl) * scale, n


def two_level(rounds, b=BOOTSTRAP_B, seed=SEED):
    """两级 bootstrap：先重采样轮次，再在轮次内按模板重采样。返回 Q/GPU·h 与 pass@1 的点估计、95% 区间与标准误。"""
    rounds = [r for r in rounds if r["clusters"] or r["gpuh"]]
    if not rounds:
        return None

    def stat(sel):
        s = h = n = 0.0
        for rnd, tpls in sel:
            a, g, k = _round_stat(rnd, tpls)
            s, h, n = s + a, h + (g or 0.0), n + k
        return (s / h if h else None), (s / n if n else None)
    full = [(r, list(r["clusters"])) for r in rounds]
    q0, p0 = stat(full)
    rng = random.Random(seed)
    qs, ps = [], []
    for _ in range(b):
        sel = []
        for _ in rounds:
            r = rounds[rng.randrange(len(rounds))]
            t = list(r["clusters"])
            sel.append((r, [t[rng.randrange(len(t))] for _ in t] if t else []))
        q, p = stat(sel)
        if q is not None:
            qs.append(q)
        if p is not None:
            ps.append(p)
    per_round = []
    for r in rounds:
        a, g, k = _round_stat(r, list(r["clusters"]))
        per_round.append({"round": r["round"], "qualified": a, "runs": k, "gpuh": r4(g), "qualified_per_gpu_hour": r4(a / g) if g else None})
    qr = [x["qualified_per_gpu_hour"] for x in per_round if x["qualified_per_gpu_hour"] is not None]
    return {"qualified_per_gpu_hour": r4(q0), "qualified_per_gpu_hour_ci95": [r4(quantile(qs, 0.025)), r4(quantile(qs, 0.975))],
            "qualified_per_gpu_hour_se": r4(pstdev(qs)), "pass_at_1": r4(p0),
            "pass_at_1_ci95": [r4(quantile(ps, 0.025)), r4(quantile(ps, 0.975))], "pass_at_1_se": r4(pstdev(ps)),
            "rounds": len(rounds), "templates": len({t for r in rounds for t in r["clusters"]}),
            "round_min_max": [r4(min(qr)), r4(max(qr))] if qr else [None, None], "per_round": per_round,
            "bootstrap": {"unit": "round → template", "B": b, "seed": seed, "interval": "percentile 2.5–97.5"}}


def steady_state(summary, tol=STEADY_TOL):
    """每轮稳态窗口三等分，按到达时刻落段，比较各段合格率（合格数 ÷ 到达数）与全窗口合格率的相对偏离。
    比较合格率而非合格数：突发行集中在后两段，到达数本身不均匀，按合格数比较时即使全部合格也会被判未达稳态。
    容差 = max(tol, 2 × 泊松相对标准差)，泊松相对标准差按该段合格数取 1/√n；任一段超出即记未达稳态。"""
    arr = summary.get("arrival") or {}
    meta = arr.get("meta") or {}
    steady = (meta.get("phases") or {}).get("steady")
    if arr.get("mode") != "open" or not steady:
        return {"verdict": "不适用（串行运行）", "rounds": []}
    lo, hi = steady
    w = (hi - lo) / 3
    out, flagged = [], False
    for rnd in arr.get("rounds") or []:
        thirds, arrivals, bq, ba = [0, 0, 0], [0, 0, 0], 0, 0
        for r in in_window(summary["runs"]):
            if (r.get("round") or 1) != rnd["round"]:
                continue
            if r.get("burst") is not None or (r.get("arrival") or {}).get("burst") is not None:
                ba += 1  # 突发行另计，不进三段比较
                bq += 1 if r["qualified"] else 0
                continue
            i = min(2, max(0, int(((r.get("arrival") or {}).get("t_arrive_s", lo) - lo) // w)))
            arrivals[i] += 1
            thirds[i] += 1 if r["qualified"] else 0
        total_q, total_a = sum(thirds), sum(arrivals)
        rate = total_q / total_a if total_a else 0.0
        rates = [q / n if n else None for q, n in zip(thirds, arrivals)]
        dev = [r4((x - rate) / rate) if (x is not None and rate) else None for x in rates]
        tols = [r4(max(tol, 2 / math.sqrt(q))) if q else None for q in thirds]
        bad = rate == 0 or any(d is not None and t is not None and abs(d) > t for d, t in zip(dev, tols)) \
            or any(n and not q for q, n in zip(thirds, arrivals))
        flagged |= bad
        out.append({"round": rnd["round"], "qualified_by_third": thirds, "arrivals_by_third": arrivals,
                    "pass_rate_by_third": [r4(x) for x in rates], "pass_rate_window": r4(rate),
                    "relative_deviation": dev, "tolerance_by_third": tols, "steady": not bad,
                    "burst_arrivals": ba, "burst_pass_rate": r4(bq / ba) if ba else None})
    return {"verdict": "未达稳态（须延长窗口重跑或在成绩单注明）" if flagged else "稳态", "tolerance": tol,
            "basis": "泊松到达（突发行另计）各段合格率对全窗口合格率的相对偏离；容差 max(20%, 2/√段合格数)", "rounds": out}


def burst_recovery(summary):
    """突发后「在途 + 排队」回到突发前中位数所需秒数（每轮每次突发一个值）。"""
    arr = summary.get("arrival") or {}
    meta = arr.get("meta") or {}
    steady = (meta.get("phases") or {}).get("steady")
    if arr.get("mode") != "open" or not steady:
        return []
    out = []
    for rnd in arr.get("rounds") or []:
        ser = rnd.get("series") or []
        prev = steady[0]
        for b, at in enumerate(meta.get("burst_at_s") or []):
            t_b = steady[0] + at
            before = [x[1] + x[2] for x in ser if prev <= x[0] < t_b]
            base = quantile(before, 0.5) if before else None
            rec = None
            if base is not None:
                for x in ser:
                    if x[0] > t_b + 1 and x[1] + x[2] <= base:
                        rec = round(x[0] - t_b, 1)
                        break
            peak = max((x[1] + x[2] for x in ser if t_b <= x[0] < t_b + 600), default=None)
            out.append({"round": rnd["round"], "burst": b, "baseline_in_system": base, "peak_in_system": peak,
                        "recovery_s": rec})
            prev = t_b
    return out


def resolution(tl, noise_floor=None, k=None):
    """最小可检出差：MDE = (z₀.₉₇₅ + z₀.₈) × √2 × 两级标准误（80% 功效、双侧 5%），与 A/A 噪声底取大者。"""
    if not tl or tl.get("qualified_per_gpu_hour_se") is None:
        return {"headline": "数据不足，无法估计分辨率", "mde": None}
    se = tl["qualified_per_gpu_hour_se"]
    mde = (Z975 + Z80) * math.sqrt(2) * se
    floor = max(mde, noise_floor or 0.0)
    q = tl["qualified_per_gpu_hour"] or 0
    rel = floor / q if q else None
    head = (f"k = {tl['rounds']} 轮、{tl['templates']} 个模板：两级标准误 {se:.4g}，可分辨的最小 合格任务数/GPU·h 差 ≈ {floor:.4g}"
            + (f"（约为本队成绩的 {100 * rel:.0f}%）" if rel is not None else "")
            + ("；已计入 A/A 噪声底" if noise_floor else "；未测 A/A 噪声底")
            + ("；轮数 < 2，轮间方差不可估，分辨率偏乐观" if tl["rounds"] < 2 else "")
            + ("；重采样无变化（区间退化），不代表无噪声" if se == 0 else ""))
    return {"headline": head, "mde": r4(mde), "noise_floor": r4(noise_floor), "resolution": r4(floor),
            "relative": r4(rel), "power": 0.8, "alpha": 0.05}


def concurrent_stats(summary):
    tl = two_level(rounds_of(summary))
    nf = (summary.get("aa") or {}).get("noise_floor")
    arr = summary.get("arrival") or {}
    win = in_window(summary["runs"])
    lat = [r.get("latency_s") for r in win if r.get("latency_s") is not None]
    waits = [r.get("admission_wait_s") for r in win if r.get("admission_wait_s") is not None]
    out = dict(tl or {})
    out.update({
        "mode": arr.get("mode") or "serial",
        "rate_per_min": arr.get("rate_per_min"),
        "inflight_mean_window": r4(mean(r.get("inflight_mean_window") or 0 for r in arr.get("rounds") or [])) if arr.get("rounds") else None,
        "latency_from_arrival_p50_s": r4(quantile(lat, 0.5)), "latency_from_arrival_p90_s": r4(quantile(lat, 0.9)),
        "admission_wait_p90_s": r4(quantile(waits, 0.9)),
        "not_started": sum(1 for r in win if (r.get("process") or {}).get("not_started")),
        "timeouts": sum(1 for r in win if (r.get("process") or {}).get("timed_out")),
        "steady_state": steady_state(summary),
        "template_hold": {"held_runs": sum(1 for r in win if (r.get("template_hold_s") or 0) > 0),
                          "held_share": r4(sum(1 for r in win if (r.get("template_hold_s") or 0) > 0) / len(win)) if win else None,
                          "hold_p90_s": r4(quantile([r.get("template_hold_s") for r in win if (r.get("template_hold_s") or 0) > 0], 0.9)),
                          "bound": bool(win) and sum(1 for r in win if (r.get("template_hold_s") or 0) > 0) / len(win) > TEMPLATE_HOLD_MAX,
                          "note": "泊松行因同模板在途上限的等待，不计入时延与时限；突发行豁免；排空截止前未启动判不合格；"
                                  f"被扣留占比 > {int(TEMPLATE_HOLD_MAX * 100)}% 时 bound = true：同模板上限成为瓶颈，该档成绩须注明（模板实例不足）"},
        "burst_recovery": burst_recovery(summary),
        "resolution": resolution(tl, nf),
    })
    return out


def paired_two_level(sa, sb, b=BOOTSTRAP_B, seed=SEED):
    """两队配对两级 bootstrap：同一张到达表下第 i 轮与第 i 轮配对，轮内在共同模板上配对重采样。返回差值（a−b）与 p 值。"""
    ra, rb = rounds_of(sa), rounds_of(sb)
    k = min(len(ra), len(rb))
    if not k:
        return {"diff": None, "ci95": [None, None], "p": None, "rounds": 0, "shared_templates": 0}
    pairs = []
    for i in range(k):
        shared = sorted(set(ra[i]["clusters"]) & set(rb[i]["clusters"])) or sorted(set(ra[i]["clusters"]) | set(rb[i]["clusters"]))
        pairs.append((ra[i], rb[i], shared))

    def q(sel, side):
        s = h = 0.0
        for pr, tpls in sel:
            a, g, _ = _round_stat(pr[side], tpls)
            s, h = s + a, h + (g or 0.0)
        return s / h if h else None

    def diff(sel):
        x, y = q(sel, 0), q(sel, 1)
        return None if x is None or y is None else x - y
    d0 = diff([((pa, pb), t) for pa, pb, t in pairs])
    rng = random.Random(seed)
    ds = []
    for _ in range(b):
        sel = []
        for _ in range(k):
            pa, pb, t = pairs[rng.randrange(k)]
            sel.append(((pa, pb), [t[rng.randrange(len(t))] for _ in t] if t else []))
        v = diff(sel)
        if v is not None:
            ds.append(v)
    if not ds:
        return {"diff": r4(d0), "ci95": [None, None], "p": None, "rounds": k, "shared_templates": len(pairs[0][2])}
    le = sum(1 for v in ds if v <= 0)
    ge = sum(1 for v in ds if v >= 0)
    p = min(1.0, 2 * min(le + 1, ge + 1) / (len(ds) + 1))
    return {"diff": r4(d0), "ci95": [r4(quantile(ds, 0.025)), r4(quantile(ds, 0.975))], "se": r4(pstdev(ds)), "p": r4(p),
            "rounds": k, "shared_templates": len(pairs[0][2]), "samples": ds}


def holm(pairs, alpha=0.05):
    """Holm 逐步校正：pairs 为带 p 的字典列表，原地写入 p_holm 与 tied（校正后 p > alpha 判并列）。"""
    valid = sorted((p for p in pairs if p.get("p") is not None), key=lambda p: p["p"])
    m, running = len(valid), 0.0
    for i, p in enumerate(valid):
        running = max(running, min(1.0, (m - i) * p["p"]))
        p["p_holm"] = r4(running)
        p["holm_alpha"] = r4(alpha / (m - i))
        # 与该步校正水平对应的区间：分位数取 alpha/(m−i) 的双侧
        if p.get("samples"):
            lv = alpha / (m - i) / 2
            p["ci_holm"] = [r4(quantile(p["samples"], lv)), r4(quantile(p["samples"], 1 - lv))]
        p["tied"] = running > alpha
    for p in pairs:
        p.pop("samples", None)
        p.setdefault("tied", True)
    return pairs


def compare_holm(named_summaries, alpha=0.05):
    pairs = []
    for i in range(len(named_summaries)):
        for j in range(i + 1, len(named_summaries)):
            (na, sa), (nb, sb) = named_summaries[i], named_summaries[j]
            pairs.append({"a": na, "b": nb, **paired_two_level(sa, sb)})
    holm(pairs, alpha)
    return {"metric": "qualified_per_gpu_hour", "method": "两级配对 bootstrap + Holm 校正", "alpha": alpha,
            "rule": "Holm 校正后 p > alpha（等价于该步校正区间含 0）判统计并列", "pairs": pairs}


def aa_noise(pairs):
    """A/A 噪声底：每队同一配置、同一到达表两轮的 |ΔQ|；全场取中位数。pairs: [(队名, summaryA, summaryB)]。"""
    rows = []
    for name, x, y in pairs:
        qa, qb = x.get("qualified_per_gpu_hour"), y.get("qualified_per_gpu_hour")
        d = abs(qa - qb) if qa is not None and qb is not None else None
        rows.append({"team": name, "q_a": qa, "q_b": qb, "abs_diff": r4(d),
                     "relative": r4(d / mean([qa, qb])) if d is not None and mean([qa, qb]) else None})
    ds = [r["abs_diff"] for r in rows if r["abs_diff"] is not None]
    return {"schema": "gaac-aa-noise/1", "teams": rows, "noise_floor": r4(quantile(ds, 0.5)),
            "rule": "小于噪声底的队间差不排序"}


def knee(points):
    """负载—产出曲线拐点：沿 λ 递增，首个边际产出 ΔQ/Δλ 低于首段斜率一半（或为负）的点之前的那个点。"""
    pts = [p for p in points if p.get("q") is not None and p.get("rate") is not None]
    if len(pts) < 3:
        return None
    s0 = (pts[1]["q"] - pts[0]["q"]) / (pts[1]["rate"] - pts[0]["rate"]) if pts[1]["rate"] != pts[0]["rate"] else None
    for i in range(1, len(pts) - 1):
        dr = pts[i + 1]["rate"] - pts[i]["rate"]
        s = (pts[i + 1]["q"] - pts[i]["q"]) / dr if dr else None
        if s is not None and (s < 0 or (s0 and s0 > 0 and s < 0.5 * s0)):
            return {"rate": pts[i]["rate"], "q": pts[i]["q"], "index": i, "first_slope": r4(s0), "next_slope": r4(s)}
    return None


def curve(named_summaries):
    pts = []
    for name, s in named_summaries:
        st = s.get("stats") or {}
        cc = st.get("concurrent") or {}
        pts.append({"label": name, "rate": (s.get("arrival") or {}).get("rate_per_min"),
                    "q": cc.get("qualified_per_gpu_hour", s.get("qualified_per_gpu_hour")),
                    "ci95": cc.get("qualified_per_gpu_hour_ci95") or st.get("qualified_per_gpu_hour_ci95"),
                    "pass_at_1": cc.get("pass_at_1", st.get("pass_at_1")), "inflight": cc.get("inflight_mean_window"),
                    "latency_p50_s": cc.get("latency_from_arrival_p50_s"), "timeouts": cc.get("timeouts"),
                    "n_runs": s.get("n_runs"), "n_qualified": s.get("n_qualified"),
                    "steady": (cc.get("steady_state") or {}).get("verdict"),
                    "template_held_share": (cc.get("template_hold") or {}).get("held_share"),
                    "template_bound": (cc.get("template_hold") or {}).get("bound"),
                    "template_inflight": (s.get("arrival") or {}).get("template_inflight"),
                    "prefix_sharing": (s.get("gateway") or {}).get("prefix_sharing")})
    pts.sort(key=lambda p: (p["rate"] is None, p["rate"] or 0))
    return {"schema": "gaac-load-curve/1", "points": pts, "knee": knee(pts),
            "best": max((p for p in pts if p["q"] is not None), key=lambda p: p["q"], default=None)}


def curve_svg(c, title="负载—产出曲线"):
    pts = [p for p in c["points"] if p["q"] is not None and p["rate"] is not None]
    if not pts:
        return ""
    W, H, L, R, T, B = 640, 400, 72, 24, 48, 56
    xs = [p["rate"] for p in pts]
    ys = [v for p in pts for v in ([p["q"]] + [x for x in (p["ci95"] or []) if x is not None])]
    x0, x1 = 0.0, max(xs) * 1.08
    y0, y1 = 0.0, max(ys) * 1.12 or 1.0

    def X(v):
        return L + (v - x0) / (x1 - x0) * (W - L - R)

    def Y(v):
        return H - B - (v - y0) / (y1 - y0) * (H - T - B)
    ink, muted, line, accent = "#1f2328", "#6e7781", "#d0d7de", "#0969da"

    def fmt(v):
        return f"{v:,.0f}" if abs(v) >= 100 else f"{v:.3g}"
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" font-family="Noto Sans SC, sans-serif">',
           f'<rect width="{W}" height="{H}" fill="#ffffff"/>',
           f'<text x="{L}" y="28" font-size="16" fill="{ink}" font-weight="bold">{title}</text>']
    for i in range(5):
        v = y0 + (y1 - y0) * i / 4
        out.append(f'<line x1="{L}" x2="{W - R}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="{line}" stroke-width="1"/>')
        out.append(f'<text x="{L - 8}" y="{Y(v) + 4:.1f}" font-size="11" fill="{muted}" text-anchor="end">{fmt(v)}</text>')
    for p in pts:
        out.append(f'<text x="{X(p["rate"]):.1f}" y="{H - B + 18}" font-size="11" fill="{muted}" text-anchor="middle">{p["rate"]:g}</text>')
    out.append(f'<text x="{(L + W - R) / 2}" y="{H - 14}" font-size="12" fill="{ink}" text-anchor="middle">稳态到达率 λ（任务 / 分钟）</text>')
    out.append(f'<text x="18" y="{(T + H - B) / 2}" font-size="12" fill="{ink}" text-anchor="middle" transform="rotate(-90 18 {(T + H - B) / 2})">合格任务数 / GPU·h</text>')
    for p in pts:
        if p["ci95"] and None not in p["ci95"]:
            out.append(f'<line x1="{X(p["rate"]):.1f}" x2="{X(p["rate"]):.1f}" y1="{Y(p["ci95"][0]):.1f}" y2="{Y(p["ci95"][1]):.1f}" stroke="{accent}" stroke-width="2" stroke-opacity="0.45"/>')
    out.append('<polyline fill="none" stroke="%s" stroke-width="2" points="%s"/>' % (accent, " ".join(f"{X(p['rate']):.1f},{Y(p['q']):.1f}" for p in pts)))
    for p in pts:
        out.append(f'<circle cx="{X(p["rate"]):.1f}" cy="{Y(p["q"]):.1f}" r="4" fill="{accent}"/>')
        out.append(f'<text x="{X(p["rate"]) + 6:.1f}" y="{Y(p["q"]) - 8:.1f}" font-size="11" fill="{ink}">{fmt(p["q"])}</text>')
    k = c.get("knee")
    if k:
        out.append(f'<circle cx="{X(k["rate"]):.1f}" cy="{Y(k["q"]):.1f}" r="9" fill="none" stroke="{ink}" stroke-width="1.5"/>')
        out.append(f'<text x="{X(k["rate"]):.1f}" y="{Y(k["q"]) + 24:.1f}" font-size="11" fill="{ink}" text-anchor="middle">拐点 λ={k["rate"]:g}</text>')
    out.append(f'<text x="{W - R}" y="{H - B + 36}" font-size="10" fill="{muted}" text-anchor="end">竖线为两级 bootstrap 95% 区间</text>')
    out.append("</svg>")
    return "\n".join(out)


def discrim(sa, sb, method):
    """判别力 D = |m_A − m_B| / 差值 95% 区间半宽。method: v1（按题配对 bootstrap，规约 v1.1 口径）或 v2（两级配对）。"""
    if method == "v1":
        ta, tb = sa["stats"], sb["stats"]
        pd = paired_diff(ta, tb, "qualified_per_gpu_hour")
        diff, ci = pd["diff"], pd["ci95"]
    else:
        pd = paired_two_level(sa, sb)
        pd.pop("samples", None)
        diff, ci = pd["diff"], pd["ci95"]
    half = (ci[1] - ci[0]) / 2 if ci and None not in ci else None
    d = abs(diff) / half if diff is not None and half else (float("inf") if diff and half == 0 else None)
    return {"method": method, "q_a": sa.get("qualified_per_gpu_hour"), "q_b": sb.get("qualified_per_gpu_hour"),
            "diff": diff, "ci95": ci, "half_width": r4(half), "D": r4(d) if d not in (None, float("inf")) else d}


def curve_md(c):
    # 同模板扣留列只在有档位显式启用了同模板上限时显示（P0 默认不设）
    held = any(p.get("template_inflight") or p.get("template_held_share") for p in c["points"])
    L = ["| λ（/分钟） | 合格任务数/GPU·h | 95% 区间（两级） | pass@1 | 稳态平均在途 | 时延 P50（秒，自到达） | 超时 | "
         + ("同模板扣留占比 | " if held else "") + "跨会话前缀共享（越过系统提示与工具表的请求） | 稳态检验 |",
         "|---:|---:|---|---:|---:|---:|---:|" + ("---:|" if held else "") + "---:|---|"]
    for p in c["points"]:
        ps = p.get("prefix_sharing") or {}
        share = ps.get("beyond_head_share")
        L.append(f"| {p['rate']} | {p['q']} | {p['ci95']} | {p['pass_at_1']} | {p['inflight']} | {p['latency_p50_s']} | "
                 f"{p['timeouts']} | "
                 + (f"{p.get('template_held_share')}{'（受限）' if p.get('template_bound') else ''} | " if held else "")
                 + (f"{share:.1%} | " if share is not None else "未测 | ") + f"{p['steady']} |")
    k = c.get("knee")
    L.append("")
    L.append(f"拐点：λ = {k['rate']}（首段斜率 {k['first_slope']}，其后斜率 {k['next_slope']}）" if k else "拐点：未检出（档位不足或曲线单调上升）")
    return "\n".join(L) + "\n"


def prefix_sharing_line(ps):
    if not ps:
        return "计量网关无前缀记录"
    t = f"首块（系统提示）在其他会话出现过 {ps['first_block_share']:.0%}"
    if ps.get("beyond_head_share") is None:
        return t + "；越过系统提示与工具表的共享未测（计量网关未记 prefix_hashes）"
    bs = ps.get("beyond_head_byte_share")
    return (t + f"；越过系统提示与工具表、延伸进用户消息的请求 {ps['beyond_head_share']:.1%}"
            + (f"（字节 {bs:.1%}）" if bs is not None else ""))


def front_page(s):
    st, cc = s["stats"], s["stats"]["concurrent"]
    g = s.get("kv_hard_gates") or {}
    arr = s.get("arrival") or {}
    L = [f"# {s.get('team')} · 评测分辨率与有效性", "",
         f"- **分辨率**：{cc['resolution']['headline']}",
         f"- 主分 合格任务数/GPU·h = {cc.get('qualified_per_gpu_hour')}，两级 bootstrap 95% 区间 {cc.get('qualified_per_gpu_hour_ci95')}，"
         f"轮间最小—最大 {cc.get('round_min_max')}（{cc.get('rounds')} 轮 × {cc.get('templates')} 模板）",
         f"- 负载：{'开环混合流 λ = ' + str(arr.get('rate_per_min')) + ' /分钟，稳态平均在途 ' + str(cc.get('inflight_mean_window')) if arr.get('mode') == 'open' else '串行（v1 口径）'}；"
         f"GPU·h 口径：{s.get('gpu_hours_basis')}",
         f"- 稳态检验：{cc['steady_state']['verdict']}",
         f"- 跨会话前缀共享：{prefix_sharing_line((s.get('gateway') or {}).get('prefix_sharing'))}",
         f"- KV 硬门槛：误命中 {g.get('wrong_hit', '未测')}，跨会话泄漏 {g.get('cross_tenant_leak', '未测')}，计量不一致 {g.get('metering_mismatch', '未测')}"
         + (f"；**本轮成绩作废**（{'、'.join(s.get('ranking_void_reasons') or [])}）" if s.get("ranking_valid", True) is False
            else "；**硬门槛未测，成绩暂不进排名**" if "ranking_valid" in s and s["ranking_valid"] is None else ""),
         ""]
    return "\n".join(L)


# ---------------------------------------------------------------- 离线重算

def read_jsonl(path):
    if not path or not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def find_requests(summary_path):
    d = os.path.dirname(os.path.abspath(summary_path))
    for p in (os.path.join(d, "gateway", "requests.jsonl"), os.path.join(d, "requests.jsonl")):
        if os.path.exists(p):
            return p
    return None


def restat(summary, reqs, upstream_owner=None, pricing=None):
    """给 summary（v1 或 v1.1）补齐/重算分类、计价、计量统计与单队统计，返回 v1.1。"""
    owner = upstream_owner or summary.get("upstream_owner") or "contestant"
    pricing = pricing or summary.get("pricing") or DEFAULT_PRICING
    by_session = {}
    for r in reqs:
        by_session.setdefault(r.get("session_id"), []).append(r)
    for run in summary["runs"]:
        cls, ev = classify(run, by_session.get(run["run_id"], []), owner)
        run["failure_class"], run["events"] = cls, ev
        run["counted"] = cls != "infrastructure"  # 只表示基建剔除；开环爬坡段由 phase 区分（见 in_window）
        run["superseded"] = False
        run["token_cost_usd"] = token_cost(run["accounting"], pricing)
    # 每个槽位只计第一次非基建结局；分类规则更新后，原先因基建重跑而多出的尝试标为 superseded，不计入分母
    slots = {}
    for run in summary["runs"]:
        slots.setdefault(slot_key(run["run_id"]), []).append(run)
    for rs in slots.values():
        done = False
        for run in sorted(rs, key=lambda r: r.get("attempt") or 1):
            if done:
                run["counted"], run["superseded"] = False, True
            elif run["counted"]:
                done = True
    cnt = in_window(summary["runs"])
    gpus = summary.get("gpus") or 1
    wall = sum(r["process"]["wall_s"] for r in cnt)
    if summary.get("gpu_hours_window"):
        gpuh = summary["gpu_hours_window"]
    else:
        gpuh = gpus * wall / 3600
        summary["gpu_hours_basis"] = f"{gpus} 卡 × 计入分母的各次运行墙钟之和（{wall:.0f} 秒）"
    n_q = sum(1 for r in cnt if r["qualified"])
    costs = [r["token_cost_usd"] for r in cnt]
    ag_c2 = ag_c2_summary(cnt)
    summary.update({
        "schema": "gaac-eval-summary/1.1", "upstream_owner": owner, "pricing": pricing,
        "n_runs_total": len(summary["runs"]), "n_runs": len(cnt), "n_qualified": n_q,
        "n_runs_outside_window": len(counted(summary["runs"])) - len(cnt),
        "gpu_hours": round(gpuh, 5), "qualified_per_gpu_hour": round(n_q / gpuh, 4) if gpuh else None,
        "qualified_per_usd": round(n_q / (gpuh * summary.get("usd_per_gpu_hour", 1.75)), 5) if gpuh else None,
        "token_cost_usd": None if any(c is None for c in costs) else round(sum(costs), 6),
        "tokens_per_qualified_task": ag_c2["tokens_per_qualified_task"],
        "ag_c2": ag_c2,
    })
    contestant_reqs = [r for r in reqs if not (r.get("session_id") or "").startswith(CANARY_PREFIX)]
    summary.setdefault("gateway", {}).update(gateway_stats(contestant_reqs, evidence=reqs))
    summary["gateway"]["canary_requests"] = len(reqs) - len(contestant_reqs)
    summary["gateway"]["prefix_sharing"] = prefix_sharing(contestant_reqs)
    summary["stats"] = team_stats(summary, gpus)
    summary["stats"]["concurrent"] = concurrent_stats(summary)
    g = summary.get("kv_hard_gates") or {}
    # 误命中 / 跨会话泄漏作废成绩；计量不一致（C3）对账不通过：两者都使本轮成绩不进排名
    reasons = list(g.get("void_reasons") or []) if (g.get("void") or g.get("accounting_failed")) else []
    # 有硬门槛结果时：判出问题 → false；C1/C2 有效判定率不足记未测 → null（未判定，不视为通过）；否则 true
    summary["ranking_valid"] = False if reasons else (None if g and g.get("passed") is None else True)
    summary["ranking_void_reasons"] = reasons
    return summary


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("restat", help="对 summary.json 离线重算分类与统计量")
    r.add_argument("--summary", required=True)
    r.add_argument("--requests", default=None, help="计量日志（默认在 summary 同目录的 gateway/ 下找）")
    r.add_argument("--upstream-owner", choices=["contestant", "organizer"], default=None)
    r.add_argument("--out", default=None, help="默认覆盖原文件")
    r.add_argument("--aa", default=None, help="aa 子命令的输出；给定时把全场 A/A 噪声底计入分辨率")
    r.add_argument("--front", default=None, help="另写一页报告首页摘要（Markdown）：分辨率、两级区间、稳态与硬门槛")
    c = sub.add_parser("compare", help="多队统计并列判定与题目区分度")
    c.add_argument("--summary", action="append", required=True)
    c.add_argument("--out", required=True)
    q = sub.add_parser("aa", help="A/A 噪声底：每队同配置同到达表两轮")
    q.add_argument("--pair", action="append", required=True, help="队名:第一轮summary,第二轮summary")
    q.add_argument("--out", required=True)
    v = sub.add_parser("curve", help="负载—产出曲线（多档 λ 的开环运行）与拐点")
    v.add_argument("--summary", action="append", required=True)
    v.add_argument("--out", required=True, help="输出前缀：写 <out>.json、<out>.md、<out>.svg")
    v.add_argument("--title", default="负载—产出曲线")
    d = sub.add_parser("discrim", help="判别力 D = |m_A − m_B| / 差值 95%% 区间半宽，及 D_v2 / D_v1")
    d.add_argument("--v1", nargs=2, metavar=("A", "B"), help="串行口径下两套配置的 summary.json")
    d.add_argument("--v2", nargs=2, metavar=("A", "B"), help="开环混合流口径下两套配置的 summary.json")
    d.add_argument("--out", required=True)
    a = ap.parse_args()

    def load(p):
        s = json.load(open(p, encoding="utf-8"))
        if "stats" not in s or "concurrent" not in s["stats"]:
            s = restat(s, read_jsonl(find_requests(p)))
        return s
    if a.cmd == "restat":
        s = json.load(open(a.summary, encoding="utf-8"))
        if a.aa:
            s["aa"] = json.load(open(a.aa, encoding="utf-8"))
        s = restat(s, read_jsonl(a.requests or find_requests(a.summary)), a.upstream_owner)
        out = a.out or a.summary
        with open(out, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=1)
        st = s["stats"]
        cc = st["concurrent"]
        print(f"{s['team']}: pass@1 {st['pass_at_1']} {st['pass_at_1_ci95']}；合格任务数/GPU·h {st['qualified_per_gpu_hour']} "
              f"{st['qualified_per_gpu_hour_ci95']}；基建剔除 {st['infra_excluded']} → {out}")
        print(f"  两级 bootstrap（{cc.get('rounds')} 轮 × {cc.get('templates')} 模板）：{cc.get('qualified_per_gpu_hour')} "
              f"{cc.get('qualified_per_gpu_hour_ci95')}，轮间 {cc.get('round_min_max')}；{cc['steady_state']['verdict']}")
        print(f"  分辨率：{cc['resolution']['headline']}")
        if a.front:
            with open(a.front, "w", encoding="utf-8") as f:
                f.write(front_page(s))
            print(f"  首页摘要 → {a.front}")
        return
    if a.cmd == "aa":
        pairs = []
        for spec in a.pair:
            name, _, paths = spec.partition(":")
            x, y = paths.split(",")
            pairs.append((name, load(x), load(y)))
        res = aa_noise(pairs)
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
        print(f"A/A 噪声底（全场中位数）{res['noise_floor']}：", json.dumps(res["teams"], ensure_ascii=False), "→", a.out)
        return
    if a.cmd == "curve":
        named = [(p, load(p)) for p in a.summary]
        res = curve([(s.get("label") or s.get("team") or p, s) for p, s in named])
        with open(a.out + ".json", "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
        with open(a.out + ".svg", "w", encoding="utf-8") as f:
            f.write(curve_svg(res, a.title))
        with open(a.out + ".md", "w", encoding="utf-8") as f:
            f.write(curve_md(res))
        print(curve_md(res))
        return
    if a.cmd == "discrim":
        res = {"schema": "gaac-discrimination/1"}
        for k in ("v1", "v2"):
            pair = getattr(a, k)
            if pair:
                res[k] = discrim(load(pair[0]), load(pair[1]), k)
        if res.get("v1") and res.get("v2") and isinstance(res["v1"]["D"], (int, float)) and res["v1"]["D"] and \
                isinstance(res["v2"]["D"], (int, float)):
            res["D_v2_over_D_v1"] = r4(res["v2"]["D"] / res["v1"]["D"])
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return
    named = []
    for p in a.summary:
        s = json.load(open(p, encoding="utf-8"))
        if "stats" not in s:
            s = restat(s, read_jsonl(find_requests(p)))
        named.append((s.get("team") or p, s["stats"]))
    full = []
    for p in a.summary:
        x = load(p)
        full.append((x.get("team") or p, x))
    res = {"schema": "gaac-eval-compare/1", "pass_at_1": compare(named, "pass_at_1"),
           "qualified_per_gpu_hour": compare(named, "qualified_per_gpu_hour"), "sensitivity": sensitivity(named),
           "holm": compare_holm(full)}
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    print(json.dumps(res["pass_at_1"]["tie_groups"], ensure_ascii=False), "→", a.out)


if __name__ == "__main__":
    sys.exit(main())
