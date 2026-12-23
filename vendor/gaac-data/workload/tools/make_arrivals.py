#!/usr/bin/env python3
"""GAAC-Mix 冻结到达表生成器（规约 v2 第 3.1–3.2 节）。只用标准库（Python 3.9+）。

从种子确定性生成开环到达表 arrivals.jsonl：首行为元数据（kind=meta，记全部生成参数与行数），其后每行一个任务：

  {"seq": 17, "t_arrive_s": 412.6, "tenant": "t03", "track": "ppt", "template": "ppt-T04",
   "instance_seed": "…", "phase": "steady"}

三段到达过程（时长与速率均可配置，默认取设计初值）：
  ramp    爬坡，到达率从 0 线性升至 λ（非齐次泊松，按累积强度反函数取点），不计分
  steady  稳态，速率 λ 的齐次泊松过程，计分窗口
  burst   突发，嵌在稳态第 --burst-at 分钟，同一时刻 --burst-size 个任务齐到；第一次突发为同模板扇出。
          突发行的 phase 仍为 steady（属于计分窗口），另带 burst（序号）与 burst_kind 字段
  drain   排空，不再到达（只在元数据里记录排空时长上限）

确定性与可配对：
  - 到达时刻、泊松到达的标记（赛道 / 模板 / 租户）、各次突发的标记各用独立的随机流。标记序列不依赖 λ，
    同一种子在不同 λ 档下第 n 个泊松到达的任务相同，可跨档配对；稳态时刻用公共随机数（同一单位指数序列除以 λ）。
  - 所有队伍用同一张表（同种子、同顺序、同时刻），队间差异可按行配对。

赛道配比默认 finance : deep-research : ppt = 4 : 4 : 2。模板默认是 P0 的 22 道封存题占位
（finance 9、deep-research 9、ppt 4，记为 <赛道>-Txx）；运行器把模板映射到 --tasks 给出的同赛道题目。
instance_seed 在 P0 只用于标识实例（HMAC(种子, 行号‖模板)），P1 变体引擎接入后改为赛务私钥派生。

  # 默认：λ = 0.5 个/分钟，爬坡 15 分、稳态 60 分、突发在第 20、40 分
  python3 workload/tools/make_arrivals.py --rate-per-min 0.5 --out workload/datasets/mix-v0/arrivals.jsonl

  # 本地验证用的缩时表：爬坡 60 秒、稳态 240 秒、突发在第 80、160 秒
  python3 workload/tools/make_arrivals.py --rate-per-min 6 --ramp-s 60 --steady-s 240 --burst-at-s 80,160 --out /tmp/a.jsonl
"""
import argparse
import hashlib
import hmac
import json
import math
import os
import random
import sys

SCHEMA = "gaac-arrivals/1"
DEFAULT_MIX = {"finance": 4, "deep-research": 4, "ppt": 2}
DEFAULT_TEMPLATES = {"finance": 9, "deep-research": 9, "ppt": 4}
TRACK_PREFIX = {"finance": "fa", "deep-research": "dr", "ppt": "ppt"}
DEFAULT_TIME_LIMIT = {"finance": 2700, "deep-research": 3600, "ppt": 2700}


def parse_mix(s):
    out = {}
    for part in s.split(","):
        k, _, v = part.partition("=")
        out[k.strip()] = float(v)
    return out


def template_catalog(templates):
    """templates: {track: n} → {track: [模板名]}。"""
    return {t: [f"{TRACK_PREFIX.get(t, t)}-T{i:02d}" for i in range(1, n + 1)] for t, n in templates.items() if n > 0}


def ramp_times(rng_u, rate_per_s, ramp_s):
    """非齐次泊松：强度 λ(t) = λ·t/T，累积强度 Λ(t) = λt²/(2T)。单位指数累积和 E 映射为 t = sqrt(2TE/λ)。"""
    out, e = [], 0.0
    total = rate_per_s * ramp_s / 2
    while True:
        e += rng_u.expovariate(1.0)
        if e >= total:
            return out
        out.append(math.sqrt(2 * ramp_s * e / rate_per_s))


