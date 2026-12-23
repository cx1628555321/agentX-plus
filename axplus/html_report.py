"""Offline GAAC reports. Render escaped, allow-listed fields, never a dump of raw evidence."""

import math
import os
import tempfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path

from .common import digest, load
from .metrics import IDS

ASSETS = Path(__file__).parent / "assets"
FAMILIES = ("Agent", "推理", "KV Cache", "韧性")
CATALOG = {
    "AG-1": (
        0,
        "任务合格率",
        "交付、作品质量、计量和轨迹全部合格的尝试数 ÷ 应计尝试数。同题同轮只计一次。",
    ),
    "A02": (
        0,
        "任务交付时间",
        "按题计算从发题到交付物可取的平均时长。包含排队，因作答方原因未接受的尝试按整题预算计。",
    ),
    "A03": (
        0,
        "每个被接受任务的实际成本",
        "同题全部实付金额 ÷ 被接受次数。包含失败和重试，缺少账单或没有接受记录时不计算。",
    ),
    "AG-3": (
        0,
        "每 GPU 卡时合格任务数",
        "混合负载下的合格任务数 ÷ 各卡分配份额与分配小时数乘积之和。需核验重叠租约和预留时间。",
    ),
    "INF-1": (
        1,
        "推理请求成功率",
        "完整返回的请求数 ÷ 客户端实发请求数。核对有效增量、结束原因、用量和流式终态。",
    ),
    "INF-2": (
        1,
        "首 Token 延迟 · TTFT",
        "请求发送前到首个有效内容块到达的时长。忽略角色帧、心跳和空包，汇总 P50 和 P95。",
    ),
    "INF-7": (
        1,
        "每输出 Token 耗时 · TPOT",
        "首末有效块的时间差 ÷ 两块累计输出 Token 数之差。单块响应单列，缺计数不估算。",
    ),
    "INF-6": (
        1,
        "达标吞吐 · Goodput",
        "同时满足首响和端到端时限的成功请求数 ÷ 首次发送至全部请求结束的秒数。排除预热，包含排空。",
    ),
    "KV-2": (
        2,
        "缓存开启后 TTFT 降幅",
        "同一批配对成功请求的 P90 降幅，按（关闭时延 − 开启时延）÷ 关闭时延计算。",
    ),
    "KV-4": (
        2,
        "上下文恢复 TTFT",
        "从首次恢复请求发出到首个有效块到达的时长。等待本身不计入。按场景分组，重试不替补。",
    ),
    "E3.4": (2, "首次恢复正确率", "按时成功且会话、版本和最新值全部正确的首试数 ÷ 该场景计划恢复次数。"),
    "RES-1": (
        3,
        "压力下达标吞吐保持率",
        "施压窗口前景达标吞吐 ÷ 基线窗口前景达标吞吐。前景请求计划和联合时限保持不变。",
    ),
    "RES-2": (
        3,
        "过载恢复时间",
        "从撤压到连续达标窗口的首窗起点。逐窗核对前景吞吐、请求成功率和首响 P95。",
    ),
    "AG-4": (
        3,
        "故障注入后任务合格率",
        "有效注入后按期合格、状态正确且没有重复写入的任务数 ÷ 有效注入次数。工具超时与上下文超限分列。",
    ),
    "AG-5": (
        3,
        "任务无损恢复率",
        "有效中断后保留已确认进度、无重复写入且按期合格的任务数 ÷ 有效中断次数。",
    ),
}
SYMBOLS = {
    "print": "M6 9V3h12v6 M6 17H3V9h18v8h-3 M6 14h12v7H6z M17 11.5h1",
    "down": "M5 9l7 7 7-7",
    "arrow": "M5 12h14m-6-6 6 6-6 6",
    "check": "M5 12l5 5L20 6",
    "clock": "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M12 7v5l3 2",
    "box": "M4 4h16v16H4zM8 12l3 3 5-6",
    "bolt": "M13 2L4 14h7l-1 8 10-13h-8z",
    "pulse": "M2 13h5l3-9 4 16 3-10 2 3h3",
    "return": "M3 5v6h6M3.3 10.5a9 9 0 1 1 2.1 7M12 8v4l3 2",
    "flag": "M5 21V4q3-2 7 0t7 0v10q-3 2-7 0t-7 0",
    "cpu": "M6 5h12a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1M9 9h6v6H9zM9 2v3m6-3v3m-6 14v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3",
    "file": "M5 3h10l4 4v14H5zM14 3v5h5M9 12h6m-6 4h4",
    "calendar": "M4 5h16v16H4zM8 3v4m8-4v4M4 10h16",
    "canvas": "M2 4h20M4 4v13h16V4M12 17v4m-4 0h8M8 13V9m4 4V7m4 6v-3",
    "grid": "M3 4h18v16H3zm0 5h18M3 14h18M9 9v11",
    "layers": "M2 7l10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5",
    "top": "M5 12l7-7 7 7M12 5v15",
}


