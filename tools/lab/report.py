"""Curated 2026-12-18 report. This profile names each cohort instead of pooling trials."""

from axplus.common import digest, load
from axplus.html_report import (
    box,
    compose,
    e,
    icon,
    kpi,
    num,
    part,
    pressure_view,
    record_details,
    save_html,
    stamp_at,
    table,
    tag,
    val,
)

TRACKS = {"ppt": "PPT", "finance": "财报", "deep-research": "研究"}
PROBES = [
    ("无压力", "kv2", "plain"),
    ("仅等待", "kv2", "wait"),
    ("仅竞争", "kv2", "competition"),
    ("等待与竞争", "combined3", "both"),
]
CLIENT = "agentx-reference-2_metrics"


def fraction(row, key):
    n = row["n"]
    if key == "E3.4":
        passed = row["correct"]
    else:
        passed = round(n * row["value"] / 100)
    return f"{passed}/{n}"


def qualified(items):
    return sum(x["qualified"] is True for x in items)


def probe(s, group, scenario):
    return s[group][f"probe-{scenario}_metrics"]


def fault(s, group, scenario):
    key = "AG-5" if scenario == "interrupt" else "AG-4"
    return fraction(s[group]["fault-" + scenario + "_metrics"][key], key)


def records(s):
    out = {}

    def put(k, v, where, details, rows=()):
        out[k] = dict(value=v, note=where, detail=details, rows=rows)

    mixed = s["mixed2"]["answer"]
    put(
        "AG-1",
        f"{qualified(mixed)}/{len(mixed)}",
        "三类作品 · 每类 1 题",
        "按应用分别核验，表中另列 BookBridge 练习，故障用例单独统计。",
        [
            [label, f"{qualified(s[k]['answer'])}/{len(s[k]['answer'])}", "合格次数 / 应计次数"]
            for k, label in [
                ("mixed", "三类作品 · 初测"),
                ("mixed2", "三类作品 · 复测"),
                ("translation", "翻译练习"),
            ]
        ],
    )
    seconds = [t["elapsed_s"] for t in mixed]
    put(
        "A02",
        f"{num(min(seconds))} – {num(max(seconds))} s",
        "三题用时范围",
        "同批发题，依次作答。三题均在 60 秒内交付。单题只有一次观测，不对不同题目求总体均值。",
        [
            [TRACKS[t["task"]], num(t["elapsed_s"]) + " s", "已接受" if t["accepted"] else "未接受"]
            for t in mixed
        ],
    )
    put(
        "A03",
        None,
        "缺逐项实付账单",
        "计量方需提供按试次归属的人民币实付明细，包含失败、重试和外部工具费用。零费用也需明示。",
    )
    put(
        "AG-3",
        None,
        "缺分配份额与租约",
        "卡上另有常驻进程。监控记录可以对齐推理调用，但无法核定实际分配份额。需补 GPU 标识、分配起止和份额。",
    )
    for k, note, details in [
        ("INF-1", "回放并发 2 · 10 次", "按请求 ID 逐条核对 AgentX 导出、发送记录和流式终态。"),
        ("INF-2", "P95 · 回放并发 2", "仅统计流式回放。原始翻译调用为非流式，保留正文后另建流式副本。"),
        ("INF-7", "P90 · 回放并发 2", "按请求计算后取分位数。单个块携带多个 Token 时按真实累计值计算。"),
        (
            "INF-6",
            "回放并发 2 · 含排空",
            "首响不超过 500 ms 且完整响应不超过 3 秒。表中计时回放为单路对照，不与并发 2 的 AgentX 结果合并。",
        ),
    ]:
        m = s["replay2"][CLIENT][k]
        items = [
            (group + " · " + label, s[name][engine][k])
            for name, group in [("replay", "初测"), ("replay2", "复测")]
            for engine, label in [(CLIENT, "AgentX × 2"), ("timed-reference-1_metrics", "时序 × 1")]
        ]
        put(k, val(k, m), note, details, record_details(k, items))
    c = s["cache"]["cache_metrics"]["KV-2"]
    put(
        "KV-2",
        val("KV-2", c),
        f"{c['n']} 对 · 并发 1",
        "同一负载仅切换前缀缓存，分别清理、预热并核验命中计量。",
        [[a, num(c[k]) + " ms", "TTFT P90"] for a, k in [("缓存关", "off_p90"), ("缓存开", "on_p90")]],
    )
    for k in ("KV-4", "E3.4"):
        timing = k == "KV-4"
        rows = []
        for label, group, scenario in PROBES:
            previous = probe(s, "kv", scenario)[k]
            final = probe(s, group, scenario)[k]

            def show(m):
                return val(k, m) if timing else fraction(m, k)

            rows.append([label, "初测 " + show(previous), "加长组 " + show(final)])
        primary = probe(s, "combined3", "both")[k]
        put(
            k,
            val(k, primary) if timing else fraction(primary, k),
            "叠加补测 · " + ("P90" if timing else "首次正确"),
            "四档各 2 次。等待 1.5 秒，加长组叠加场景在降温后补测。初测仅竞争组有一次返回值少了一个字符。",
            rows,
        )
    for k in ("RES-1", "RES-2"):
        items = [
            (label, s[g]["pressure_metrics"][k])
            for label, g in [("首轮", "pressure"), ("复跑", "pressure3")]
        ]
        put(
            k,
            val(k, items[-1][1]),
            "两次试验结果一致",
            "两次均观测到排队和前景失标。各窗须同时满足首响 P95 ≤ 500 ms、成功率 ≥ 98% 和达标吞吐 ≥ 0.6 请求/s。",
            record_details(k, items),
        )
    put(
        "AG-4",
        fault(s, "faults2", "context") + " · " + fault(s, "faults2", "tool_timeout"),
        "上下文超限 · 工具超时",
        "本地网关注入一次 400 或延迟 504。健康对照均为 3/3。首次工具超时场景有一份译稿未通过质量检查。",
        [
            [label, "初测 " + fault(s, "faults", j), "复测 " + fault(s, "faults2", j)]
            for label, j in [("上下文超限", "context"), ("工具超时", "tool_timeout")]
        ],
    )
    put(
        "AG-5",
        fault(s, "recovery2", "interrupt"),
        "复测 · 三段翻译",
        "沿用原作业和截止时间。独立读取 SQLite，核对首段摘要、调用历史和写入记录。",
        [
            [label, fault(s, g, "interrupt"), num(s[g]["fault-interrupt"][0]["elapsed_s"]) + " s"]
            for label, g in [("初测", "recovery"), ("复测", "recovery2")]
        ],
    )
    return out