def steady_times(rng_u, rate_per_s, start_s, steady_s):
    out, e = [], 0.0
    while True:
        e += rng_u.expovariate(1.0)
        t = e / rate_per_s
        if t >= steady_s:
            return out
        out.append(start_s + t)


def generate(rate_per_min, seed=20261208, ramp_s=900.0, steady_s=3600.0, burst_at_s=(1200.0, 2400.0), burst_size=8,
             mix=None, templates=None, tenants=8, drain_s=None, fanout_bursts=1, time_limits=None):
    """返回 (meta, rows)。全部计算只依赖参数，同参数同输出。"""
    mix = mix or dict(DEFAULT_MIX)
    cat = template_catalog(templates or DEFAULT_TEMPLATES)
    tracks = [t for t in mix if t in cat and mix[t] > 0]
    if not tracks:
        raise ValueError("赛道配比与模板表没有交集")
    weights = [mix[t] for t in tracks]
    rate_per_s = rate_per_min / 60.0
    rng_ramp = random.Random(f"{seed}:ramp")
    rng_steady = random.Random(f"{seed}:steady")  # 公共随机数：同种子不同 λ 共用一条单位指数序列
    # 标记流按阶段分开：第 n 个稳态到达的赛道 / 模板 / 租户与 λ 无关（爬坡段到达数随 λ 变化，不能共用一条流）
    rng_mark = {"ramp": random.Random(f"{seed}:mark:ramp"), "steady": random.Random(f"{seed}:mark")}
    times = [(t, "ramp") for t in ramp_times(rng_ramp, rate_per_s, ramp_s)] if ramp_s > 0 else []
    times += [(t, "steady") for t in steady_times(rng_steady, rate_per_s, ramp_s, steady_s)]
    bursts = []
    for b, at in enumerate(burst_at_s):
        if not 0 <= at < steady_s:
            raise ValueError(f"突发时刻 {at} 不在稳态窗口 [0, {steady_s}) 内")
        bursts.append((ramp_s + at, b))
    # 先确定泊松到达与突发的合并时间序，再按行号依次抽标记，保证标记序列只依赖行号
    events = [(t, ph, None) for t, ph in times] + [(t, "steady", b) for t, b in bursts]
    events.sort(key=lambda e: (e[0], 0 if e[2] is None else 1))
    limits = dict(DEFAULT_TIME_LIMIT, **(time_limits or {}))
    rows, seq = [], 0

    def mark(rng):
        tr = rng.choices(tracks, weights)[0]
        return tr, rng.choice(cat[tr]), f"t{rng.randrange(tenants) + 1:02d}"

    for t, ph, b in events:
        if b is None:
            group = [mark(rng_mark[ph])]
        else:  # 突发用各自独立的标记流，不打乱泊松到达的标记序列
            rng_b = random.Random(f"{seed}:burst:{b}")
            if b < fanout_bursts:  # 同模板扇出：对应画像里子 Agent 3–8 路扇出
                group = [mark(rng_b)] * burst_size
            else:
                group = [mark(rng_b) for _ in range(burst_size)]
        for j, (tr, tpl, ten) in enumerate(group):
            inst = hmac.new(str(seed).encode(), f"{seq}|{tpl}".encode(), hashlib.sha256).hexdigest()[:16]
            row = {"seq": seq, "t_arrive_s": round(t, 3), "tenant": ten, "track": tr, "template": tpl,
                   "instance_seed": inst, "phase": ph}
            if b is not None:
                row.update(burst=b, burst_kind="fanout" if b < fanout_bursts else "mixed")
            rows.append(row)
            seq += 1
    drain = drain_s if drain_s is not None else max(limits[t] for t in tracks)
    n_scored = sum(1 for r in rows if r["phase"] == "steady")
    meta = {"schema": SCHEMA, "kind": "meta", "seed": seed, "rate_per_min": rate_per_min,
            "phases": {"ramp": [0.0, ramp_s], "steady": [ramp_s, ramp_s + steady_s],
                       "drain": [ramp_s + steady_s, ramp_s + steady_s + drain]},
            "window_s": steady_s, "burst_at_s": list(burst_at_s), "burst_size": burst_size, "fanout_bursts": fanout_bursts,
            "mix": {t: mix[t] for t in tracks}, "templates": cat, "tenants": tenants, "time_limit_s": limits,
            "rows": len(rows), "rows_scored": n_scored,
            "expected_scored": round(rate_per_s * steady_s + burst_size * len(bursts), 2),
            "generator": "workload/tools/make_arrivals.py"}
    return meta, rows