def icon(name):
    return f'<svg aria-hidden="true" class="icon" viewBox="0 0 24 24"><path d="{SYMBOLS[name]}"/></svg>'


def e(x):
    return escape(str(x), quote=True)


def num(x, n=2):
    if type(x) not in (int, float) or not math.isfinite(x):
        return "—"
    return f"{x:,.{n}f}".rstrip("0").rstrip(".") if n else f"{x:,.0f}"


def val(key, m):
    if m.get("value") is None:
        return "—"
    v = num(m["value"], 3 if key == "INF-6" else 2)
    unit = m.get("unit", "")
    return v + ("" if unit == "%" else " ") + unit


def kpi(symbol, label, value, unit, sub, href):
    return f'<a class="stat" href="#{e(href)}"><div>{icon(symbol)}{e(label)}</div><strong>{e(value)}<small>{e(unit)}</small></strong><p>{e(sub)}</p></a>'


def part(anchor, title, body, desc=""):
    return f'<section id="{e(anchor)}" class="part"><div class="heading"><h2>{e(title)}</h2><span>{e(desc)}</span></div>{body}</section>'


def box(title, body, subtitle=""):
    return f'<article class="box"><div class="boxTitle"><h3>{e(title)}</h3><span>{e(subtitle)}</span></div>{body}</article>'


def tag(label, mood=""):
    return f'<span class="tag {mood}">{e(label)}</span>'


def ring(count):
    ticks = []
    for i in range(len(IDS)):
        color = (
            ("#79eed6" if i < 5 else "#83ceff" if i < 10 else "#b7c1ff") if i < count else "#ffffff35"
        )
        ticks.append(
            f'<circle cx="80" cy="80" r="70" pathLength="360" fill="none" stroke="{color}" stroke-width="9" stroke-dasharray="20 340" transform="rotate({-89 + i * 24} 80 80)"/>'
        )
    return (
        '<div class="ring"><svg aria-hidden="true" viewBox="0 0 160 160">'
        + "".join(ticks)
        + f"</svg><div><b>{count}<small> / 15</small></b><span>已测指标</span></div></div>"
    )


def mesh():
    paths = []
    for i in range(36):
        y = i * 4.5
        paths.append(
            f'<path d="M0 {154 + y} C175 {154 + y * 1.1} 221 {4 + y * 0.46} 345 {59 + y * 0.77} S535 {310 - y * 0.8} 714 {-59 + y * 1.46}"/>'
        )
    return (
        '<svg aria-hidden="true" class="mesh" viewBox="0 0 704 225" preserveAspectRatio="none" fill="none" stroke="currentColor" stroke-width=".8">'
        + "".join(paths)
        + "</svg>"
    )


def table(headers, items, cls=""):
    return (
        f'<table class="{cls}"><thead><tr>'
        + "".join(f'<th scope="col">{e(x)}</th>' for x in headers)
        + "</tr></thead><tbody>"
        + "".join("<tr>" + "".join(f"<td>{e(v)}</td>" for v in row) + "</tr>" for row in items)
        + "</tbody></table>"
    )


