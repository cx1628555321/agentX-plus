"""Vector sources for the guide. Coordinates in viewBox units. No font or renderer dependency."""

from html import escape

INK, TXT, MUT, LINE = "#122950", "#233d64", "#506789", "#cbd9eb"
BLUE, TEAL, VIOLET, AMBER = "#2553d9", "#007964", "#6844c4", "#994500"
PALE = {BLUE: "#edf3ff", TEAL: "#e7f8f3", VIOLET: "#f3efff", AMBER: "#fff4de", MUT: "#f4f7fc"}
COLORS = [BLUE, TEAL, VIOLET, AMBER, MUT]
FONT = "Inter, -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif"
MONO = "Menlo, Consolas, monospace"


class Canvas:
    def __init__(self, index, title, desc, h=478):
        self.prefix = "ga" + str(index)
        self.parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1120 {h}" role="img" aria-labelledby="{self.prefix}t {self.prefix}d">',
            f'<title id="{self.prefix}t">{title}</title><desc id="{self.prefix}d">{escape(desc)}</desc>',
            "<defs>",
        ]
        for i, col in enumerate(COLORS):
            self.add(
                f'<marker id="{self.prefix}m{i}" viewBox="0 0 9 10" refX="8" refY="5" markerWidth="9" markerHeight="10" markerUnits="userSpaceOnUse" orient="auto-start-reverse"><path d="M0 0L9 5L0 10L2 5Z" fill="{col}"/></marker>'
            )
        self.add(
            f'<pattern id="{self.prefix}g" width="18" height="18" patternUnits="userSpaceOnUse"><circle cx="4" cy="4" r="0.85" fill="#e1e8f3"/></pattern></defs>'
        )
        self.rect(0, 0, 1120, h, "#f8faff", r=0)
        self.rect(0, 0, 1120, h, f"url(#{self.prefix}g)", r=0)

    def add(self, s):
        self.parts.append(s)

    def rect(self, x, y, w, h, bg="white", stroke="none", r=13):
        self.add(
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" fill="{bg}" stroke="{stroke}" stroke-width="1.3"/>'
        )

    def text(self, x, y, text, size=15, color=TXT, weight=500, anchor="middle", mono=False):
        self.add(
            f'<text x="{x}" y="{y}" text-anchor="{anchor}" font-family="{MONO if mono else FONT}" font-size="{size}" font-weight="{weight}" fill="{color}">{escape(text)}</text>'
        )

    def path(self, d, c=BLUE, dash=False, end=True, both=False, width=2):
        tip = f"url(#{self.prefix}m{COLORS.index(c)})"
        self.add(
            f'<path d="{d}" stroke="{c}" stroke-width="{width}" fill="none" stroke-linejoin="round" stroke-linecap="round" stroke-dasharray="{"5 5" if dash else "none"}" marker-end="{tip if end else "none"}" marker-start="{tip if both else "none"}"/>'
        )

    def node(self, x, y, w, h, title, detail="", color=BLUE, dark=False):
        self.rect(x, y, w, h, INK if dark else "white", INK if dark else LINE)
        self.rect(x + 1, y + 14, 4, h - 28, "#82c6ff" if dark else color, r=2)
        self.text(x + w / 2, y + h / 2 + (-6 if detail else 6), title, 18, "white" if dark else INK, 680)
        if detail:
            self.text(x + w / 2, y + h / 2 + 19, detail, 14.5, "#c4dbff" if dark else MUT)

    def pill(self, x, y, w, label, c=BLUE):
        self.rect(x - w / 2, y - 14, w, 27, PALE[c], r=7)
        self.text(x, y + 5, label, 14, c, 650)

    def title(self, x, name, col=BLUE, y=33):
        self.text(x, y, name, 16, col, 680, "start")

    def finish(self):
        return "\n".join(self.parts + ["</svg>"])