def load(path):
    """读到达表 → (meta, rows)。首行 kind=meta；兼容没有元数据行的表。"""
    meta, rows = None, []
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            obj = json.loads(line)
            if obj.get("kind") == "meta":
                meta = obj
            else:
                rows.append(obj)
    rows.sort(key=lambda r: (r["t_arrive_s"], r["seq"]))
    if meta is None:
        steady = [r["t_arrive_s"] for r in rows if r.get("phase") in ("steady", "burst")]  # 兼容旧表的 burst 相位
        lo, hi = (min(steady), max(steady)) if steady else (0.0, 0.0)
        meta = {"schema": SCHEMA, "kind": "meta", "phases": {"steady": [lo, hi]}, "window_s": hi - lo, "rows": len(rows)}
    return meta, rows


def write(path, meta, rows):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(json.dumps(meta, ensure_ascii=False) + "\n")
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def describe(meta, rows):
    by_phase, by_track = {}, {}
    for r in rows:
        by_phase[r["phase"]] = by_phase.get(r["phase"], 0) + 1
        if r["phase"] != "ramp":
            by_track[r["track"]] = by_track.get(r["track"], 0) + 1
    return (f"λ={meta.get('rate_per_min')}/min 种子 {meta.get('seed')}：共 {len(rows)} 行，分段 {by_phase}；"
            f"计分段赛道 {by_track}；计分窗口 {meta.get('window_s')} 秒")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rate-per-min", type=float, required=True, help="稳态到达率 λ（任务 / 分钟）")
    ap.add_argument("--seed", type=int, default=20261208)
    ap.add_argument("--ramp-s", type=float, default=900.0)
    ap.add_argument("--steady-s", type=float, default=3600.0)
    ap.add_argument("--burst-at-s", default="1200,2400", help="突发时刻，相对稳态起点的秒数，逗号分隔；空串表示不设突发")
    ap.add_argument("--burst-size", type=int, default=8)
    ap.add_argument("--fanout-bursts", type=int, default=1, help="前几次突发为同模板扇出（默认 1）")
    ap.add_argument("--mix", default="finance=4,deep-research=4,ppt=2")
    ap.add_argument("--templates", default="finance=9,deep-research=9,ppt=4", help="每赛道模板数（P0 为 22 道封存题）")
    ap.add_argument("--tenants", type=int, default=8)
    ap.add_argument("--drain-s", type=float, default=None, help="排空时长上限（默认取最长赛道时限）")
    ap.add_argument("--time-limit", action="append", default=[], help="覆盖赛道时限，如 finance=2700")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    bursts = tuple(float(x) for x in a.burst_at_s.split(",") if x.strip())
    tpl = {k: int(v) for k, v in parse_mix(a.templates).items()}
    limits = {k: float(v) for k, v in (x.split("=", 1) for x in a.time_limit)}
    meta, rows = generate(a.rate_per_min, a.seed, a.ramp_s, a.steady_s, bursts, a.burst_size, parse_mix(a.mix), tpl,
                          a.tenants, a.drain_s, a.fanout_bursts, limits)
    write(a.out, meta, rows)
    print(describe(meta, rows), "→", a.out)


if __name__ == "__main__":
    sys.exit(main())