def metric_rows(records):
    parts = []
    for key in IDS:
        family, name, formula = CATALOG[key]
        rec = records.get(key, {})
        sampled = rec.get("value") is not None
        label = tag("已测", "ok") if sampled else tag("待核", "pending") if rec else tag("未测", "muted")
        note = rec.get("note", "本次运行未获得该指标的数据。")
        value = rec.get("value") if sampled else "—"
        detail = rec.get("detail", "")
        checks = rec.get("rows", [])
        ledger = ""
        if checks:
            ledger = (
                '<div class="ledger">'
                + "".join(
                    "<div>" + "".join(f"<span>{e(s)}</span>" for s in row) + "</div>" for row in checks
                )
                + "</div>"
            )
        parts.append(f'''<details id="m-{key}" class="metric" data-family="{family}" data-covered="{int(sampled)}">
<summary><code>{key}</code><span class="m-name">{e(name)}</span><strong>{e(value)}</strong><span class="m-note">{e(note)}</span>{label}{icon("down")}</summary>
<div class="explain"><p><b>计算口径</b>{e(formula)}</p>{f"<p><b>判读依据</b>{e(detail)}</p>" if detail else ""}{ledger}</div></details>''')
    count = sum(rec.get("value") is not None for rec in records.values())
    buttons = "".join(
        f'<button data-filter="{idx}" aria-pressed="{str(idx == "all").lower()}">{e(label)}</button>'
        for idx, label in [
            ("all", "全部 15"),
            *enumerate(FAMILIES),
            ("missing", f"待核 / 未测 {len(IDS) - count}"),
        ]
    )
    return f"""<section class="part" id="metrics"><div class="heading"><h2>核心指标明细</h2><button class="slink enhanced" id="fold" aria-expanded="false">全部展开</button></div>
<div class="box catalog"><div class="filters enhanced" role="group" aria-label="按类别筛选">{buttons}<span id="hits" aria-live="polite"></span></div>
<div class="colhead"><span>编号</span><span>指标</span><span>测量结果</span><span>样本与条件</span><span>数据状态</span><span></span></div>
{"".join(parts)}<p id="none" hidden>所有指标均已有数据。</p>
<p class="smallprint">选择指标查看计算口径与分组记录。指标覆盖仅统计可计算项，达标情况需按对应门槛另行判定。</p></div></section>"""