def architecture():
    g = Canvas(
        1,
        "系统架构 · 评测者与作答者分离",
        "测试目标进入 Harness。控制器每次选择一个就绪工具。工具调用被测 Agent 或回放推理请求，保存证据并汇总成报告。",
    )
    for x, name, c in [
        (25, "01   输入与策略", MUT),
        (281, "02   测试 Agent", BLUE),
        (584, "03   执行工具", BLUE),
        (882, "04   证据与输出", TEAL),
    ]:
        g.title(x, name, c)
    g.rect(24, 57, 206, 195, "white", LINE)
    g.text(44, 92, "运行目标", 19, INK, 700, "start")
    for y, label, detail in [(125, "--goals", "任务、指标或场景"), (193, "--config", "题目、服务与适配器")]:
        g.text(44, y, label, 16, BLUE, 650, "start", True)
        g.text(44, y + 26, detail, 15, TXT, 500, "start")
    g.node(24, 300, 206, 88, "可选规划模型", "只从就绪工具中选一项", VIOLET)
    g.text(128, 419, "失败时回到本地策略", 14.5, VIOLET, 600)
    g.path("M230 154H278")
    g.path("M230 344H255V226H278", VIOLET, True, both=True)
    g.rect(280, 57, 242, 378, INK)
    g.text(401, 94, "Harness 控制器", 21, "white", 700)
    g.text(401, 119, "axplus/agent.py", 14, "#b1cbfc", 500, mono=True)
    for i, (k, name) in enumerate(
        [("plan", "展开依赖"), ("choose", "选择工具"), ("invoke", "执行动作"), ("note", "记录观测")]
    ):
        y = 141 + i * 60
        g.rect(297, y, 208, 45, "#244271", r=7)
        g.text(310, y + 28, k, 15, "#92daff", 650, "start", True)
        g.text(489, y + 28, name, 16, "white", 600, "end")
    g.text(401, 406, "据已测项和缺口再次选择", 15, "#d1e2ff", 540)
    g.path("M522 283H552V110H582")
    g.path("M552 242H582")
    g.path("M552 283V381H582")
    for top, label, a, b, col in [
        (57, "作答与交付", "BookBridge 等被测 Agent", "计量网关 → 模型与工具", BLUE),
        (189, "Trace 回放", "AgentX 或 timed", "流式计量 → 模型服务", BLUE),
        (328, "专项实验与核算", "缓存、压力、故障恢复", "状态检查与资源凭证", VIOLET),
    ]:
        g.rect(584, top, 242, 107, "white", LINE)
        g.text(604, top + 31, label, 18, col, 700, "start")
        g.text(604, top + 58, a, 15, TXT, 550, "start")
        g.text(604, top + 82, b, 14.5, MUT, 500, "start")
        g.path(f"M826 {top + 53}H878", TEAL)
    g.rect(880, 57, 216, 378, "white", LINE)
    for i, (a, b) in enumerate(
        [("作品与轨迹", "quality.py"), ("指标与样本", "metrics.py"), ("缺失证据诊断", "review.py")]
    ):
        y = 78 + 76 * i
        g.text(988, y + 15, a, 17, INK, 660)
        g.text(988, y + 39, b, 14, MUT, 500, mono=True)
    g.path("M988 285V311", TEAL)
    g.rect(897, 319, 182, 96, PALE[TEAL])
    g.text(988, 347, "report.html", 18, TEAL, 700, mono=True)
    g.text(988, 372, "质量 / 性能 JSON", 15, TEAL, 550)
    g.text(988, 395, "人工复核", 14, TEAL, 600)
    g.path("M706 435V457H402V437", VIOLET, True)
    g.pill(553, 457, 172, "每个动作返回观测", VIOLET)
    return g.finish()