def highlights(s):
    res = s["pressure3"]["pressure_metrics"]
    keep = val("RES-1", res["RES-1"])
    decrease = val("KV-2", s["cache"]["cache_metrics"]["KV-2"])
    highlights = [
        (
            "pulse",
            "warm",
            "RES-1",
            f"压力下达标吞吐降至基线的 {keep}",
            "4 个前景请求均返回，仅 1 个同时满足两项时限。",
        ),
        (
            "layers",
            "cool",
            "KV-2",
            f"开启缓存后首响 P90 降低 {decrease}",
            "同一批请求配对回放，缓存开关前均先清理和预热。",
        ),
        ("flag", "gold", "A03", "两项资源指标待核", "缺少实付账单与 GPU 分配凭证，暂不计入实测。"),
    ]
    items = "".join(
        f'<a href="#m-{key}"><i class="{tone}">{icon(symbol)}</i><div><h4>{e(heading)}</h4><p>{e(desc)}</p></div>{icon("arrow")}</a>'
        for symbol, tone, key, heading, desc in highlights
    )
    return box("关键发现", f'<div class="findings">{items}</div>')


def works(s):
    cards = []
    labels = {
        "ppt": ("canvas", "幻灯片", "PPTX", "核对标题与边界、图表数值和内嵌数据。"),
        "finance": (
            "grid",
            "财务报表",
            "XLSX + MD",
            "核对公式和合计数。将首项增加 7 后，独立求和为 180。",
        ),
        "deep-research": ("file", "研究简报", "MD", "核对报告引文、检索成功记录与来源中的两项数字。"),
    }
    for r in s["mixed2"]["answer"]:
        track = r["task"]
        symbol, title, kind, body = labels[track]
        status = tag("合格", "ok") if r["qualified"] else tag("未合格", "pending")
        cards.append(f"""<article class="box work {track}"><div class="row"><i>{icon(symbol)}</i><h3>{title}</h3>{status}</div><p>{body}</p>
<div class="row end"><span>{kind}</span><span>交付 <b>{num(r["elapsed_s"])} s</b></span></div></article>""")
    notes = """<aside class="note"><b>初测 2/3，复测 3/3</b><span>研究题首次通过通用工具读取资料，检索台账缺少可核对的引用。改走检索接口后通过。三题均使用本地练习资料，专业质量仍需人工复核。</span></aside>"""
    return part(
        "quality",
        "作品质量",
        '<div class="works">' + "".join(cards) + "</div>" + notes,
        "复测 · 每类 1 题 · 同批串行",
    )


