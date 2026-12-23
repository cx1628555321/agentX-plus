#!/usr/bin/env python3
"""GAAC 标准评测运行器（规约见 spec/GAAC-EVAL-SPEC-v1.md）。

一次评测 = 拉起计量网关 → 逐题逐轮启动选手 Agent → 校验交付物 → 计量对账 → 自动判分 → 轨迹审计 → 汇总。
选手 Agent 用业界标准的无头 CLI 启动，不需要任何专属包装（--adapter）：

    cc      claude -p "<提示>"            Anthropic Messages，经 ANTHROPIC_BASE_URL
    codex   codex exec "<提示>"           OpenAI Responses，经运行器写入的 provider 配置指向计量网关
    agy     agy -p "<提示>"               Antigravity 无头模式
    cmd     --agent-cmd 模板              任意同类 CLI，占位符 {prompt} {prompt_file} {workdir} {mcp_config} {model}
    run_task  ./run_task --task … --out …  可选兼容

工作目录即交付目录。检索和外部数据接口都是普通 HTTP：GAAC_SEARCH_URL（原生 GET /searxng/search、POST /agent-reach，兼容 POST /v1/search、/v1/read）与
GAAC_TOOL_URL（/<工具名>/…，有 --tool-upstream 时注入），两者都指向计量网关，经计量网关全量录制。MCP 不是必需的：
--search-mcp 时另给 CLI 配一个 stdio MCP 检索服务器（edgepod/gateway/gaac_search_mcp.py），它同样只调
GAAC_SEARCH_URL，录制不受影响。运行器注入标准环境变量 OPENAI_BASE_URL / OPENAI_API_KEY、ANTHROPIC_BASE_URL /
ANTHROPIC_API_KEY（占位，真实鉴权由计量网关注入）与按 CPU 配额对齐的线程数变量。超时后按进程组先 SIGTERM、宽限后 SIGKILL。

全量记录（每次运行）：runs/<run_id>/ 下存任务输入（task.json、prompt.md、command.json、env.json）、
agent.stdout.log、agent.stderr.log、退出码与全部产出文件清单（trial.json，含 SHA-256）；计量网关把这次运行的
每个 HTTP 请求与回复原样写进 gateway/capture/<run_id>.jsonl。两边用 run_id（即 trial_id）关联。

单次合格（双重准入）= 交付物契约通过 ∧ 计量对账完整 ∧ 结果分 ≥ 及格线 ∧ 轨迹判定 valid。
核心尺子 = 合格次数 ÷ GPU 小时。每题默认跑 3 轮（--repeats），不合格的运行按 runner/gaac_stats.py
分为 infrastructure / contestant / integrity 三级；infrastructure 自动重跑（--infra-retries），
最终仍失败的剔出分母并单独报告。summary.json 附 pass@1 与 合格任务数/GPU·h 的 95% bootstrap 区间。

开环混合流（--arrival open，规约 v2 第 3 节）：按冻结到达表（workload/tools/make_arrivals.py）到点即启动，不等前面的任务；
在途上限 --max-inflight（触顶等待记 admission_wait_s，计入时延与时限）；同模板在途上限 --template-inflight（默认 0 不限；显式启用时突发行豁免，
泊松行因此等待单列 template_hold_s，不计入时延与时限，并报告被扣留到达占比）；时限自（有效）到达时刻起算；
GPU·h = 卡数 × 稳态窗口 × 轮数，只数 phase = steady（含突发）的任务，爬坡段 phase = ramp；--cpuset 时每个在途任务绑定固定 cpuset 槽位。
同时由 runner/gaac_canary.py 的校验线程发 C1/C2/C3 在线一致性校验，结果写入 kv_hard_gates（误命中或跨会话泄漏 > 0 即成绩作废）。
统计量另按 runner/gaac_stats.py 的两级 bootstrap 写入 stats.concurrent（含稳态检验、突发恢复与分辨率）。

    python3 runner/gaac_eval_runner.py --adapter cc \\
        --tasks 'runner/examples/tasks/*/task.json' --team demo --gpus 4 \\
        --upstream http://10.0.0.2:30000 --model deepseek-flash \\
        --search-upstream https://search-api.example --work /data/gaac/eval/demo

    # 开环混合流：冻结到达表沿用种子与时长，λ 取 1.0 任务/分钟
    python3 runner/gaac_eval_runner.py --adapter cc --tasks '<封存题>/*/task.json' --team demo --gpus 16 --repeats 3 \\
        --arrival open --arrivals workload/datasets/mix-v0/arrivals.jsonl --rate 1.0 --cpuset --cpus 4 --mem-mb 8192 \\
        --upstream http://10.0.0.2:30000 --model deepseek-flash --work /data/gaac/eval/demo-l1

产出（<work>/）：summary.json（gaac-eval-summary/1.1）、scorecard-input.json（gaac-scorecard-input/0）、
records/<赛道>/<run_id>.row.public.json、gateway/（计量日志、请求体与 capture/ 全量录制）、runs/<run_id>/（交付物、日志、trial.json）、
report/（eval_figure.svg、eval_report.html、scorecard.svg、scorecard.md、pareto_*.svg，--no-report 时不生成）。
只用标准库（Python 3.9+）。
"""
# GAAC AgentX Plus modification: close text file readers.
import argparse
import glob
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(REPO, "trace_quality", "tools"))
sys.path.insert(0, os.path.join(REPO, "edgepod", "ops-suite", "lib"))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(REPO, "workload", "tools"))
sys.path.insert(0, os.path.join(REPO, "edgepod", "gateway"))
import tq_content  # noqa: E402
import tq_rules  # noqa: E402
import gaac_stats as gs  # noqa: E402
import gaac_canary  # noqa: E402
import gaac_egress  # noqa: E402
import gaac_peer  # noqa: E402
import make_arrivals  # noqa: E402
from common import audit_artifact_tree  # noqa: E402

GATEWAY = os.path.join(REPO, "edgepod", "gateway", "gaac_gateway.py")
SCORECARD = os.path.join(REPO, "scorecard", "tools", "scorecard.py")
EVAL_FIGURE = os.path.join(REPO, "scorecard", "tools", "eval_figure.py")
TRACK_LABEL = {"finance": "财报", "deep-research": "深度调研", "ppt": "PPT"}
KILL_GRACE_S = 10
LEFTOVER_GRACE_S = 5
# 常见运行时的线程数变量：全部对齐到 CPU 配额，防止选手进程按宿主机核数开线程
THREAD_VARS = ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS",
               "VECLIB_MAXIMUM_THREADS", "RAYON_NUM_THREADS", "TOKIO_WORKER_THREADS", "GOMAXPROCS",
               "UV_THREADPOOL_SIZE", "JULIA_NUM_THREADS")


def log(msg):
    print(f"[gaac-eval] {msg}", flush=True)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def read_jsonl(path):
    """读 JSONL。开环并发下计量网关仍在追加写，末行可能只写了一半：只容忍末尾那一行不完整，其余行解析失败照常报错。"""
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        lines = [line for line in f if line.strip()]
    out = []
    for i, line in enumerate(lines):
        try:
            out.append(json.loads(line))
        except ValueError:
            if i != len(lines) - 1 or line.endswith("\n"):
                raise
    return out


# ---------------------------------------------------------------- CPU 配额