def control():
    g = Canvas(
        2,
        "控制循环 · 一个动作结束后再决策",
        "恢复时先核验运行指纹与结果。循环检查停止信号和依赖。就绪工具由可选模型或本地策略选择，保存结果后重新检查。",
        544,
    )
    g.node(24, 25, 188, 76, "读取运行参数", "run · 目标与配置", dark=True)
    g.node(264, 25, 210, 76, "展开目标依赖", "plan → 工具清单")
    g.node(527, 25, 247, 76, "锁定输出目录", "校验指纹与已有结果")
    g.node(847, 25, 248, 76, "拒绝继续", "配置变化或结果被改写", AMBER)
    g.path("M212 63H262")
    g.path("M474 63H525")
    g.path("M774 63H845", AMBER, True)
    g.pill(810, 39, 61, "异常", AMBER)
    g.path("M650 101V133")
    g.add(
        f'<path d="M650 135L783 201L650 267L517 201Z" fill="{PALE[BLUE]}" stroke="#87abfb" stroke-width="1.7"/>'
    )
    g.text(650, 197, "继续调度？", 18, BLUE, 680)
    g.text(650, 220, "有剩余且允许执行", 14, BLUE, 520)
    g.path("M783 201H845", TEAL)
    g.pill(813, 177, 39, "否", TEAL)
    g.node(847, 162, 248, 78, "统一汇总", "缺项诊断 · 三份 JSON¹", TEAL)
    g.path("M971 240V282", TEAL)
    g.node(847, 284, 248, 78, "生成 report.html", "等待人工复核", TEAL)
    g.rect(847, 397, 248, 116, PALE[AMBER])
    g.text(866, 426, "停止调度的条件", 16, AMBER, 700, "start")
    for i, t in enumerate(
        ["清单已处理完，或发现 STOP", "缓存恢复失败也会中止调度", "¹ 质量、性能、复核另附上下文"]
    ):
        g.text(866, 451 + i * 22, t, 13.6, AMBER, 500, "start")
    g.path("M517 201H476")
    g.pill(493, 177, 38, "是")
    g.node(264, 162, 210, 78, "筛选可执行工具", "依赖已完成或有部分结果")
    g.path("M264 201H214", AMBER, True)
    g.node(24, 162, 188, 78, "记录 blocked", "缺配置或前置失败", AMBER)
    g.path("M117 162V131H369V160", AMBER, True)
    g.pill(242, 131, 156, "继续检查其余目标", AMBER)
    g.path("M369 240V298")
    g.node(264, 300, 210, 78, "选择一项", "本地策略或规划模型", VIOLET)
    g.node(24, 300, 188, 78, "退回本地策略", "模型异常或越权", VIOLET)
    g.path("M212 339H262", VIOLET, True, both=True)
    g.path("M369 378V433")
    g.node(264, 435, 210, 78, "运行工具", "running → invoke", dark=True)
    g.path("M474 474H525")
    g.node(527, 435, 247, 78, "保存观测与状态", "complete / partial / failed", TEAL)
    g.path("M650 435V269", TEAL)
    g.pill(650, 374, 134, "更新 memory", TEAL)
    g.pill(650, 330, 134, "重新检查", TEAL)
    g.rect(24, 432, 188, 82, "#edf3ff")
    g.text(118, 464, "每次只调度一项", 15, BLUE, 650)
    g.text(118, 489, "工具内部可并发", 14, BLUE)
    return g.finish()


def runtime():
    g = Canvas(
        3,
        "基准作答 · 请求与文件时序",
        "从上至下读取。控制器为试次启动网关与作答子进程，作答者通过网关使用模型，写出作品。进程退出后评审读取作品与轨迹。",
        553,
    )
    actors = [
        (116, "控制器", "trial.execute"),
        (337, "作答子进程", "仓内 BookBridge"),
        (560, "计量网关", "metering"),
        (783, "推理服务", "Qwen3 / vLLM"),
        (1003, "本地证据", "trial 目录"),
    ]
    g.rect(17, 188, 1086, 158, "#edf4ff", r=10)
    for i, (x, role, impl) in enumerate(actors):
        g.path(f"M{x} 83V531", MUT, True, False, width=1.2)
        g.node(x - 94, 16, 188, 67, role, impl, TEAL if i == 4 else BLUE, dark=i == 0)

    def send(a, b, y, label, c=BLUE, reply=False):
        start, end = actors[a][0], actors[b][0]
        g.path(f"M{start} {y}H{end + (-2 if start < end else 2)}", c, reply)
        if abs(a - b) > 1:
            g.rect((start + end) / 2 - 210, y - 27, 420, 23, "#f8faff", r=3)
        g.text((start + end) / 2, y - 9, label, 15, c, 630)

    send(0, 2, 121, "01   为 trial 启动本机网关")
    send(0, 1, 166, "02   注入题面与地址")
    g.pill(122, 215, 150, "一轮或多轮请求")
    send(1, 2, 228, "03   发起模型请求")
    send(2, 3, 263, "04   转发请求")
    send(3, 2, 301, "05   返回内容与用量", TEAL, True)
    send(2, 1, 332, "06   响应", TEAL, True)
    send(2, 4, 379, "07   保留请求台账与原始交互", VIOLET)
    send(1, 4, 421, "08   写入 out/ 下的交付文件", VIOLET)
    send(1, 0, 462, "09   子进程退出", TEAL, True)
    send(0, 4, 508, "10   检查交付、计量和轨迹，写入 quality.json 与 trial.json", TEAL)
    return g.finish()