def performance(s):
    c = s["cache"]["cache_metrics"]["KV-2"]
    peak = max(c["on_p90"], c["off_p90"])
    bars = ""
    for label, k, css in [("缓存关闭", "off_p90", "off"), ("缓存开启", "on_p90", "on")]:
        bars += f'<div class="barline"><span>{label}</span><div><b class="{css}" style="width:{100 * c[k] / peak:.3f}%"></b></div><strong>{num(c[k])} ms</strong></div>'
    block = box(
        "前缀缓存",
        f'<div class="feature"><strong>↓ {val("KV-2", c)}</strong><span>TTFT P90 降幅</span></div>'
        + bars
        + f'<p class="caption">{c["n"]} 对相同请求，固定模型、并发和输出上限。</p>',
        "并发 1",
    )
    rows = []
    for label, group, scenario in PROBES:
        metrics = probe(s, group, scenario)
        rows.append([label, num(metrics["KV-4"]["p90"]) + " ms", fraction(metrics["E3.4"], "E3.4")])
    kv = box(
        "首次恢复",
        table(("场景", "TTFT P90", "首次正确"), rows)
        + '<p class="caption">加长负载组。首批仅竞争时有一次状态值少了一个字符，首次正确率为 1/2。</p>',
        "每档 2 次",
    )
    inf = []
    for cohort, name in [("replay", "初测"), ("replay2", "复测")]:
        r = s[cohort][CLIENT]
        inf.append(
            (
                name,
                num(r["INF-2"]["p50"]),
                num(r["INF-2"]["p95"]),
                num(r["INF-7"]["p90"]),
                num(r["INF-6"]["value"], 3),
            )
        )
    tablebox = box(
        "推理回放",
        table(("批次", "首响 P50", "首响 P95", "TPOT P90", "达标吞吐"), inf, "inference")
        + '<p class="caption">首响以 ms 计，TPOT 以 ms/token 计，吞吐以请求/s 计。两次均成功 10/10，共用 6 个会话的流式回放副本。</p>',
        "AgentX · 并发 2",
    )
    return part(
        "trace",
        "Trace 性能",
        '<div class="duo">' + block + kv + "</div>" + tablebox,
        "缓存与推理独立测量",
    )


def faults(s):
    rows = []
    for label, scenario, group in [
        ("上下文超限", "context", "faults"),
        ("工具超时", "tool_timeout", "faults"),
        ("进程中断", "interrupt", "recovery"),
    ]:
        rows.append([label, fault(s, group, scenario), fault(s, group + "2", scenario)])
    left = box(
        "故障后交付",
        table(("故障", "初测", "复测"), rows)
        + '<p class="caption">增强版 BookBridge 入口。中断后复用原作业，三段各提交一次，首段未重译。</p>',
        "有效注入",
    )
    right = box(
        "复核记录",
        """<div class="notes"><p><b>译文遗漏与误译</b>新增细节检查识别了“九个梨”被译成“九个苹果”。补充术语后，同题复测通过。</p>
<p><b>温度保护与补测</b>叠加场景启动前采到 81°C，超过 80°C 保护线。该次中止，降温后单独补测。更高占用下观测到 KV 抢占。</p></div>""",
    )
    return part(
        "fault", "故障与恢复", '<div class="duo">' + left + right + "</div>", "真实工作流 · 受控故障注入"
    )