def compose(*, title, round_label, mode, device, records, stats, sections, meta, stamp, review):
    count = sum(records.get(k, {}).get("value") is not None for k in IDS)
    pending = sum(r.get("value") is None for r in records.values())
    missing = len(IDS) - len(records)
    remaining = (
        " · ".join(
            x
            for x in [f"{pending} 项待核" if pending else "", f"{missing} 项未测" if missing else ""]
            if x
        )
        or "已覆盖全部指标"
    )
    css = (ASSETS / "report.css").read_text()
    js = (ASSETS / "report.js").read_text()
    nav = [("overview", "总览"), *((i, t) for i, t, _ in sections if i), ("metrics", "指标明细")]
    links = "".join(f'<a href="#{e(i)}">{e(t)}</a>' for i, t in nav)
    brand = """<svg class="mark" aria-hidden="true" viewBox="0 0 38 34"><path fill="#324ee8" d="M0 29 14 4h8L8 29z"/><path fill="#607aff" d="M12 29 24 8l4 7-8 14z"/><path fill="#1ac3a4" d="m24 29 6-10 6 10z"/></svg>"""
    metadata = "".join(f"<div><dt>{e(k)}</dt><dd>{e(v)}</dd></div>" for k, v in meta)
    contents = "".join(s for _, _, s in sections)
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="referrer" content="no-referrer"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{e(title)} · GAAC AgentX Plus</title><style>{css}</style></head>
<body id="top"><header><div class="wrap bar"><a class="brand" href="#top">{brand}GAAC<span>AgentX Plus</span></a>
<nav aria-label="报告目录">{links}</nav><button id="print" class="enhanced">{icon("print")}打印 / PDF</button></div></header>
<main class="wrap"><section id="overview"><div class="hero">{mesh()}<div class="lead">
<div class="eyebrow"><span>{e(mode)}</span>{e(round_label)}</div><h1>{e(title)}</h1>
<div class="device">{icon("cpu")}{e(device)}</div></div>
<a class="coverage" href="#metrics">{ring(count)}<span class="scoreline">{remaining}</span></a></div>
<div class="stats">{stats}</div></section>
{contents}{metric_rows(records)}
<section class="part" id="evidence"><div class="heading"><h2>环境与复核</h2><span>GAAC · A 版 v0.2</span></div>
<div class="box"><dl>{metadata}</dl><p class="smallprint">{e(review)}</p></div></section>
<footer><span>GAAC AgentX Plus <b>·</b> {e(stamp)}</span><a href="#top">回到顶部 {icon("top")}</a></footer>
</main><script>{js}</script></body></html>"""


def save_html(path, text):
    path = Path(path)
    if path.suffix.lower() != ".html":
        raise ValueError("输出文件须使用 .html 扩展名")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as f:
        f.write(text)
    os.replace(f.name, path)


def chart(series, limit, labels, unit):
    """Connected samples for fixed windows. Keep all labels visible without scripting."""
    peak = max([limit, *series, 0.001])
    step = 10 ** math.floor(math.log10(peak))
    maximum = math.ceil(peak / step * 4) * step / 4

    def ypos(v):
        return 100 - 100 * v / maximum

    data = [(100 * (i + 0.5) / len(series), ypos(x)) for i, x in enumerate(series)]
    pts = " ".join(f"{x:.3f},{y:.3f}" for x, y in data)
    axis = "".join(
        f'<div class="tick" style="top:{i * 50}%"><span>{num(maximum * (2 - i) / 2)}</span></div>'
        for i in range(3)
    )
    dots = "".join(
        f'<span class="dot" style="left:{x}%;top:{y}%"><b>{num(v, 0 if unit == "ms" else 2)}</b></span>'
        for (x, y), v in zip(data, series)
    )
    caption = "".join(f"<span>{e(s)}</span>" for s in labels)
    desc = "，".join(f"{k} {num(x)} {unit}" for k, x in zip(labels, series))
    return f'''<div class="plot" role="img" aria-label="{e(desc)}"><div class="plotarea">{axis}
<div class="zone" style="left:{100 / len(series)}%;width:{100 / len(series)}%"></div>
<svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true"><polygon fill="currentColor" opacity=".09" points="{data[0][0]},100 {pts} {data[-1][0]},100"/><polyline fill="none" stroke="currentColor" stroke-width="2.6" points="{pts}" vector-effect="non-scaling-stroke"/></svg>
<div class="rule" style="top:{ypos(limit)}%"></div>{dots}<div class="xaxis">{caption}</div></div></div>'''


def pressure_view(result, policy):
    windows = result["RES-1"]["windows"]
    labels = ["基线", "施压"] + [f"恢复 {n + 1}" for n in range(len(windows) - 2)]
    cols = [("首响 P95", "p95_ms", "ms", "p95_ms"), ("达标吞吐", "goodput", "请求/s", "min_rps")]
    charts = []
    for title, key, unit, threshold in cols:
        series = [r[key] for r in windows]
        if any(v is None for v in series):
            continue
        value = policy[threshold]
        legend = f'<div class="legend"><span>前景{title}（{unit}）</span><span>门槛 {num(value)} {unit}</span></div>'
        charts.append(f'<div class="series">{legend}{chart(series, value, labels, unit)}</div>')
    if len(charts) < 2 or len(windows) > 6:
        return box(
            "压力窗口",
            table(
                ["窗口", "P95 (ms)", "达标请求/s"],
                [(k, num(r["p95_ms"]), num(r["goodput"])) for k, r in zip(labels, windows)],
            ),
        )
    return f"""<article class="box curve"><div class="boxTitle"><h3>过载与恢复</h3><div class="tabs enhanced" role="group" aria-label="切换压力曲线"><button aria-pressed="true">首响延迟</button><button aria-pressed="false">达标吞吐</button></div></div>
{"".join(charts)}<div class="plotfoot">每窗 {num(policy["window_s"])} 秒 · 每窗 {int(policy["per_window"])} 个前景请求 · 撤压后连续 {int(policy["k"])} 窗达标才算恢复</div></article>"""


def stamp_at(ts):
    return datetime.fromtimestamp(ts, timezone(timedelta(hours=8))).strftime("%Y.%m.%d")


def evidence_rows(performance):
    result = defaultdict(list)

    def visit(data, label):
        for k, d in data.items():
            if not isinstance(d, dict):
                continue
            if k in IDS and "value" in d:
                result[k].append((label, d))
            else:
                visit(d, label + " / " + k if label else k)

    visit(performance, "")
    return result


def record_details(key, items):
    rows = []
    for label, d in items:
        note = " · ".join(k.upper() + " " + num(d[k]) for k in ("p50", "p90", "p95") if k in d)
        if d.get("value") is None:
            note = "证据不足"
        rows.append([label, val(key, d), f"n = {d.get('n', '—')}" + (" · " + note if note else "")])
    return rows


def run_report(root, out=None, cfg=None):
    root = Path(root)
    performance = load(root / "performance-report.json")
    quality = load(root / "quality-report.json")
    if cfg is None:
        cfg = load(root / "report-context.json") if (root / "report-context.json").is_file() else {}
    data = performance["results"]
    observations = evidence_rows(data)
    records = {}
    for key, items in observations.items():
        available = [(n, v) for n, v in items if v.get("value") is not None]
        if len(available) == 1:
            label, v = available[0]
            value = val(key, v)
            note = label
        else:
            value = f"{len(available)} 组结果" if available else None
            note = f"共 {len(items)} 组，展开查看" if available else "缺少可核对的记录"
        records[key] = dict(value=value, note=note, rows=record_details(key, items))
    successes = sum(x["value"] is not None for x in records.values())
    sections = []
    stats = []
    trials = quality["trials"].get("answer", [])
    gaps = performance.get("gaps", {})
    if trials:
        passed = sum(t["qualified"] is True for t in trials)
        accepted = sum(t["accepted"] is True for t in trials)
        stats.append(
            kpi("box", "基准合格任务", passed, " / " + str(len(trials)), f"已接受 {accepted} 次", "quality")
        )
    if any(quality["trials"].values()):
        body = []
        for scenario, items in quality["trials"].items():
            if not items:
                continue
            result = []
            for item in items:
                state = (
                    "已接受"
                    if item.get("accepted")
                    else "待核"
                    if item.get("qualified") is None
                    else "合格待验"
                    if item["qualified"] and item.get("accepted") is None
                    else "未接受"
                )
                result.append((item["task"], num(item.get("elapsed_s")), num(item.get("score")), state))
            body.append(box(scenario, table(("任务", "用时 (s)", "规则分", "判定"), result)))
        sections.append(
            (
                "quality",
                "作品质量",
                part(
                    "quality",
                    "任务与交付",
                    '<div class="pile">' + "".join(body) + "</div>",
                    "按试次列出 · 含排队",
                ),
            )
        )
    for key, symbol in [
        ("INF-2", "clock"),
        ("INF-6", "pulse"),
        ("RES-2", "return"),
        ("KV-2", "bolt"),
        ("AG-5", "return"),
        ("E3.4", "check"),
    ]:
        if len(stats) == 4:
            break
        group = [(label, v) for label, v in observations.get(key, []) if v["value"] is not None]
        if group:
            label, v = group[0]
            stats.append(
                kpi(
                    symbol,
                    CATALOG[key][1].split(" ·")[0],
                    num(v["value"], 3 if key == "INF-6" else 2),
                    v["unit"],
                    label,
                    "m-" + key,
                )
            )
    if len(stats) < 4:
        stats.append(kpi("layers", "有数据的指标", successes, " / 15", "含零值结果", "metrics"))
    if len(stats) < 4:
        stats.append(
            kpi(
                "flag",
                "待复核场景",
                len(gaps),
                " 项",
                "未完成或记录不全",
                "issues" if gaps else "metrics",
            )
        )
    poll = data.get("pressure", {})
    if poll.get("RES-1", {}).get("windows") and cfg.get("resilience"):
        sections.append(
            (
                "pressure",
                "压力测试",
                part("pressure", "窗口观测", pressure_view(poll, cfg["resilience"])),
            )
        )
    if gaps:
        status = {
            "failed": "执行失败",
            "partial": "证据不全",
            "interrupted": "中断",
            "pending": "尚未执行",
            "blocked": "缺少依赖",
        }
        items = [
            (n, status.get(g["state"], "待核"), "、".join(g.get("missing", [])) or "查看运行日志")
            for n, g in gaps.items()
        ]
        sections.append(
            (
                "issues",
                "待复核",
                part(
                    "issues",
                    "待复核场景",
                    '<div class="box">' + table(("场景", "状态", "涉及指标"), items) + "</div>",
                ),
            )
        )
    mode = {
        "practice": "练习运行",
        "acceptance": "验收运行",
        "synthetic": "模拟运行",
        "formal": "正式模式",
    }.get(performance["mode"], "开发运行")
    stamp = stamp_at((root / "performance-report.json").stat().st_mtime)
    model = str(cfg.get("model") or "未记录模型")
    if "/" in model or "\\" in model:
        model = model.replace("\\", "/").rsplit("/", 1)[-1]
    meta = [
        ("报告日期", stamp),
        ("任务模式", mode),
        ("评测结果摘要", digest(data)[:16]),
        ("审核进度", "待人工复核"),
    ]
    page = compose(
        title="Agent 质量与性能评测报告",
        round_label=stamp,
        mode=mode,
        device=model,
        records=records,
        stats="".join(stats),
        sections=sections,
        meta=meta,
        stamp="单次运行报告",
        review="只统计本次运行实际获得的数据。未运行的项目单列，零表示实测结果。质量与性能的原始记录分别保存在同次运行的 JSON 报告中。",
    )
    save_html(out or root / "report.html", page)