def trace():
    g = Canvas(
        4,
        "Trace · 两种来源与两种回放引擎",
        "原始作答或独立归档经会话和请求核验后，选择 AgentX 或 timed。每个请求由 Meter 转发并记账，只重放模型请求。",
        447,
    )
    for x, t in [
        (25, "01   选择来源"),
        (293, "02   核对并冻结"),
        (560, "03   选择回放方式"),
        (850, "04   独立流式计量"),
    ]:
        g.title(x, t)
    g.node(24, 62, 215, 86, "本轮作答", "answer → freeze")
    g.node(24, 206, 215, 86, "统一参考样本", "frozen_traces → reference")
    g.path("M239 105H265V249H239", BLUE, False, False)
    g.path("M265 177H291")
    g.rect(293, 62, 214, 230, "white", LINE)
    g.text(400, 98, "replay.freeze", 18, INK, 650, mono=True)
    for i, t in enumerate(
        ["会话与请求 ID 对齐", "校验终态、正文与时间", "只保留模型请求", "核对模型与单路流式"]
    ):
        g.text(400, 132 + i * 30, t, 15, TXT)
    g.pill(400, 258, 178, "原文与副本分别取摘要", VIOLET)
    g.path("M507 177H534V105H558")
    g.path("M534 177V249H558")
    g.node(560, 62, 236, 86, "AgentX · AIPerf", "原始请求体 · 多轮会话", dark=True)
    g.node(560, 206, 236, 86, "timed · 时序对照", "保留录制的等待与重叠")
    g.path("M796 105H824V249H796", BLUE, False, False)
    g.path("M824 177H848")
    g.rect(850, 62, 246, 230, "white", LINE)
    g.text(973, 97, "wire.Meter", 19, INK, 670, mono=True)
    for i, t in enumerate(["sent.jsonl", "推理服务 · 流式响应", "terminal.jsonl"]):
        y = 132 + 55 * i
        g.rect(870, y - 20, 206, 35, PALE[TEAL if i != 1 else BLUE], r=7)
        g.text(973, y + 3, t, 15, TEAL if i != 1 else BLUE, 650, mono=i != 1)
        if i < 2:
            g.path(f"M973 {y + 15}v17", TEAL)
    g.text(973, 281, "按 ID 对账", 14, TEAL, 640)
    g.path("M973 292V332", TEAL)
    g.rect(24, 334, 1072, 88, INK)
    for i, (key, t) in enumerate(
        [
            ("INF-1", "请求成功率"),
            ("INF-2", "首响 TTFT · P95"),
            ("INF-7", "每 Token 耗时 · P90"),
            ("INF-6", "达标吞吐 · 请求/s"),
        ]
    ):
        x = 158 + i * 268
        g.text(x, 367, key, 16, "#9fd6ff", 700, mono=True)
        g.text(x, 396, t, 18, "white", 650)
        if i:
            g.rect(x - 134, 353, 1, 50, "#476087")
    return g.finish()


def deploy():
    g = Canvas(
        5,
        "部署拓扑 · 选择一种运行位置",
        "日常练习可在 Mac 运行控制器和作答程序，连接已开放的推理服务。需要本机显卡观测及缓存控制时在已准备好的 GPU 测试主机运行实验。",
        458,
    )
    g.rect(22, 21, 1076, 191, "white", LINE)
    g.title(44, "A    日常接入   /   Mac 或 Linux", BLUE, 53)
    g.node(44, 81, 210, 91, "项目虚拟环境", "Python 3.11–3.13", dark=True)
    g.node(302, 81, 223, 91, "控制器与作答进程", "Harness + 仓内 BookBridge")
    g.node(571, 81, 193, 91, "本机试次网关", "127.0.0.1 · 动态端口")
    g.node(835, 81, 239, 91, "已有模型服务", "可达的 Chat Completions", TEAL)
    g.path("M254 127H300")
    g.path("M525 127H569")
    g.path("M764 127H833", TEAL, both=True)
    g.pill(799, 97, 63, "HTTP", TEAL)
    g.text(
        44,
        197,
        "模型地址写入 upstream。网关将试次专用地址交给作答进程。结果保留在控制器所在机器。",
        15,
        TXT,
        500,
        "start",
    )
    g.rect(22, 237, 1076, 199, "white", LINE)
    g.title(44, "B    3090 专项实验   /   已准备好的 Linux 主机", VIOLET, 270)
    g.node(44, 296, 210, 91, "实验启动器", "tools.lab.run", VIOLET)
    g.node(302, 296, 223, 91, "本机 Harness", "按场景装配工具与配置", dark=True)
    g.node(571, 296, 193, 91, "本机 vLLM", "127.0.0.1:18080", TEAL)
    g.node(835, 296, 239, 91, "RTX 3090", "nvidia-smi · 温度与进程", TEAL)
    g.path("M254 341H300", VIOLET)
    g.path("M525 341H569", TEAL, both=True)
    g.path("M764 341H833", TEAL, both=True)
    g.text(
        44,
        415,
        "示例服务名 gaac-qwen3-4b。启动器要求服务已就绪，显卡空闲且满足温控条件。切换缓存另需 switch.py。",
        15,
        TXT,
        500,
        "start",
    )
    return g.finish()


GRAPHS = {
    "01-architecture": architecture,
    "02-control": control,
    "03-runtime": runtime,
    "04-trace": trace,
    "05-deployment": deploy,
}