def render_lab(run, s, coverage, path):
    """Narrative is specific to the archived experiment. Reject a different study."""
    if set(s) != {
        "cache",
        "combined3",
        "faults",
        "faults2",
        "kv",
        "kv2",
        "mixed",
        "mixed2",
        "pressure",
        "pressure3",
        "recovery",
        "recovery2",
        "replay",
        "replay2",
        "translation",
    }:
        raise ValueError("此多批次报告模板需要完整的第二轮 3090 归档")
    # Bind editorial observations to the source reviewed for this particular report.
    if digest(s) != "1df639c916ae8bce31e98d70959f671a4e2d354d54a6a81cc1721667ac147460":
        raise ValueError("归档与本次报告的复核记录不同，请重新核对批次说明")
    root = run / "results"
    verified = load(run / "logs/verified.json")
    policy = load(root / "pressure3/pressure/evidence/windows.json")["policy"]
    date = stamp_at(load(root / "mixed/start.json")["at"])
    model = load(root / "replay2/settings.json")["model"]
    vllm = verified["vllm"]["version"]
    release = verified["agentx"]
    record = records(s)
    if {k for k, v in record.items() if v["value"] is None} != set(coverage["unavailable"]):
        raise ValueError("覆盖口径不一致")
    latest = s["replay2"][CLIENT]
    res = s["pressure3"]["pressure_metrics"]
    kpis = "".join(
        [
            kpi(
                "box",
                "作品合格",
                qualified(s["mixed2"]["answer"]),
                "/ 3",
                "幻灯片 · 财报 · 研究",
                "quality",
            ),
            kpi(
                "clock",
                "首响延迟 P95",
                num(latest["INF-2"]["p95"]),
                "ms",
                "推理回放 · 并发 2",
                "m-INF-2",
            ),
            kpi(
                "pulse",
                "达标吞吐",
                num(latest["INF-6"]["value"], 3),
                "请求/s",
                "联合时限 · 10/10 达标",
                "m-INF-6",
            ),
            kpi(
                "return",
                "过载恢复",
                num(res["RES-2"]["value"]),
                "s",
                "连续 3 窗达标 · 两轮一致",
                "m-RES-2",
            ),
        ]
    )
    lead = '<div class="split">' + pressure_view(res, policy) + highlights(s) + "</div>"
    sections = [
        ("", "", lead),
        ("quality", "作品质量", works(s)),
        ("trace", "Trace 性能", performance(s)),
        ("fault", "故障恢复", faults(s)),
    ]
    env = [
        ("测试日期", date),
        ("推理后端", model + " · BF16"),
        ("回放引擎", "AgentX " + release),
        ("显卡", "RTX 3090 · 24 GiB"),
        ("KV 池", "5,632 tokens · 临时配置"),
        (
            "服务状态",
            "已恢复并核验"
            if verified["cmd_identical"] and verified["answer"] == "OK" and not verified["pending_jobs"]
            else "待核",
        ),
        ("数据范围", f"{len(s)} 组练习运行"),
        ("复算摘要 · SHA-256", digest(s)[:16]),
        ("审核状态", "L0 · 待人工评审"),
    ]
    page = compose(
        title="Agent 质量与性能评测报告",
        round_label=f"第 02 轮　/　{date}",
        mode="实机练习",
        device=f"RTX 3090　/　Qwen3-4B　/　vLLM {vllm}",
        records=record,
        stats=kpis,
        sections=sections,
        meta=env,
        stamp="3090 实机报告 · 02",
        review="本报告用于工程验证。仅展示练习题和受控负载下的观测，正式赛题、计量凭证与人工签核仍待补充。单价假设和整卡估算均未计入实测。",
    )
    save_html(path, page)