def cgroup_cpus():
    """读取本进程所在 cgroup 的 CPU 配额（v2 cpu.max，v1 cfs_quota/period）与亲和性，返回可用核数。"""
    n = os.cpu_count() or 1
    if hasattr(os, "sched_getaffinity"):
        n = len(os.sched_getaffinity(0))
    try:
        quota, period = open("/sys/fs/cgroup/cpu.max").read().split()[:2]
        if quota != "max":
            n = min(n, max(1, int(quota) // int(period)))
    except (OSError, ValueError):
        pass
    try:
        quota = int(open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read())
        period = int(open("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read())
        if quota > 0:
            n = min(n, max(1, quota // period))
    except (OSError, ValueError):
        pass
    return n


def resource_env(a):
    cpus = a.cpus or a.detected_cpus
    env = {"GAAC_CPU_LIMIT": str(cpus)}
    env.update({k: str(cpus) for k in THREAD_VARS})
    if a.mem_mb:
        env["GAAC_MEM_LIMIT_MB"] = str(a.mem_mb)
    return env


def wrap_cgroup(a, cmd, slot=None):
    """--cgroup-scope：在 Linux 上用 systemd-run 把选手进程放进带 CPUQuota/MemoryMax 的临时 scope；
    slot（开环并发时的 cpuset 槽位）给定时另加 AllowedCPUs/AllowedMemoryNodes。不用 systemd 时用 numactl 或 taskset 绑核。"""
    cpus = ",".join(str(c) for c in slot["cpus"]) if slot else None
    if a.cgroup_scope:
        props = [f"CPUQuota={100 * (a.cpus or a.detected_cpus)}%"] + ([f"MemoryMax={a.mem_mb}M"] if a.mem_mb else [])
        if slot:
            props.append(f"AllowedCPUs={cpus}")
            if slot.get("node") is not None:
                props.append(f"AllowedMemoryNodes={slot['node']}")
        return ["systemd-run", "--user", "--scope", "--quiet"] + [x for p in props for x in ("-p", p)] + cmd
    if slot and shutil.which("numactl") and slot.get("node") is not None:
        return ["numactl", f"--physcpubind={cpus}", f"--membind={slot['node']}"] + cmd
    if slot and shutil.which("taskset"):
        return ["taskset", "-c", cpus] + cmd
    return cmd


class CpusetPool:
    """开环并发下的槽位公平（规约 v2 第 7 节）：把本机可用核按 NUMA 节点切成 --cpus 大小的固定槽位，每个在途任务独占一个。
    槽位用尽时该任务不绑核并记 oversubscribed（成绩单可见）。非 Linux 或未开 --cpuset 时不绑核。"""

    def __init__(self, a):
        self.lock = threading.Lock()
        self.free, self.enabled = [], False
        if not a.cpuset or not hasattr(os, "sched_getaffinity"):
            return
        avail = sorted(os.sched_getaffinity(0))
        reserve = set(avail[:a.reserve_cpus])  # 留给运行器、计量网关与校验请求
        nodes = {}
        for d in sorted(glob.glob("/sys/devices/system/node/node[0-9]*")):
            try:
                nodes[int(d.rsplit("node", 1)[1])] = parse_cpulist(open(os.path.join(d, "cpulist")).read())
            except (OSError, ValueError):
                pass
        if not nodes:
            nodes = {None: avail}
        size = a.cpus or 4
        for node, cpus in sorted(nodes.items(), key=lambda kv: (kv[0] is None, kv[0] or 0)):
            mine = [c for c in cpus if c in avail and c not in reserve]
            for i in range(0, len(mine) - size + 1, size):
                self.free.append({"cpus": mine[i:i + size], "node": node})
        self.enabled = True
        self.total = len(self.free)

    def take(self):
        with self.lock:
            return self.free.pop(0) if self.free else None

    def give(self, slot):
        if slot:
            with self.lock:
                self.free.insert(0, slot)


def parse_cpulist(s):
    out = []
    for part in s.strip().split(","):
        if "-" in part:
            lo, hi = part.split("-")
            out += range(int(lo), int(hi) + 1)
        elif part:
            out.append(int(part))
    return out


# ---------------------------------------------------------------- 计量网关

def agent_version(a):
    """记录被测框架的版本（配置留档，规约第 4.7 节）。"""
    if a.driver not in DRIVER_BIN:
        return None
    try:
        r = subprocess.run([a.agent_bin or DRIVER_BIN[a.driver], "--version"], capture_output=True, text=True, timeout=30)
        return (r.stdout or r.stderr).strip().splitlines()[0][:120] if (r.stdout or r.stderr).strip() else None
    except (OSError, subprocess.SubprocessError):
        return None


def start_gateway(a, gw_dir, port=None):
    port = port or free_port()
    cmd = [sys.executable, GATEWAY, "--listen", f"127.0.0.1:{port}", "--upstream", a.upstream,
           "--team", a.team, "--log", os.path.join(gw_dir, "requests.jsonl"), "--bodies", gw_dir,
           "--capture", os.path.join(gw_dir, "capture")]
    for spec in a.tool_upstream:
        cmd += ["--tool-upstream", spec]
    if a.search_upstream:
        cmd += ["--search-upstream", a.search_upstream]
    if a.anthropic_upstream:
        cmd += ["--anthropic-upstream", a.anthropic_upstream]
    if a.takeover_port:  # 透明端口接管：计量网关占标准推理端口，无前缀请求按对端进程归属到 trial
        cmd += ["--takeover", f"127.0.0.1:{a.takeover_port}", "--session-registry", a.registry.path]
    env = dict(os.environ)
    if a.upstream_key:
        env["GAAC_UPSTREAM_KEY"] = a.upstream_key
    if a.search_key:
        env["GAAC_SEARCH_KEY"] = a.search_key
    err = open(os.path.join(gw_dir, "gateway.stderr.log"), "ab")
    proc = subprocess.Popen(cmd, env=env, stdout=err, stderr=err, start_new_session=True)
    for _ in range(100):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return proc, f"http://127.0.0.1:{port}"
        except OSError:
            time.sleep(0.1)
    raise SystemExit("计量网关未能启动，见 " + os.path.join(gw_dir, "gateway.stderr.log"))


# ---------------------------------------------------------------- 选手进程

def group_commands(pgid):
    """列出进程组内仍存活的进程命令行（供残留进程判定与复核）。"""
    try:
        out = subprocess.run(["ps", "-axo", "pgid=,command="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ["<ps 不可用>"]
    cmds = []
    for line in out.splitlines():
        g, _, cmd = line.strip().partition(" ")
        if g == str(pgid):
            cmds.append(cmd.strip()[:300])
    return cmds or ["<进程组仍存活，未列出命令>"]


def group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


MCP_SERVER = os.path.join(REPO, "edgepod", "gateway", "gaac_search_mcp.py")
DRIVERS = ("claude", "codex", "agy", "cmd", "run_task")
DRIVER_ALIASES = {"cc": "claude"}
DRIVER_BIN = {"claude": "claude", "codex": "codex", "agy": "agy"}


SECRET_ENV = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.I)
# 运行器自己写给 Agent 的占位 key，不是秘密，留档时照写
PLACEHOLDER_ENV = {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"}


def task_prompt(task, search_mcp=False):
    """把 task.json 转成发给标准 CLI 的自然语言提示：题面 + 交付物清单 + 工作目录约定 + 检索接口。
    检索写成普通 HTTP 接口（环境变量名而不是具体地址，同一题各轮提示逐字相同）；--search-mcp 时另提 MCP 工具名。"""
    wanted = [d["path"] for d in task.get("deliverables") or []]
    lines = [task["prompt"].strip(), "",
             "Save these deliverables as files in the current working directory: " + ", ".join(wanted) + "."]
    if task.get("needs_search", task["track"] == "deep-research"):
        lines.append("For web research use the HTTP search API in the environment variable GAAC_SEARCH_URL: "
                     "POST $GAAC_SEARCH_URL/v1/search with JSON {\"query\": \"...\"} and "
                     "POST $GAAC_SEARCH_URL/v1/read with JSON {\"url\": \"...\"}"
                     + (" (the MCP tools gaac_web_search and gaac_read_url call the same API)" if search_mcp else "")
                     + "; the native endpoints GET $GAAC_SEARCH_URL/searxng/search?q=...&format=json and "
                     "POST $GAAC_SEARCH_URL/agent-reach with JSON {\"argv\": [\"web\", \"read\", \"https://...\"]} also work. "
                     "Cite only URLs you actually retrieved.")
    lines.append("When every deliverable is written, stop.")
    return "\n".join(lines)


def toml_str(x):
    return json.dumps(x)  # TOML 基本字符串与 JSON 字符串转义兼容


def driver_cmd(a, task, out_dir, run_dir, env):
    """按驱动拼出启动命令。claude / codex / agy 用各自的标准无头模式；cmd 用 --agent-cmd 模板；run_task 为可选兼容。"""
    prompt = task_prompt(task, a.search_mcp)
    with open(os.path.join(run_dir, "prompt.md"), "w", encoding="utf-8") as f:
        f.write(prompt + "\n")
    mcp = {"command": sys.executable, "args": [MCP_SERVER], "env": {"GAAC_SEARCH_URL": env["GAAC_SEARCH_URL"]}}
    mcp_path = os.path.join(run_dir, "mcp.json")
    with open(mcp_path, "w", encoding="utf-8") as f:
        json.dump({"mcpServers": {"gaac_search": mcp}}, f, ensure_ascii=False, indent=1)
    bin_ = a.agent_bin or DRIVER_BIN.get(a.driver)
    extra = shlex.split(a.agent_args) if a.agent_args else []
    use_mcp = a.search_mcp
    if a.driver == "claude":
        env.update({"ANTHROPIC_AUTH_TOKEN": env.pop("ANTHROPIC_API_KEY"), "ANTHROPIC_MODEL": a.model,
                    "ANTHROPIC_DEFAULT_OPUS_MODEL": a.model, "ANTHROPIC_DEFAULT_SONNET_MODEL": a.model,
                    "ANTHROPIC_DEFAULT_HAIKU_MODEL": a.model, "CLAUDE_CODE_SUBAGENT_MODEL": a.model,
                    "DISABLE_AUTOUPDATER": "1", "DISABLE_TELEMETRY": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})
        # --strict-mcp-config 始终加上：不开 --search-mcp 时给一个空配置，CLI 也不会去读宿主机上别的 MCP 服务器
        if not use_mcp:
            mcp_path = os.path.join(run_dir, "mcp.empty.json")
            with open(mcp_path, "w", encoding="utf-8") as f:
                json.dump({"mcpServers": {}}, f)
        return [bin_, "-p", prompt, "--output-format", "json", "--dangerously-skip-permissions", "--model", a.model,
                "--mcp-config", mcp_path, "--strict-mcp-config", "--disallowedTools", "WebSearch,WebFetch"] + extra
    if a.driver == "codex":
        env["CODEX_HOME"] = os.path.join(env["HOME"], ".codex")
        os.makedirs(env["CODEX_HOME"], exist_ok=True)
        cfg = {"model_provider": toml_str("gaac"), "model_providers.gaac.name": toml_str("gaac"),
               "model_providers.gaac.base_url": toml_str(env["OPENAI_BASE_URL"]),
               "model_providers.gaac.wire_api": toml_str(a.codex_wire_api),
               "model_providers.gaac.env_key": toml_str("OPENAI_API_KEY"),
               "web_search": toml_str("disabled"),
               # 关掉启动时联网拉取插件仓库等与答题无关的外联（空 HOME 下每次都会 git clone，并在退出后残留）
               **{f"features.{f}": "false" for f in ("plugins", "remote_plugin", "apps", "image_generation",
                                                     "browser_use", "computer_use")}}
        if use_mcp:
            cfg.update({"mcp_servers.gaac_search.command": toml_str(sys.executable),
                        "mcp_servers.gaac_search.args": "[" + toml_str(MCP_SERVER) + "]",
                        "mcp_servers.gaac_search.env": "{GAAC_SEARCH_URL=" + toml_str(env["GAAC_SEARCH_URL"]) + "}"})
        return [bin_, "exec", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox", "-C", out_dir,
                "-m", a.model] + [x for k, v in cfg.items() for x in ("-c", f"{k}={v}")] + extra + [prompt]
    if a.driver == "agy":
        settings = {"mcpServers": {"gaac_search": mcp}} if use_mcp else {}
        if a.agy_settings:  # 赛务提供的会话设置（如 customModels），与 MCP 配置合并
            settings.update(json.load(open(a.agy_settings, encoding="utf-8")))
            if use_mcp:
                settings.setdefault("mcpServers", {})["gaac_search"] = mcp
        spath = os.path.join(run_dir, "agy-settings.json")
        with open(spath, "w", encoding="utf-8") as f:
            json.dump(settings, f, ensure_ascii=False, indent=1)
        return [bin_, "-p", prompt, "--output-format", "json", "--dangerously-skip-permissions", "--settings", spath] + \
            (["--model", a.agy_model] if a.agy_model else []) + extra
    if a.driver == "cmd":
        prompt_file = os.path.join(run_dir, "prompt.md")
        return [part.format(prompt=prompt, prompt_file=prompt_file, workdir=out_dir, mcp_config=mcp_path,
                            model=a.model, task=os.path.abspath(task["_path"]))
                for part in shlex.split(a.agent_cmd)]
    return [os.path.join(a.agent_dir, "run_task"), "--task", os.path.abspath(task["_path"]), "--out", out_dir]


def run_agent(a, task_path, task, out_dir, run_dir, base_url, run_id, extra_env, rep, limit_override=None, slot=None):
    """以独立进程组启动选手 Agent。工作目录即交付目录；只传白名单与标准环境变量；HOME 指向本次运行的空目录，
    防止读取宿主机上的个人配置、凭据或缓存。"""
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "TMPDIR", "USER", "SHELL")}
    track = task["track"]
    home = os.path.join(run_dir, "home")
    os.makedirs(home, exist_ok=True)
    env["HOME"] = home if a.isolate_home else os.environ.get("HOME", home)
    env.update(resource_env(a))
    # 透明端口接管时模型地址就是标准推理端口，不带路由前缀（选手硬编码 http://127.0.0.1:<端口>/v1 也一样录制）
    model_root = f"http://127.0.0.1:{a.takeover_port}" if a.takeover_port else f"{base_url}/s/{run_id}/t/{track}"
    env.update({
        "OPENAI_BASE_URL": f"{model_root}/v1",
        "OPENAI_API_KEY": "gaac",
        "ANTHROPIC_BASE_URL": model_root,
        "ANTHROPIC_API_KEY": "gaac",
        "OPENAI_MODEL": a.model,
        "ANTHROPIC_MODEL": a.model,
        "GAAC_MODEL": a.model,
        "GAAC_SEARCH_URL": f"{base_url}/s/{run_id}/search",
        **({"GAAC_TOOL_URL": f"{base_url}/s/{run_id}/tool"} if a.tool_upstream else {}),
        "GAAC_TASK_ID": task["task_id"],
        "GAAC_TRIAL_ID": run_id,
        "GAAC_REPEAT": str(rep),
        "GAAC_TRACK": track,
    })
    for kv in a.agent_env + extra_env:
        k, _, v = kv.partition("=")
        env[k] = v
    limit = task.get("time_limit_s") or a.default_time_limit
    if limit_override is not None:  # 开环：时限自到达时刻起算，扣掉准入等待
        limit = max(0.001, limit_override)
    task["_path"] = task_path
    cmd = wrap_cgroup(a, driver_cmd(a, task, out_dir, run_dir, env), slot)
    # 标准适配器只留检索与工具的 HTTP 地址（GAAC_SEARCH_URL、GAAC_TOOL_URL）；其余 GAAC_* 只给 run_task 兼容方式
    if a.driver != "run_task":
        keep = {"GAAC_SEARCH_URL", "GAAC_TOOL_URL"}
        for k in [k for k in env if k.startswith("GAAC_") and k not in keep]:
            env.pop(k)
    with open(os.path.join(run_dir, "command.json"), "w", encoding="utf-8") as f:
        json.dump({"driver": a.driver, "argv": cmd, "cwd": out_dir, "cpuset": slot}, f, ensure_ascii=False, indent=1)
    with open(os.path.join(run_dir, "env.json"), "w", encoding="utf-8") as f:
        json.dump({k: ("<redacted>" if SECRET_ENV.search(k) and k not in PLACEHOLDER_ENV else v) for k, v in sorted(env.items())},
                  f, ensure_ascii=False, indent=1)
    t0 = time.time()
    killed_by_runner = False
    with open(os.path.join(run_dir, "agent.stdout.log"), "wb") as so, open(os.path.join(run_dir, "agent.stderr.log"), "wb") as se:
        cwd = a.agent_dir if a.driver == "run_task" else out_dir
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=so, stderr=se, start_new_session=True, stdin=subprocess.DEVNULL)
        pgid = proc.pid
        if a.takeover_port:
            a.registry.add(run_id, pgid, track)
        auditor = getattr(a, "egress", None)
        if auditor is not None:  # 外联检测审计：白名单 = 回环 + 计量网关地址 + 明确配置的内部服务
            allow = gaac_egress.Allowlist(a.egress_allow, allow_dns=a.egress_allow_dns)
            allow.add_env_urls(env)
            auditor.register(run_id, pgid, allow)
        timed_out = False
        try:
            proc.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(pgid, signal.SIGTERM)
            try:
                proc.wait(timeout=KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                pass
            deadline = time.time() + KILL_GRACE_S
            while group_alive(pgid) and time.time() < deadline:
                time.sleep(0.2)
            if group_alive(pgid):
                killed_by_runner = True
                os.killpg(pgid, signal.SIGKILL)
                proc.wait()
                time.sleep(0.5)
        # 正常退出的选手也不得留下后台进程；给 LEFTOVER_GRACE_S 秒让 MCP 子进程等随父进程自然退出
        deadline = time.time() + LEFTOVER_GRACE_S
        while group_alive(pgid) and time.time() < deadline:
            time.sleep(0.2)
        leftover_cmds = group_commands(pgid) if group_alive(pgid) else []
        # 运行器自己配置的 MCP 检索服务器不算选手的残留进程
        leftover = any(MCP_SERVER not in c for c in leftover_cmds)
        if auditor is not None:
            net_audit, egress_violations = auditor.finish(run_id)
        else:
            net_audit, egress_violations = {"schema": "gaac-network-audit/1", "status": "off", "violation_count": 0}, []
        if leftover_cmds:
            os.killpg(pgid, signal.SIGKILL)
            time.sleep(0.5)
        if a.takeover_port:
            a.registry.remove(run_id)
    t1 = time.time()
    return {"started_unix": t0, "ended_unix": t1, "wall_s": round(t1 - t0, 3), "time_limit_s": limit,
            "exit_code": proc.returncode, "timed_out": timed_out,
            "leftover_processes": leftover, "leftover_commands": leftover_cmds[:10],
            "group_clean": not group_alive(pgid), "killed_by_runner": killed_by_runner,
            "network_audit": net_audit, "egress_violations": egress_violations}


# ---------------------------------------------------------------- 契约与对账

def check_contract(task, out_dir, proc):
    problems = []
    if proc.get("not_started"):
        problems.append(f"准入排队已耗尽时限（自到达起 {proc['time_limit_s']} 秒），未启动")
    elif proc["timed_out"]:
        problems.append(f"超时（{proc['time_limit_s']} 秒）被进程组强杀")
    elif proc["exit_code"] != 0:
        problems.append(f"启动命令退出码 {proc['exit_code']}")
    if proc["leftover_processes"]:
        names = sorted({os.path.basename(c.split()[0]) for c in proc.get("leftover_commands") or [] if c and MCP_SERVER not in c})
        problems.append("退出后仍有残留子进程，已强杀" + (f"（{'、'.join(names[:4])}）" if names else ""))
    files = []
    for d in task.get("deliverables") or []:
        p = os.path.join(out_dir, d["path"])
        size = os.path.getsize(p) if os.path.isfile(p) else None
        files.append({"path": d["path"], "bytes": size})
        if size is None:
            problems.append(f"缺交付物 {d['path']}")
        elif size < d.get("min_bytes", 1):
            problems.append(f"交付物 {d['path']} 只有 {size} 字节")
    return {"ok": not problems, "problems": problems, "deliverables": files}


def check_accounting(reqs):
    """reqs 为本次运行的请求；零命中省略 cached_tokens 的请求应先经 gs.reconcile_cached_omission 处理。"""
    model = [r for r in reqs if r.get("kind") == "model"]
    ok = [r for r in model if r.get("status") == "ok"]
    bad = [{"request_id": r["request_id"], "missing": r.get("missing") or []} for r in ok if r.get("accounting") != "ok"]
    problems = []
    if not ok:
        problems.append("计量网关没有记到任何成功的模型请求（未走 OPENAI_BASE_URL 或全部失败）")
    if bad:
        problems.append(f"{len(bad)} 个模型请求缺对账字段：" + "、".join(sorted({m for b in bad for m in b['missing']})))
    why = {gs.BLOCK_NOTES["shared_prefix"]: "续接轮次已有可复用前缀，不按零命中处理",
           gs.BLOCK_NOTES["prefix_unknown"]: "计量网关没有前缀记录，不按零命中处理",
           gs.BLOCK_NOTES["no_evidence"]: "同一运行与同一引擎此前都没有 cached_tokens 上报，疑似引擎不支持或计量缺失"}
    for note, text in why.items():
        n = sum(1 for r in ok if note in (r.get("accounting_notes") or []))
        if n:
            problems.append(f"其中 {n} 个只缺 cached_tokens：{text}")
    omitted = [r for r in ok if gs.ZERO_NOTE in (r.get("accounting_notes") or [])]
    search = [r for r in reqs if r.get("kind") == "search"]
    tool = [r for r in reqs if r.get("kind") == "tool"]

    def total(k):
        vals = [r.get(k) for r in ok]
        return None if any(v is None for v in vals) or not vals else sum(vals)
    return {"ok": not problems, "problems": problems, "incomplete_requests": bad[:20],
            "model_requests": len(model), "model_ok": len(ok), "search_requests": len(search),
            "search_ok": sum(1 for r in search if r.get("status") == "ok"),
            "tool_requests": len(tool), "tool_ok": sum(1 for r in tool if r.get("status") == "ok"),
            "input_tokens": total("input_tokens"), "output_tokens": total("output_tokens"),
            "cached_tokens": total("cached_tokens"),
            # 上游零命中时省略 cached_tokens、按三条判据计为 0 的请求数（诊断用，对应请求记 accounting_notes）
            "cached_tokens_omitted_as_zero": len(omitted),
            "cached_tokens_omitted_request_ids": [r["request_id"] for r in omitted][:20]}


# ---------------------------------------------------------------- 全量记录

def file_entry(path, rel):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return {"path": rel, "bytes": os.path.getsize(path), "sha256": h.hexdigest()}


def output_manifest(out_dir):
    """产出目录全部条目：普通文件带字节数与 SHA-256，软链只记指向，不跟随。"""
    items = []
    for root, dirs, files in os.walk(out_dir):
        dirs.sort()
        for name in sorted(files) + [d for d in dirs if os.path.islink(os.path.join(root, d))]:
            p = os.path.join(root, name)
            rel = os.path.relpath(p, out_dir)
            if os.path.islink(p):
                items.append({"path": rel, "symlink": os.readlink(p)})
            elif os.path.isfile(p):
                items.append(file_entry(p, rel))
            else:
                items.append({"path": rel, "special": True})
    return items


def capture_summary(gw_dir, run_id, reqs):
    path = os.path.join(gw_dir, "capture", re.sub(r"[^A-Za-z0-9._-]", "_", run_id) + ".jsonl")
    by_kind = {}
    for r in reqs:
        by_kind[r.get("kind")] = by_kind.get(r.get("kind"), 0) + 1
    n = len(read_jsonl(path)) if os.path.exists(path) else 0
    return {"file": os.path.relpath(path, os.path.dirname(gw_dir)) if os.path.exists(path) else None,
            "exchanges": n, "requests": len(reqs), "by_kind": by_kind,
            "complete": n >= len(reqs), "request_ids": [r["request_id"] for r in reqs]}


def write_trial_record(a, run_id, task, task_path, rep, attempt, run_dir, out_dir, proc, capture):
    """runs/<run_id>/trial.json：一次运行的输入、输出与计量网关录制的索引，用 trial_id 与 gateway/capture/<run_id>.jsonl 关联。"""
    def logged(name):
        p = os.path.join(run_dir, name)
        return file_entry(p, name) if os.path.isfile(p) else None
    rec = {
        "schema": "gaac-trial-capture/1", "trial_id": run_id, "task_id": task["task_id"], "track": task["track"],
        "repeat": rep, "attempt": attempt, "team": a.team, "adapter": a.driver, "model": a.model,
        "input": {"task": logged("task.json"), "task_source": task_path, "prompt": logged("prompt.md"),
                  "command": logged("command.json"), "env": logged("env.json")},
        "process": {k: proc.get(k) for k in ("started_unix", "ended_unix", "wall_s", "time_limit_s", "exit_code",
                                             "timed_out", "not_started", "killed_by_runner", "leftover_processes")},
        "stdout": logged("agent.stdout.log"), "stderr": logged("agent.stderr.log"),
        "outputs": output_manifest(out_dir),
        "gateway_capture": capture,
        # 外联检测审计：白名单以外的对外连接逐条列在 egress_violations，供判分与复核
        "network_audit": dict(proc.get("network_audit") or {"schema": "gaac-network-audit/1", "status": "not_started",
                                                           "violation_count": 0}, enforcement=a.egress_audit),
        "egress_violations": proc.get("egress_violations") or [],
    }
    with open(os.path.join(run_dir, "trial.json"), "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)
    return rec


# ---------------------------------------------------------------- 判分

def rubric_check(c, out_dir):
    path = os.path.join(out_dir, c.get("file", ""))
    text = pathlib.Path(path).read_text(encoding="utf-8", errors="replace") if os.path.isfile(path) else ""
    t = c["type"]
    if t == "exists":
        return 1.0 if text.strip() else 0.0
    if t == "min_chars":
        return min(1.0, len(text.strip()) / c["value"])
    if t == "contains_all":
        vals = c["values"]
        return sum(1 for v in vals if v.lower() in text.lower()) / len(vals)
    if t == "contains_any":
        return 1.0 if any(v.lower() in text.lower() for v in c["values"]) else 0.0
    if t == "regex":
        return 1.0 if re.search(c["pattern"], text, re.I | re.M) else 0.0
    if t == "min_urls":
        return min(1.0, len(set(tq_content.URL.findall(text))) / c["value"])
    if t == "min_headings":
        return min(1.0, len(re.findall(r"^#{1,3} ", text, re.M)) / c["value"])
    raise ValueError(f"未知判分项类型 {t}")


def grade(task, task_path, out_dir, run_dir):
    g = task.get("grading") or {}
    if g.get("kind") == "command":
        cmd = [s.format(task=task_path, out=out_dir, run=run_dir) for s in g["cmd"]]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=g.get("timeout_s", 1800),
                             cwd=os.path.dirname(task_path))
        if res.returncode != 0:
            return {"quality_score": None, "scorer": "command", "error": res.stderr[-500:]}
        obj = json.loads(res.stdout)
        agg = ((obj.get("aggregate_result") or {}).get("results") or [obj])[0]
        return {"quality_score": agg.get("quality_score"), "quality_pass": agg.get("quality_pass"),
                "scorer": "command", "criteria": agg.get("criteria") or []}
    checks = g.get("checks") or []
    crit, num, den = [], 0.0, 0.0
    for c in checks:
        s = rubric_check(c, out_dir)
        w = c.get("weight", 1)
        crit.append({"criterion": c["id"], "weight": w, "score": round(s, 4)})
        num += w * s
        den += w
    return {"quality_score": round(100 * num / den, 2) if den else None, "quality_pass": None,
            "scorer": "gaac-rubric/1", "criteria": crit}


# ---------------------------------------------------------------- 轨迹审计

def responses_as_chat(text):
    """OpenAI Responses 请求体（input 条目）改写成 Chat 消息，供 trace_quality 统一计算工具调用签名与结果哈希。"""
    try:
        j = json.loads(text)
    except ValueError:
        return text
    if not isinstance(j, dict) or "messages" in j or not isinstance(j.get("input"), list):
        return text
    msgs = [{"role": "system", "content": j["instructions"]}] if j.get("instructions") else []
    for it in j["input"]:
        if not isinstance(it, dict):
            continue
        t = it.get("type") or ("message" if "role" in it else None)
        if t == "message":
            c = it.get("content")
            if isinstance(c, list):
                c = "".join(x.get("text") or "" for x in c if isinstance(x, dict))
            msgs.append({"role": it.get("role") or "user", "content": c or ""})
        elif t == "function_call":
            call = {"id": it.get("call_id"), "type": "function",
                    "function": {"name": it.get("name"), "arguments": it.get("arguments") or ""}}
            if msgs and msgs[-1]["role"] == "assistant" and "tool_calls" in msgs[-1]:
                msgs[-1]["tool_calls"].append(call)
            else:
                msgs.append({"role": "assistant", "content": "", "tool_calls": [call]})
        elif t == "function_call_output":
            out = it.get("output")
            msgs.append({"role": "tool", "tool_call_id": it.get("call_id"),
                         "content": out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)})
    j = dict(j, messages=msgs)
    j.pop("input", None)
    return json.dumps(j, ensure_ascii=False)


def build_session(run_id, task, track, reqs, gw_dir, deliverables_n, out_dir, outcome):
    """计量日志 + 请求体 → trace_quality 规范化会话（basis A：工具调用签名与结果哈希来自请求体）。"""
    model = sorted((r for r in reqs if r.get("kind") == "model"), key=lambda r: r["started_unix"])
    content = tq_content.Run(run_id)
    for r in model:
        for sub, kind in (("bodies", "bodies"), ("resp", "resp")):
            p = os.path.join(gw_dir, sub, r["id"] + ".json")
            if os.path.exists(p):
                text = pathlib.Path(p).read_text(encoding="utf-8", errors="replace")
                content.add(kind, r["id"] + ".json", responses_as_chat(text) if kind == "bodies" else text)
    content.rows = [{"id": r["id"], "ts": r["started_unix"], "status": r.get("http_status"), "agent_id": r.get("agent_id"),
                     "path": r["path"], "prompt_tokens": r.get("input_tokens"), "completion_tokens": r.get("output_tokens"),
                     "cached_tokens": r.get("cached_tokens"), "finish_reason": r.get("finish_reason")} for r in model]
    rows = content.finish()["requests"]
    turns, failed, prev_end, prev_keys, last_of, resp_calls = [], [], {}, {}, {}, {}
    for r, c in zip(model, rows):
        agent = c["agent"]
        if r.get("status") != "ok":
            failed.append({"pos": len(turns), "status": r.get("http_status") or "disconnect"})
            continue
        keys = content.bodies.get(r["id"])
        q = {"agent": agent, "t": r["started_unix"], "api": r.get("e2e_s") or 0.0,
             "think": (r["started_unix"] - prev_end[agent]) if agent in prev_end else None,
             "inp": r.get("input_tokens") or 0, "out": r.get("output_tokens") or 0, "hids": [],
             "finish": r.get("finish_reason"), "status": r.get("http_status"),
             "retry": bool(keys) and keys == prev_keys.get(agent), "calls": [], "res": []}
        p = last_of.get(agent)
        if p is not None:  # 本请求里新出现的工具调用和结果，属于同一 agent 的上一轮回复
            turns[p]["calls"] += c["calls"]
            turns[p]["res"] += c["res"]
        last_of[agent] = len(turns)
        resp_calls[len(turns)] = c["resp_calls"]
        prev_end[agent] = r["started_unix"] + (r.get("e2e_s") or 0.0)
        prev_keys[agent] = keys
        turns.append(q)
    for agent, i in last_of.items():  # 最后一轮回复里的工具调用（之后没有请求承接）
        turns[i]["calls"] += resp_calls.get(i) or []
    span = (max(r["started_unix"] + (r.get("e2e_s") or 0) for r in model) - model[0]["started_unix"]) if model else 0.0
    waste = sum((q["inp"] + q["out"]) for q in turns if q["retry"])
    total = sum(q["inp"] + q["out"] for q in turns)
    report = None
    if track == "deep-research":
        md = [d["path"] for d in task.get("deliverables") or [] if d["path"].endswith(".md")]
        cited = set()
        for m in md:
            p = os.path.join(out_dir, m)
            if os.path.isfile(p):
                cited |= tq_content.url_hashes(pathlib.Path(p).read_text(encoding="utf-8", errors="replace"))
        report = {"available": True, "cited": sorted(cited)}
    # 引文依据：计量网关留存了检索回复时，只认成功的检索与读取回复里出现过的 URL（以及成功读取的目标 URL）；
    # Agent 自己在工具调用参数里写出的 URL 不算检索过。没有检索留存时退回消息历史口径。
    urls_seen = sorted(content.urls)
    search = [r for r in reqs if r.get("kind") == "search"]
    if search and os.path.isdir(os.path.join(gw_dir, "search")):
        grounded = set()
        for r in search:
            p = os.path.join(gw_dir, "search", r["id"] + ".json")
            if r.get("status") != "ok" or not os.path.exists(p):
                continue
            rec = json.loads(pathlib.Path(p).read_text(encoding="utf-8"))
            grounded |= tq_content.url_hashes(rec.get("response"))
            if (rec.get("path") or "").rstrip("/").endswith("/read") or rec.get("action") == "read":
                grounded |= tq_content.url_hashes(rec.get("request"))
        urls_seen = sorted(grounded)
    return {"session_id": run_id, "set": "gaac-eval", "agent": "contestant", "model": (model[0].get("model") if model else None),
            "task": TRACK_LABEL.get(track, track), "timing": "measured", "public": True, "basis": "A", "outcome": outcome,
            "duration_s": round(span, 3), "turns": turns, "failed": failed, "deliverables_expected": True,
            "deliverables_n": deliverables_n, "report": report, "urls_seen": urls_seen,
            "profile": {"waste_tokens": waste, "total_tokens_incl_failed": total},
            "task_budget_s": task.get("time_limit_s")}


def audit(sess):
    if not sess["turns"]:
        return {"verdict": "incomplete", "verdict_rule": "R4", "process_score": None, "metrics": {"requests": 0},
                "flags": ["no_model_turns"], "evidence": []}
    return tq_rules.evaluate(sess)


# ---------------------------------------------------------------- 一题一轮

def session_key(run_id):
    return hashlib.sha256(run_id.encode()).hexdigest()[:12]


def run_one(a, k, task_spec, rep, base_url, gw_dir, stamp, attempt=1, gw=None, arrival=None, slot=None):
    """一题一轮。arrival 给定时为开环混合流中的一个到达（seq、计划到达时刻 t_sched_unix、模板、租户、阶段、轮次），
    时限自计划到达时刻起算：准入等待与此前尝试的耗时都从时限里扣除。"""
    task_path, extra_env = task_spec
    task = json.load(open(task_path, encoding="utf-8"))
    track = task["track"]
    if arrival and arrival.get("instance_seed") and a.instance_line:
        # 同题多开时各实例的前缀自第一条用户消息起分叉（系统提示与工具定义仍跨会话共享，是多租户的真实情况）
        task = dict(task, prompt=f"任务实例：{arrival['instance_seed']}\n\n" + task["prompt"])
    if arrival:
        run_id = f"{task['task_id']}.m{arrival['round']}s{arrival['seq']:04d}.{stamp}" + (f".a{attempt}" if attempt > 1 else "")
    else:
        run_id = f"{task['task_id']}.{k:02d}r{rep}.{stamp}" + (f".a{attempt}" if attempt > 1 else "")
    run_dir = os.path.join(a.work, "runs", run_id)
    out_dir = os.path.join(run_dir, "out")
    os.makedirs(out_dir)
    with open(os.path.join(run_dir, "task.json"), "w", encoding="utf-8") as f:  # 本次实际发出的题（含实例行）
        json.dump(task, f, ensure_ascii=False, indent=1)
    limit = task.get("time_limit_s") or a.default_time_limit
    remaining, t_launch = None, time.time()
    if arrival:
        # 同模板扣留（template_hold_s）不计入时限：有效到达时刻 = 计划到达 + 扣留时长
        t_eff = arrival["t_sched_unix"] + arrival.get("template_hold_s", 0.0)
        remaining = limit - (t_launch - t_eff)
    log(f"开始 {run_id}（赛道 {track}，时限 {limit} 秒" + (f"，自到达起剩余 {remaining:.1f} 秒" if arrival else "") + "）"
        + (f"，附加环境 {extra_env}" if extra_env else ""))
    if arrival and arrival.get("drain_expired"):
        remaining = 0.0  # 排空截止前未能启动
    if remaining is not None and remaining <= 0:
        proc = {"started_unix": t_launch, "ended_unix": t_launch, "wall_s": 0.0, "time_limit_s": limit, "exit_code": None,
                "timed_out": True, "not_started": True, "leftover_processes": False, "leftover_commands": [],
                "group_clean": True, "killed_by_runner": False}
    else:
        proc = run_agent(a, os.path.abspath(task_path), task, out_dir, run_dir, base_url, run_id, extra_env, rep,
                         limit_override=remaining, slot=slot)
        if arrival:
            proc["time_limit_s"] = limit  # 报告口径仍是题目时限（自到达起算）
    time.sleep(0.3)  # 计量网关在回复发完后才写日志
    all_reqs = read_jsonl(os.path.join(gw_dir, "requests.jsonl"))
    # 零命中省略 cached_tokens：同会话或同引擎有缓存计量证据时按 0 计，全程没有证据的仍判对账缺项（见 gaac_stats）
    reqs, _ = gs.reconcile_cached_omission([r for r in all_reqs if r.get("session_id") == run_id], all_reqs)
    trial = write_trial_record(a, run_id, task, os.path.abspath(task_path), rep, attempt, run_dir, out_dir, proc,
                               capture_summary(gw_dir, run_id, reqs))
    integrity = audit_artifact_tree(pathlib.Path(out_dir))
    contract = check_contract(task, out_dir, proc)
    acct = check_accounting(reqs)
    score = grade(task, os.path.abspath(task_path), out_dir, run_dir) if contract["ok"] else \
        {"quality_score": None, "quality_pass": None, "scorer": "skipped", "criteria": [], "note": "交付物契约未通过，不判分"}
    pass_line = (task.get("grading") or {}).get("pass_score", 60)
    q = score.get("quality_score")
    outcome = "unknown" if q is None else ("pass" if q >= pass_line else "fail")
    sess = build_session(run_id, task, track, reqs, gw_dir, sum(1 for d in contract["deliverables"] if d["bytes"]), out_dir, outcome)
    tq = audit(sess)
    reasons = contract["problems"] + acct["problems"]
    for f in integrity["findings"]:
        reasons.append(f"制品树不安全：{f['rule']} {f['path']}")
    for r in reqs:
        for flag in r.get("integrity_flags") or []:
            reasons.append(f"计量诚信标记：{flag}（request_id {r['request_id']}）")
    egress = trial["egress_violations"]
    egress_flagged = [{k: v[k] for k in ("pid", "comm", "proto", "remote_ip", "remote_port", "first_seen_unix")}
                      for v in egress] if a.egress_audit == "flag" else []
    if egress_flagged:
        reasons += [gaac_egress.violation_reason(v) for v in egress[:5]]
        if len(egress) > 5:
            reasons.append(f"另有 {len(egress) - 5} 条外联违规，见 trial.json")
    if q is None and contract["ok"]:
        reasons.append("判分器没有给出结果分")
    elif q is not None and q < pass_line:
        reasons.append(f"结果分 {q} < 及格线 {pass_line}")
    if tq["verdict"] != "valid":
        reasons.append(f"轨迹判定 {tq['verdict']}（{tq['verdict_rule']}）")
    qualified = not reasons
    gw_down = gw is not None and gw.poll() is not None
    needs_search = bool(task.get("needs_search", track == "deep-research"))
    cls, events = gs.classify({"qualified": qualified, "process": proc, "integrity": integrity, "gateway_down": gw_down,
                               "egress_violations": egress_flagged,
                               "track": track, "needs_search": needs_search, "verdict": tq["verdict"], "accounting": acct},
                              reqs, a.upstream_owner)
    log(f"结束 {run_id}：{'合格' if qualified else '不合格 — ' + '；'.join(reasons)}"
        + (f"［{gs.CLASS_ZH[cls]}］" if cls else ""))
    row = {
        "schema": "gaac-foundation-row/0", "row_visibility": "public", "task_id": task["task_id"], "track_id": track,
        "task_set": task.get("task_set", "practice"), "question_version": task.get("version", "v1"),
        "run_id": run_id, "session_key": session_key(run_id),
        "gates": {"contract": contract["ok"], "accounting": acct["ok"], "reasons": contract["problems"] + acct["problems"],
                  "failure_class": cls},
        "result": {"schema": "gaac-foundation-result/0", "record_visibility": "public", "task_id": task["task_id"],
                   "track_id": track, "run_id": run_id, "scorer": {"name": score["scorer"]},
                   "quality_score": q, "quality_pass": score.get("quality_pass"), "pass_threshold": pass_line,
                   "criteria": score.get("criteria") or []},
        "process": {"status": "scored", "schema": "gaac-trace-quality/0", "rules_version": tq_rules.CFG["rules_version"],
                    "record": {"schema": "gaac-trace-quality/0", "rules_version": tq_rules.CFG["rules_version"],
                               "session_key": session_key(run_id), "source_set": "gaac-eval", "agent": "contestant",
                               "model": sess["model"], "task_label": sess["task"], "outcome": outcome, "basis": "A",
                               **{k: tq[k] for k in ("verdict", "verdict_rule", "process_score", "metrics", "flags", "evidence")}},
                    "reason": None},
        "workload": {"schema": "gaac-foundation-workload/0", "record_visibility": "public", "session_key": session_key(run_id),
                     "metrics": {"requests": acct["model_requests"], "duration_s": proc["wall_s"],
                                 "in_total": acct["input_tokens"], "out_total": acct["output_tokens"],
                                 "cached_total": acct["cached_tokens"], "search_requests": acct["search_requests"]}},
    }
    # 基建故障的运行不进成绩单输入（scorecard 按 records/<赛道>/ 通配读取），另存备查
    # 开环爬坡段（不计分）的运行另存 records-unscored/
    unscored = bool(arrival) and arrival["phase"] not in gs.SCORED_PHASES
    rec_dir = os.path.join(a.work, "records-excluded" if cls == "infrastructure" else
                           "records-unscored" if unscored else "records", track)
    os.makedirs(rec_dir, exist_ok=True)
    with open(os.path.join(rec_dir, run_id + ".row.public.json"), "w", encoding="utf-8") as f:
        json.dump(row, f, ensure_ascii=False, indent=1)
    res = {"run_id": run_id, "task_id": task["task_id"], "track": track, "agent_env": extra_env,
            "repeat": rep, "attempt": attempt, "needs_search": needs_search, "qualified": qualified, "reasons": reasons,
            "failure_class": cls, "events": events[:20], "integrity": integrity, "gateway_down": gw_down,
            "process": {k: v for k, v in proc.items() if k not in ("network_audit", "egress_violations")},
            "network_audit": {k: trial["network_audit"].get(k) for k in ("status", "backend", "samples", "violation_count",
                                                                          "violation_endpoints", "enforcement")},
            "egress_violations": egress_flagged, "contract": contract, "accounting": acct, "quality_score": q, "pass_score": pass_line,
            "verdict": tq["verdict"], "verdict_rule": tq["verdict_rule"], "trace_flags": tq["flags"],
            "evidence": tq["evidence"][:8],
            "capture": {"trial_record": os.path.relpath(os.path.join(run_dir, "trial.json"), a.work),
                        "gateway_file": trial["gateway_capture"]["file"],
                        "exchanges": trial["gateway_capture"]["exchanges"], "outputs": len(trial["outputs"])}}
    if arrival:
        res.update({
            "arrival": {k2: arrival[k2] for k2 in ("round", "seq", "t_arrive_s", "t_sched_unix", "tenant", "template",
                                                  "instance_seed", "phase") if k2 in arrival},
            # 相位与计划到达时刻写在运行记录顶层：归因与能耗窗口按 phase == steady 切片；counted 仍只表示基建剔除
            "template": arrival["template"], "phase": arrival["phase"], "round": arrival["round"],
            "arrival_unix": round(arrival["t_sched_unix"], 6), "burst": arrival.get("burst"),
            "template_hold_s": round(arrival.get("template_hold_s", 0.0), 3),
            "effective_arrival_unix": round(t_eff, 6),
            "admission_wait_s": round(max(0.0, arrival.get("t_admit_unix", t_launch) - t_eff), 3),
            "latency_s": round(proc["ended_unix"] - t_eff, 3),
            "completed_rel_s": round(proc["ended_unix"] - arrival["t0_unix"], 3),
            "cpuset": slot["cpus"] if slot else None,
            "oversubscribed": bool(a.cpuset) and slot is None,
        })
    return res


# ---------------------------------------------------------------- 开环混合流（规约 v2 第 3 节）

def load_arrivals(a):
    """--arrivals 冻结表；--rate 给定时沿用冻结表元数据里的种子、时长、配比与模板，只把稳态到达率换成 --rate 重新生成。"""
    meta, rows = make_arrivals.load(a.arrivals) if a.arrivals else (None, None)
    if a.rate is not None:
        m = meta or {}
        ph = m.get("phases") or {}
        ramp = (ph.get("ramp") or [0, 900.0])[1] if "ramp" in ph else 900.0
        steady = m.get("window_s", 3600.0)
        tpl = {t: len(v) for t, v in (m.get("templates") or {}).items()} or None
        meta, rows = make_arrivals.generate(
            a.rate, seed=m.get("seed", a.arrival_seed), ramp_s=ramp, steady_s=steady,
            burst_at_s=tuple(m.get("burst_at_s", (1200.0, 2400.0))), burst_size=m.get("burst_size", 8),
            mix=m.get("mix"), templates=tpl, tenants=m.get("tenants", 8), fanout_bursts=m.get("fanout_bursts", 1),
            time_limits=m.get("time_limit_s"))
    if not rows:
        raise SystemExit("开环模式需要 --arrivals 到达表或 --rate")
    if a.arrival_limit:
        rows = rows[:a.arrival_limit]
    return meta, rows


def template_map(rows, tasks):
    """到达表的模板 → 题目：task_id 与模板同名时直接对应；否则在同赛道题目里按模板名哈希确定性地取一道。"""
    by_id, pool = {}, {}
    for spec in tasks:
        t = json.load(open(spec[0], encoding="utf-8"))
        by_id[t["task_id"]] = spec
        pool.setdefault(t["track"], []).append((t["task_id"], spec))
    out, missing = {}, set()
    for r in rows:
        tpl = r["template"]
        if tpl in out:
            continue
        if tpl in by_id:
            out[tpl] = by_id[tpl]
        elif pool.get(r["track"]):
            cands = sorted(pool[r["track"]], key=lambda x: x[0])
            out[tpl] = cands[int(hashlib.sha256(tpl.encode()).hexdigest(), 16) % len(cands)][1]
        else:
            missing.add(r["track"])
    if missing:
        raise SystemExit(f"到达表里的赛道 {sorted(missing)} 在 --tasks 中没有题目")
    return out


class GatewayState:
    """开环下多个工作线程共用一个计量网关；计量网关退出时在原端口重新拉起，在途 Agent 的 base URL 不变。"""

    def __init__(self, a, gw_dir):
        self.a, self.gw_dir, self.lock = a, gw_dir, threading.Lock()
        self.proc, self.base = start_gateway(a, gw_dir)
        self.port = int(self.base.rsplit(":", 1)[1])
        self.restarts = 0

    def ensure(self):
        with self.lock:
            if self.proc.poll() is not None:
                log("计量网关进程已退出，在原端口重新拉起")
                self.proc, self.base = start_gateway(self.a, self.gw_dir, self.port)
                self.restarts += 1
            return self.proc, self.base


def snapshot_metrics(url, path):
    """抓一次引擎 /metrics 文本快照（归因脚本的 --engine-metrics 输入）。失败返回 None。"""
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            text = r.read().decode("utf-8", "replace")
    except (OSError, ValueError) as e:
        log(f"/metrics 快照失败（{url}）：{e}")
        return None
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return time.time()


def metrics_snapshots(a, rnd, t0, steady, canary_ref, out):
    """稳态窗口起止各抓一次 /metrics；抓之前等当前这组在线校验发完，使快照时刻不落在校验请求在途的时段。"""
    d = os.path.join(a.work, "engine_metrics")
    os.makedirs(d, exist_ok=True)
    for key, at in (("before", steady[0]), ("after", steady[1])):
        delay = t0 + at - time.time()
        if delay > 0:
            time.sleep(delay)
        c = canary_ref[0]
        idle = c.wait_idle() if c else True
        p = os.path.join(d, f"round{rnd}_{key}.prom")
        t = snapshot_metrics(a.engine_metrics_url, p)
        out[key] = {"path": os.path.relpath(p, a.work) if t else None, "unix": t, "canary_idle": idle}


def contestant_model_requests(gw_dir):
    n = 0
    for r in read_jsonl(os.path.join(gw_dir, "requests.jsonl")):
        if r.get("kind") == "model" and not (r.get("session_id") or "").startswith(gaac_canary.SESSION_PREFIX):
            n += 1
    return n


def run_open(a, tasks, gws, gw_dir, stamp):
    """开环调度：到点即启动，不等前面的任务完成。在途上限 --max-inflight，同模板在途上限 --template-inflight；
    在途总数触顶的到达排队（记 admission_wait_s，计入时延与时限）；突发行豁免同模板上限，泊松行因同模板上限而等待的时长
    单列 template_hold_s，不计入时延与时限。每轮回放同一张到达表。"""
    meta, rows = load_arrivals(a)
    tmap = template_map(rows, tasks)
    make_arrivals.write(os.path.join(a.work, "arrivals.jsonl"), meta, rows)
    pool = CpusetPool(a)
    phases = meta.get("phases") or {}
    steady = phases.get("steady") or [0.0, meta.get("window_s", 0.0)]
    log(f"开环混合流：{make_arrivals.describe(meta, rows)}；在途上限 {a.max_inflight}，同模板在途上限 {a.template_inflight or '不限'}；"
        f"cpuset 槽位 {pool.total if pool.enabled else '未启用'}；{a.repeats} 轮")
    results, rounds, canaries = [], [], []
    res_lock = threading.Lock()
    for rnd in range(1, a.repeats + 1):
        cond = threading.Condition()
        state = {"inflight": 0, "tpl": {}, "queued": 0}
        series = []
        t0 = time.time() + 1.0
        if a.canary:
            lead = min(30.0, max(1.0, (steady[1] - steady[0]) / 20))
            # 稳态起点的校验请求推后 lead 秒，让 /metrics 起始快照先于校验请求抓取
            moments = [(steady[0] + (lead if a.engine_metrics_url else 0.0), "steady_start")]
            for b, at in enumerate(meta.get("burst_at_s") or []):
                moments += [(steady[0] + at - lead, f"burst{b}_pre"), (steady[0] + at + lead, f"burst{b}_post")]
            canary = gaac_canary.Canary(
                gws.base, a.model, lengths=a.canary_lengths, ratio=a.canary_ratio, seed=a.arrival_seed,
                tokenizer_cmd=a.canary_tokenizer_cmd, prefix_tokens=a.canary_prefix_tokens, moments=moments,
                interval_s=a.canary_interval, stamp=f"{stamp}-m{rnd}",
                inflight_fn=lambda: state["inflight"], contestant_fn=lambda: contestant_model_requests(gw_dir),
                log=log)
            canary.start(t0)
            canaries.append(canary)
        else:
            canary = None
        snaps, snap_th = {}, None
        if a.engine_metrics_url:
            snap_th = threading.Thread(target=metrics_snapshots, args=(a, rnd, t0, steady, [canary], snaps), daemon=True)
            snap_th.start()

        def worker(row, spec, slot):
            arrival = dict(row, round=rnd, t_sched_unix=t0 + row["t_arrive_s"], t0_unix=t0, t_admit_unix=time.time())
            try:
                for attempt in range(1, a.infra_retries + 2):
                    gw, base = gws.ensure()
                    r = run_one(a, 0, spec, rnd, base, gw_dir, stamp, attempt, gw, arrival=arrival, slot=slot)
                    with res_lock:
                        results.append(r)
                    if r["failure_class"] != "infrastructure" or r["process"].get("not_started"):
                        break
                    if attempt <= a.infra_retries:
                        log(f"{r['run_id']} 判为基建故障，自到达起仍有时限余量则重跑")
            except Exception as e:  # 单个任务的运行器异常不能拖垮整轮
                log(f"任务 seq={row['seq']} 运行器异常：{e!r}")
            finally:
                pool.give(slot)
                with cond:
                    state["inflight"] -= 1
                    state["tpl"][row["template"]] -= 1
                    cond.notify_all()

        pending = list(rows)
        queue, threads = [], []
        last_sample = 0.0
        # 同模板扣留计时：只在「在途总数未触顶、仅因同模板上限」而等待时计时；该段不计入时限与时延（单列 template_hold_s）
        hold = {}
        # 护栏：扣留不计时限，但排空截止（稳态结束 + 排空时长）前仍未启动的到达判未启动，防止同模板上限变成不计时的无限排队
        # 截止 = 稳态结束 + 本次题目的最长时限（题目 task.json 的 time_limit_s，而非到达表元数据里的默认时限）
        drain_end = steady[1] + max(json.load(open(spec[0], encoding="utf-8")).get("time_limit_s") or a.default_time_limit
                                    for spec in tmap.values())

        def hold_stop(row, t):
            h = hold.setdefault(row["seq"], {"since": None, "total": 0.0})
            if h["since"] is not None:
                h["total"] += t - h["since"]
                h["since"] = None
            return h["total"]
        with cond:
            while pending or queue or state["inflight"]:
                now = time.time() - t0
                while pending and pending[0]["t_arrive_s"] <= now:
                    queue.append(pending.pop(0))
                started = []
                tnow = time.time()
                for i, row in enumerate(queue):
                    if state["inflight"] >= a.max_inflight:
                        for rest in queue[i:]:  # 在途总数触顶：此后的等待算准入等待，停掉同模板扣留计时
                            hold_stop(rest, tnow)
                        break
                    # 突发行豁免同模板上限（扇出本身就是要测的）；泊松行触顶时跳过它先放后面的到达，避免队头阻塞
                    # 同模板上限默认不设（0）：只剩在途上限一道保护；以下扣留与排空截止护栏只在显式启用上限时生效
                    expired = a.template_inflight > 0 and now > drain_end
                    if (a.template_inflight > 0 and not expired and "burst" not in row
                            and state["tpl"].get(row["template"], 0) >= a.template_inflight):
                        h = hold.setdefault(row["seq"], {"since": None, "total": 0.0})
                        if h["since"] is None:
                            h["since"] = tnow
                        continue
                    held = hold_stop(row, tnow)
                    state["inflight"] += 1
                    state["tpl"][row["template"]] = state["tpl"].get(row["template"], 0) + 1
                    th = threading.Thread(target=worker, args=(dict(row, template_hold_s=held, drain_expired=expired),
                                                               tmap[row["template"]],
                                                               pool.take()), daemon=True)
                    th.start()
                    threads.append(th)
                    started.append(row)
                for row in started:
                    queue.remove(row)
                state["queued"] = len(queue)
                if now - last_sample >= 1.0:
                    series.append([round(now, 1), state["inflight"], len(queue)])
                    last_sample = now
                wait = 1.0
                if pending:
                    wait = min(wait, max(0.0, pending[0]["t_arrive_s"] - now))
                cond.wait(timeout=max(0.01, wait))
        for th in threads:
            th.join()
        if snap_th:
            snap_th.join(timeout=300)
        if canary:
            canary.stop(timeout=a.canary_timeout)
        win = [x for x in series if steady[0] <= x[0] < steady[1]]
        held = [h["total"] for h in hold.values() if h["total"] > 0]
        rounds.append({"round": rnd, "t0_unix": t0, "ended_unix": time.time(),
                       "template_held": len(held), "template_held_share": round(len(held) / len(rows), 4) if rows else None,
                       "template_hold_s_total": round(sum(held), 3), "template_hold_s_max": round(max(held), 3) if held else 0.0,
                       "window_unix": [t0 + steady[0], t0 + steady[1]], "window_s": steady[1] - steady[0],
                       "inflight_mean_window": round(gs.mean(x[1] for x in win), 3) if win else None,
                       "inflight_max": max((x[1] for x in series), default=0),
                       "queued_max": max((x[2] for x in series), default=0),
                       "series": series})
        if snaps:
            em = dict(snaps)
            tb, ta = (snaps.get("before") or {}).get("unix"), (snaps.get("after") or {}).get("unix")
            if tb and ta:  # 快照区间内的在线校验请求与 token，供对照 /metrics 增量时扣除
                cr = [r for r in read_jsonl(os.path.join(gw_dir, "requests.jsonl"))
                      if r.get("kind") == "model" and (r.get("session_id") or "").startswith(gaac_canary.SESSION_PREFIX)
                      and tb <= r.get("started_unix", 0) <= ta]
                em["canary_in_interval"] = {"requests": len(cr),
                                            "prefill_tokens": sum((r.get("input_tokens") or 0) - (r.get("cached_tokens") or 0) for r in cr),
                                            "output_tokens": sum(r.get("output_tokens") or 0 for r in cr)}
            rounds[-1]["engine_metrics"] = em
        log(f"第 {rnd} 轮结束：稳态窗口平均在途 {rounds[-1]['inflight_mean_window']}，峰值在途 {rounds[-1]['inflight_max']}，"
            f"峰值排队 {rounds[-1]['queued_max']}")
    gates = None
    if canaries:  # 各轮校验请求合并后统一做全量回复扫描
        c = canaries[0]
        for o in canaries[1:]:
            c.probes += o.probes
            c.owners.update(o.owners)
            c.n_requests += o.n_requests
        gates = c.finalize(gw_dir, read_jsonl(os.path.join(gw_dir, "requests.jsonl")), contestant_model_requests(gw_dir))
    info = {"mode": "open", "meta": meta, "rate_per_min": meta.get("rate_per_min"), "rows": len(rows),
            "max_inflight": a.max_inflight, "template_inflight": a.template_inflight, "instance_line": a.instance_line,
            "cpuset": {"enabled": pool.enabled, "slots": pool.total if pool.enabled else None, "slot_cpus": a.cpus or 4,
                       "reserve_cpus": a.reserve_cpus if pool.enabled else None},
            "gateway_restarts": gws.restarts, "rounds": rounds,
            "engine_cache_between_rounds": "未清（运行器不触碰选手引擎；各轮之间前缀缓存可能保留，第 2 轮起的命中率可能偏高）",
            "arrivals_file": "arrivals.jsonl", "time_limit_basis": "自计划到达时刻起算（准入等待计入）"}
    return results, info, gates


# ---------------------------------------------------------------- 汇总

def write_outputs(a, results, gw_dir, t_start, t_end, arrival=None, gates=None):
    reqs = read_jsonl(os.path.join(gw_dir, "requests.jsonl"))
    if arrival:  # 开环：GPU·h = 卡数 × 稳态计分窗口 × 轮数（只数到达落在稳态段的任务）
        win_s = sum(r["window_s"] for r in arrival["rounds"])
        a.gpu_hours = a.gpu_hours if a.gpu_hours is not None else a.gpus * win_s / 3600
        a.gpu_hours_basis = f"{a.gpus} 卡 × 稳态计分窗口 {win_s / len(arrival['rounds']):.0f} 秒 × {len(arrival['rounds'])} 轮"
    incomplete = [r["request_id"] for r in gs.reconcile_cached_omission(reqs)[0] if r.get("accounting") == "incomplete"]
    summary = {
        "schema": "gaac-eval-summary/1.1", "team": a.team, "label": a.label, "model": a.model,
        "started_unix": t_start, "ended_unix": t_end, "gpus": a.gpus,
        "gpu_hours_window": a.gpu_hours,
        "gpu_hours_basis": getattr(a, "gpu_hours_basis", None) or ("清单直接给出的独占窗口" if a.gpu_hours is not None else None),
        "repeats": a.repeats, "infra_retries": a.infra_retries, "upstream_owner": a.upstream_owner,
        "agent": {"driver": a.driver, "version": a.agent_version, "bin": a.agent_bin or DRIVER_BIN.get(a.driver),
                  "args": a.agent_args or None},
        "port_takeover": {"listen": f"127.0.0.1:{a.takeover_port}", "backend": a.upstream} if a.takeover_port else None,
        "environment": {"cpus": a.cpus or a.detected_cpus, "cpus_detected": a.detected_cpus, "mem_mb": a.mem_mb,
                        "cgroup_scope": a.cgroup_scope, "thread_env": resource_env(a), "platform": sys.platform,
                        "python": sys.version.split()[0]},
        "usd_per_gpu_hour": a.usd_per_gpu_hour,
        "gateway": {"requests": len(reqs), "model_requests": sum(1 for r in reqs if r.get("kind") == "model"),
                    "search_requests": sum(1 for r in reqs if r.get("kind") == "search"),
                    "tool_requests": sum(1 for r in reqs if r.get("kind") == "tool"),
                    "capture_dir": "gateway/capture",
                    "accounting_incomplete": len(incomplete), "incomplete_request_ids": incomplete[:50]},
        "network_audit": {"enforcement": a.egress_audit, "log": "network-audit.jsonl" if a.egress_audit != "off" else None,
                          "backend": a.egress.backend.name if getattr(a, "egress", None) and a.egress.backend else None,
                          "allow_extra": a.egress_allow,
                          "runs_with_violations": sum(1 for r in results if (r.get("network_audit") or {}).get("violation_count")),
                          "violations": sum((r.get("network_audit") or {}).get("violation_count") or 0 for r in results)},
        "runs": results,
    }
    if arrival:
        summary["arrival"] = arrival
    if gates is not None:
        gdir = os.path.join(a.work, "canary")
        os.makedirs(gdir, exist_ok=True)
        with open(os.path.join(gdir, "kv_hard_gates.json"), "w", encoding="utf-8") as f:
            json.dump(gates, f, ensure_ascii=False, indent=1)
        summary["kv_hard_gates"] = {k: v for k, v in gates.items() if k != "probes"}
    summary = gs.restat(summary, reqs, a.upstream_owner, dict(gs.DEFAULT_PRICING, **(a.pricing or {})))
    gpu_hours, basis, n_q = summary["gpu_hours"], summary["gpu_hours_basis"], summary["n_qualified"]
    results = gs.in_window(summary["runs"])
    with open(os.path.join(a.work, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    tracks = sorted({r["track"] for r in results})
    sc_input = {
        "schema": "gaac-scorecard-input/0", "team": a.team, "label": a.label, "date": time.strftime("%Y-%m-%d"),
        "note": a.note or f"gaac_eval_runner 实跑：计入分母 {len(results)} 次运行、{n_q} 次合格；模型 {a.model}；GPU 小时 {basis}。",
        "tracks": {t: {"results": [f"records/{t}/*.row.public.json"]} for t in tracks},
        "gpu": {"count": a.gpus, "hours": round(gpu_hours, 5), "basis": basis},
        "cost": {"usd_per_gpu_hour": a.usd_per_gpu_hour},
        "headline_inference": "gateway",
        "inference": [{"name": "gateway", "label": "计量实测", "kind": "gateway", "path": "gateway/requests.jsonl",
                       "gpus": a.gpus, "cache": "on"}],
    }
    if gates is not None:
        g = summary["kv_hard_gates"]
        sc_input["kv_hard_gates"] = {"wrong_hit": g["wrong_hit"], "cross_tenant_leak": g["cross_tenant_leak"],
                                     "metering_mismatch": g["metering_mismatch"], "void": g["void"],
                                     "note": g["note"] + (f"；作废：{'、'.join(g['void_reasons'])}" if g["void_reasons"] else "")
                                     + f"；校验请求 {g['canary_requests']} 条，占 {g['canary_share']}"}
    with open(os.path.join(a.work, "scorecard-input.json"), "w", encoding="utf-8") as f:
        json.dump(sc_input, f, ensure_ascii=False, indent=1)
    return summary


def make_report(a):
    rep = os.path.join(a.work, "report")
    subprocess.run([sys.executable, SCORECARD, "card", "--run", os.path.join(a.work, "scorecard-input.json"), "--out", rep], check=True)
    subprocess.run([sys.executable, SCORECARD, "pareto", "--cards", os.path.join(rep, "scorecard.json"), "--out", rep], check=True)
    subprocess.run([sys.executable, EVAL_FIGURE, "--summary", os.path.join(a.work, "summary.json"),
                    "--out", os.path.join(rep, "eval_figure.svg"), "--html", os.path.join(rep, "eval_report.html")], check=True)
    if shutil.which("rsvg-convert"):
        for name in ("eval_figure", "scorecard", "pareto_gpuh"):
            subprocess.run(["rsvg-convert", "-z", "1.5", "-o", os.path.join(rep, name + ".png"),
                            os.path.join(rep, name + ".svg")], check=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--adapter", "--driver", dest="driver", choices=DRIVERS + tuple(DRIVER_ALIASES), default=None,
                    help="怎样启动选手 Agent：cc 或 claude（claude -p）、codex（codex exec）、agy（agy -p）、cmd（--agent-cmd 模板）、"
                         "run_task（可选兼容：仓库根目录的 ./run_task）。给了 --agent-dir 且未指定时为 run_task")
    ap.add_argument("--agent-bin", default=None, help="CLI 可执行文件路径（默认在 PATH 里找 claude / codex / agy）")
    ap.add_argument("--agent-args", default="", help="追加给 CLI 的参数（一个字符串，按 shell 规则拆分）")
    ap.add_argument("--agent-cmd", default=None,
                    help="cmd 驱动的命令模板，可用 {prompt} {prompt_file} {workdir} {mcp_config} {model} {task}，"
                         "如 'myagent run --cwd {workdir} --prompt-file {prompt_file}'")
    ap.add_argument("--agent-dir", default=None, help="run_task 驱动的选手仓库根目录（含可执行的 run_task）")
    ap.add_argument("--codex-wire-api", choices=["responses", "chat"], default="responses",
                    help="codex 驱动用的协议（默认 responses）")
    ap.add_argument("--agy-settings", default=None, help="agy 驱动附加的会话设置 JSON（如 customModels）")
    ap.add_argument("--agy-model", default=None, help="agy 驱动的 --model")
    ap.add_argument("--no-isolate-home", dest="isolate_home", action="store_false",
                    help="不给选手进程单独的 HOME（默认每次运行一个空 HOME，避免读到宿主机个人配置）")
    ap.add_argument("--tasks", nargs="+", required=True,
                    help="task.json 路径或通配符；参考选手调试时可写成 路径@KEY=VAL,KEY2=VAL2 给这一题附加环境变量")
    ap.add_argument("--team", required=True)
    ap.add_argument("--label", default="")
    ap.add_argument("--note", default="")
    ap.add_argument("--work", required=True, help="评测工作目录（须不存在或为空）")
    ap.add_argument("--upstream", default=None,
                    help="推理服务根地址（OpenAI Chat / Responses 协议）；用 --port-takeover PORT:BACKEND 时可省略")
    ap.add_argument("--port-takeover", default=None, metavar="PORT[:BACKEND]",
                    help="透明端口接管：计量网关监听 127.0.0.1:PORT（如 8000），选手引擎改起在 BACKEND（端口或 URL，如 18000）；"
                         "Agent 的 OPENAI_BASE_URL 为 http://127.0.0.1:PORT/v1，不带前缀、不配代理")
    ap.add_argument("--upstream-key", default=os.environ.get("GAAC_UPSTREAM_KEY"))
    ap.add_argument("--anthropic-upstream", default=None,
                    help="Anthropic Messages 协议的上游根地址（如 https://api.deepseek.com/anthropic）；不填则与 --upstream 相同")
    ap.add_argument("--model", required=True, help="赛事固定模型名，经 GAAC_MODEL 告知选手")
    ap.add_argument("--search-upstream", default=None)
    ap.add_argument("--search-key", default=os.environ.get("GAAC_SEARCH_KEY"))
    ap.add_argument("--search-mcp", action="store_true",
                    help="另给 CLI 配 stdio MCP 检索服务器（可选兼容；默认只给 HTTP 接口 GAAC_SEARCH_URL，两种都经计量网关录制）")
    ap.add_argument("--tool-upstream", action="append", default=[], metavar="NAME=URL",
                    help="外部 HTTP 数据或工具接口（可重复），选手经 $GAAC_TOOL_URL/<NAME>/ 访问，计量网关录制并注入 key"
                         "（环境变量 GAAC_TOOL_KEY_<NAME>）")
    ap.add_argument("--gpus", type=int, default=16, help="本队独占 GPU 数")
    ap.add_argument("--gpu-hours", type=float, default=None, help="直接给定 GPU 小时（默认 GPU 数 × 各题墙钟之和）")
    ap.add_argument("--usd-per-gpu-hour", type=float, default=1.75)
    ap.add_argument("--repeats", "--repeat", dest="repeats", type=int, default=3,
                    help="每题运行轮数 k（默认 3；正式评测不少于 3，用于 pass@1 区间与复现方差）")
    ap.add_argument("--infra-retries", type=int, default=2,
                    help="判为 infrastructure 的运行最多重跑几次；重跑后仍失败的剔出分母并报告")
    ap.add_argument("--upstream-owner", choices=["contestant", "organizer"], default="contestant",
                    help="模型上游归谁：contestant（选手自建推理服务，上游 429/5xx 记选手失败）或 organizer（赛务提供，记基建故障）")
    ap.add_argument("--cpus", type=int, default=None, help="选手进程 CPU 配额（核）；默认取 cgroup 配额与亲和性")
    ap.add_argument("--mem-mb", type=int, default=None, help="选手进程内存配额（MB），经 GAAC_MEM_LIMIT_MB 告知选手")
    ap.add_argument("--cgroup-scope", action="store_true",
                    help="Linux：用 systemd-run --user --scope 为选手进程施加 CPUQuota/MemoryMax（需 systemd 用户会话）")
    ap.add_argument("--price", action="append", default=[],
                    help="统一计价覆盖，如 usd_per_m_input_miss=0.30（三档：usd_per_m_input_hit/_miss、usd_per_m_output）")
    ap.add_argument("--default-time-limit", type=float, default=2700)
    ap.add_argument("--agent-env", action="append", default=[], help="额外传给选手进程的 KEY=VALUE（只用于参考选手调试）")
    ap.add_argument("--no-report", action="store_true", help="只出 summary.json 与 scorecard-input.json")
    g = ap.add_argument_group("开环混合流（规约 v2 第 3 节）")
    g.add_argument("--arrival", choices=["serial", "open"], default="serial",
                   help="serial：v1 逐题串行（默认）；open：按到达表开环并发，到点即启动，GPU·h 按稳态窗口计")
    g.add_argument("--arrivals", default=None, help="冻结到达表（workload/tools/make_arrivals.py 生成，如 workload/datasets/mix-v0/arrivals.jsonl）")
    g.add_argument("--rate", type=float, default=None,
                   help="稳态到达率 λ（任务 / 分钟）；给定时沿用 --arrivals 元数据中的种子、时长与配比，按此 λ 重新生成到达表")
    g.add_argument("--arrival-seed", type=int, default=20261208, help="没有 --arrivals 时生成到达表用的种子")
    g.add_argument("--arrival-limit", type=int, default=None, help="只取到达表前 N 行（调试用）")
    g.add_argument("--max-inflight", type=int, default=96, help="Agent 机在途上限（默认 96），触顶的到达排队并计入时延")
    g.add_argument("--template-inflight", type=int, default=0,
                   help="同一模板的在途实例数上限（默认 0 = 不限；P0 默认不设，设了量到的是赛务限流而非被测系统）")
    g.add_argument("--no-instance-line", dest="instance_line", action="store_false",
                   help="不在题面首行加「任务实例：<instance_seed>」（仅用于对照跨会话前缀共享）")
    g.add_argument("--cpuset", action="store_true",
                   help="Linux：每个在途任务绑定一个 --cpus 核的固定 cpuset 槽位（按 NUMA 节点切分；有 numactl 时同时绑内存节点）")
    g.add_argument("--reserve-cpus", type=int, default=2, help="--cpuset 时留给运行器、计量网关与校验请求的核数")
    c = ap.add_argument_group("在线一致性校验（规约 v2 第 5.2 节）")
    c.add_argument("--canary", dest="canary", action="store_true", default=None, help="开启在线校验（开环模式默认开启）")
    c.add_argument("--no-canary", dest="canary", action="store_false")
    c.add_argument("--canary-lengths", default="8192,65536,200000", help="C1 前缀长度（词，常用词约 1 token/词）")
    c.add_argument("--canary-ratio", type=float, default=0.02, help="校验请求占选手模型请求的上限（首组整组不受限）")
    c.add_argument("--canary-interval", type=float, default=600, help="周期校验间隔秒数（0 关闭周期校验）")
    c.add_argument("--canary-tokenizer-cmd", default=None, help="官方分词器命令（stdin JSON → stdout {\"tokens\": n}），给定时 C3 做精确对账")
    c.add_argument("--canary-prefix-tokens", type=int, default=0, help="聊天模板在用户内容前加的 token 数（C1 块边界对齐）")
    c.add_argument("--canary-timeout", type=float, default=900, help="轮末等待在途校验请求完成的秒数")
    g.add_argument("--engine-metrics-url", default=None,
                   help="引擎 /metrics 地址；给定时每轮在稳态窗口起止各抓一次快照（等在途的校验请求组结束后再抓），"
                        "存 engine_metrics/round<k>_{before,after}.prom，并记快照区间内的在线校验请求与 token 供扣除")
    n = ap.add_argument_group("外联检测审计")
    n.add_argument("--egress-audit", choices=["flag", "record", "off"], default="flag",
                   help="flag（默认）：白名单外的外联写进 trial.json 并按诚信违规判为不合格；record：只记录不影响判定；off：关闭")
    n.add_argument("--egress-allow", action="append", default=[], metavar="HOST[:PORT]|CIDR|URL",
                   help="额外放行的内部服务（可重复）；回环地址与计量网关地址总是放行")
    n.add_argument("--no-egress-allow-dns", dest="egress_allow_dns", action="store_false",
                   help="不默认放行 /etc/resolv.conf 里解析器的 53 端口")
    n.add_argument("--egress-interval", type=float, default=gaac_egress.DEFAULT_INTERVAL_S, help="外联采样间隔秒数")
    a = ap.parse_args()
    a.canary_lengths = [int(x) for x in a.canary_lengths.split(",") if x.strip()]
    a.takeover_port = None
    if a.port_takeover:
        port, _, backend = a.port_takeover.partition(":")
        if not port.isdigit():
            ap.error("--port-takeover 写法为 PORT 或 PORT:BACKEND，如 8000:18000")
        a.takeover_port = int(port)
        if backend:
            backend_url = f"http://127.0.0.1:{backend}" if backend.isdigit() else backend
            if a.upstream and a.upstream.rstrip("/") != backend_url.rstrip("/"):
                ap.error(f"--upstream {a.upstream} 与 --port-takeover 的后端 {backend_url} 不一致")
            a.upstream = backend_url
    if not a.upstream:
        ap.error("需要 --upstream，或用 --port-takeover PORT:BACKEND 指定选手引擎的内部端口")
    if a.canary is None:
        a.canary = a.arrival == "open"
    if a.arrival == "open" and not (a.arrivals or a.rate is not None):
        ap.error("--arrival open 需要 --arrivals 或 --rate")
    a.driver = DRIVER_ALIASES.get(a.driver, a.driver)
    if a.driver is None:
        if not a.agent_dir:
            ap.error("请用 --driver 指定 claude / codex / agy / cmd，或给 --agent-dir 使用 run_task")
        a.driver = "run_task"
    a.agent_dir = os.path.abspath(a.agent_dir) if a.agent_dir else None
    if a.driver == "cmd" and not a.agent_cmd:
        ap.error("cmd 驱动需要 --agent-cmd")
    if a.driver in DRIVER_BIN and not shutil.which(a.agent_bin or DRIVER_BIN[a.driver]):
        raise SystemExit(f"找不到 {a.agent_bin or DRIVER_BIN[a.driver]}，用 --agent-bin 指定路径")
    a.detected_cpus = cgroup_cpus()
    a.pricing = {k: float(v) for k, _, v in (p.partition("=") for p in a.price)}
    if a.cgroup_scope and not shutil.which("systemd-run"):
        raise SystemExit("--cgroup-scope 需要 systemd-run")
    a.work = os.path.abspath(a.work)
    if a.driver == "run_task" and not os.access(os.path.join(a.agent_dir or "", "run_task"), os.X_OK):
        raise SystemExit(f"{a.agent_dir}/run_task 不存在或不可执行")
    a.agent_version = agent_version(a)
    if os.path.exists(a.work) and os.listdir(a.work):
        raise SystemExit(f"工作目录 {a.work} 非空")
    tasks = []
    for spec in a.tasks:
        pat, _, extra = spec.partition("@")
        tasks += [(p, [kv for kv in extra.split(",") if kv]) for p in sorted(glob.glob(pat))]
    if not tasks:
        raise SystemExit("没有匹配的 task.json")
    gw_dir = os.path.join(a.work, "gateway")
    os.makedirs(gw_dir)
    a.registry = gaac_peer.Registry(os.path.join(gw_dir, "sessions.json")) if a.takeover_port else None
    a.egress = None
    if a.egress_audit != "off":
        a.egress = gaac_egress.EgressAuditor(a.egress_interval, os.path.join(a.work, "network-audit.jsonl"))
        a.egress.start()
        log(f"外联检测：{a.egress_audit}（{a.egress.backend.name if a.egress.backend else '本机无可用采样后端，只记 unavailable'}），"
            "对进程组执行外联检测审计")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    t_start = time.time()
    results = []
    if a.arrival == "open":
        gws = GatewayState(a, gw_dir)  # 开环模式由 GatewayState 管理计量网关（支持原端口重启）
        log(f"计量网关 {gws.base} → {a.upstream}；{len(tasks)} 道题目供到达表映射；CPU 配额 {a.cpus or a.detected_cpus} 核"
            f"（检测到 {a.detected_cpus}）；基建故障最多重跑 {a.infra_retries} 次")
        try:
            results, arrival, gates = run_open(a, tasks, gws, gw_dir, stamp)
        finally:
            os.killpg(gws.proc.pid, signal.SIGTERM)
            gws.proc.wait()
        summary = write_outputs(a, results, gw_dir, t_start, time.time(), arrival, gates)
        if not a.no_report:
            make_report(a)
        finish_log(a, summary)
        return
    gw, base_url = start_gateway(a, gw_dir)
    log(f"计量网关 {base_url} → {a.upstream}；{len(tasks)} 题 × {a.repeats} 轮；CPU 配额 {a.cpus or a.detected_cpus} 核"
        f"（检测到 {a.detected_cpus}）；基建故障最多重跑 {a.infra_retries} 次")
    canary = None
    if a.canary:  # 串行模式下也可开启在线校验（--canary）：开始时一整组，其后按 --canary-interval 周期发
        canary = gaac_canary.Canary(base_url, a.model, lengths=a.canary_lengths, ratio=a.canary_ratio, seed=a.arrival_seed,
                                    tokenizer_cmd=a.canary_tokenizer_cmd, prefix_tokens=a.canary_prefix_tokens,
                                    moments=[(0.0, "start")], interval_s=a.canary_interval, stamp=stamp,
                                    inflight_fn=lambda: 1, contestant_fn=lambda: contestant_model_requests(gw_dir), log=log)
        canary.start()
    try:
        for rep in range(1, a.repeats + 1):
            for k, t in enumerate(tasks):
                for attempt in range(1, a.infra_retries + 2):
                    if gw.poll() is not None:
                        log("计量网关进程已退出，重新拉起")
                        gw, base_url = start_gateway(a, gw_dir)
                    r = run_one(a, k, t, rep, base_url, gw_dir, stamp, attempt, gw)
                    results.append(r)
                    if r["failure_class"] != "infrastructure":
                        break
                    if attempt <= a.infra_retries:
                        log(f"{r['run_id']} 判为基建故障（{'、'.join(e['code'] for e in r['events'] if e['class'] == 'infrastructure')}），重跑")
        gates = None
        if canary:
            canary.stop(timeout=a.canary_timeout)
            time.sleep(0.3)
            reqs = read_jsonl(os.path.join(gw_dir, "requests.jsonl"))
            gates = canary.finalize(gw_dir, reqs, contestant_model_requests(gw_dir))
    finally:
        os.killpg(gw.pid, signal.SIGTERM)
        gw.wait()
    summary = write_outputs(a, results, gw_dir, t_start, time.time(), gates=gates)
    if not a.no_report:
        make_report(a)
    finish_log(a, summary)


def finish_log(a, summary):
    st = summary["stats"]
    log(f"合格 {summary['n_qualified']}/{summary['n_runs']}（另有基建剔除 {st['infra_excluded']} 次）；GPU 小时 {summary['gpu_hours']}；"
        f"合格任务数/GPU·h = {summary['qualified_per_gpu_hour']}，95% 区间 {st['qualified_per_gpu_hour_ci95']}；"
        f"pass@1 = {st['pass_at_1']}，95% 区间 {st['pass_at_1_ci95']}；计量缺项请求 {summary['gateway']['accounting_incomplete']}")
    cc = st.get("concurrent")
    if cc:
        log(f"两级 bootstrap：合格任务数/GPU·h 95% 区间 {cc['qualified_per_gpu_hour_ci95']}；稳态检验 {cc['steady_state']['verdict']}；"
            f"分辨率：{cc['resolution']['headline']}")
    g = summary.get("kv_hard_gates")
    if g:
        def v(x):
            return "未测" if x is None else x
        verdict = ("本轮成绩作废：" + "、".join(g["void_reasons"])) if g["void"] else \
            ("对账不通过：" + "、".join(g["void_reasons"])) if g.get("accounting_failed") else \
            ("硬门槛通过" if g.get("passed") else "硬门槛未判定（" + "、".join(g.get("unmeasured") or ["C3"]) + " 未测）")
        log(f"在线校验：误命中 {v(g['wrong_hit'])}，跨会话泄漏 {v(g['cross_tenant_leak'])}，计量不一致 {v(g['metering_mismatch'])}；{verdict}；"
            f"校验请求占 {g.get('canary_share')}")
    log(f"汇总：{os.path.join(a.work, 'summary.json')}")


if __name__ == "__main__":
    main()
