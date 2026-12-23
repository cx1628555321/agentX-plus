# GAAC AgentX Plus

面向 GAAC 的自动化评测 Agent，串联作品质量检查、推理 Trace 回放、KV Cache 测试与故障恢复验证。

**v0.1 开发版** · Python 3.11–3.13 · AgentX 1.0.14 · macOS / Linux · L0 工程验证

[会话启动](#会话启动) · [订阅与 API 配置](docs/AGENT-RUNBOOK.md) · [被测 Agent](agents/bookbridge-agent/README.md) · [快速开始](#快速开始) · [交互式架构图](docs/architecture.html) · [部署指南 PDF](docs/architecture.pdf) · [示例报告](reports/GAAC-3090-20261218.html) · [测试清单](docs/TEST_MATRIX.md)

## 最近更新

**2026-12-18**

- 随仓提供默认被测 Agent [BookBridge 0.2.1](agents/bookbridge-agent/README.md)。TaskForge、单题配置和实验室翻译场景共用仓内路径，无需再克隆独立仓。首次使用需[安装被测端依赖](#安装-bookbridge)。本次仅核对源码与文档，仓内副本尚未运行评测。
- 新增 [TaskForge 登录与出题流程图](#登录方式与出题流程)，标明订阅登录、客户端 API、独立 CLI 和模型 API 直连各自的配置位置与启动命令。
- 新增[本地目录入口](__main__.py)，当前会话可以接收出题任务、保存答卷、继续校验并生成评审页。出题与复核也可显式选择[模型 API](taskforge/api.py)。订阅权益、客户端认证、真实模型与费用均未验证。
- [此前接入](docs/INTEGRATION.md)包含出题包、材料检索、分库、质量测试和独立复核。三种 CLI 仅有替身进程测试记录。
- [TaskForge 题库生成 Agent](agentm/README.md)新增便携模式、多轮报告与计量异常检查。3090 复测中，[新通知题](reports/BookBridge-handoff-20261218.html)通过，[五题修订版](reports/BookBridge-v2-20261218.html)交付 5 份，按修订规则合格 1 份。[首测记录](reports/BookBridge-5-20261218.html)保留。
- 完成 [RTX 3090 第二轮练习验证](docs/LAB-3090-20261218.md)，15 项指标中有 **13 项实测值**。新增可在电脑和手机离线查看的 [HTML 报告](reports/GAAC-3090-20261218.html)。
- 新增[五张架构与运行图](docs/figures/)、[目标依赖查询](docs/architecture.html#goals)和 [BookBridge 单题配置工具](tools/bookbridge/quickstart.py)。[上一版完整环境 63 项回归通过](docs/verification/full-integration.log)。

**2026-12-17**

- 接入 gaac-data 的网关与判定模块。AgentX 可回放本轮作答或统一参考样本，[离线演示](docs/VERIFICATION.md)获得 **15 项模拟值**。

## 目录

[项目介绍](#项目介绍) · [快速开始](#快速开始) · [系统架构](#系统架构) · [接入被测程序](#接入被测程序) · [测试目标与指标](#测试目标与指标) · [报告与证据](#报告与证据) · [运行管理](#运行管理) · [开发与验证](#开发与验证) · [数据与许可](#数据与许可)

## 项目介绍

GAAC AgentX Plus 帮助评测工程师回答三个问题。

- **作品能否验收？** 运行被测 Agent，检查 PPT、财报或研究报告的实际交付文件，核对评分、计量与调用轨迹。
- **推理服务在相同请求下表现如何？** 录制作答过程中发出的模型请求，按会话或原始时序回放，测量成功率、延迟和达标吞吐。
- **压力和故障会损失多少工作？** 对照缓存开关、后台竞争和过载前后的表现，检查中断后是否保留进度或发生重复写入。

例如，选 `quality` 可以检查一份作品是否合格，选 `timed-freeze-1` 会让 Agent 作答后再回放模型请求。测试 Agent 每完成一个动作就更新已测项和缺口，再选择下一项。最终报告保留样本、运行条件和缺失原因，供工程师复算、评审人员抽查。

仓内提供一条翻译练习流程。[TaskForge](agentm/README.md) 出题并保存参考译文和评分表，[测试 Agent](axplus/agent.py) 向 [BookBridge](agents/bookbridge-agent/README.md) 发放公开题面，记录模型请求并独立判分。使用现成的[五题练习库](bank/bookbridge-v1/index.json)可以跳过 AI 出题。

## 快速开始

### 会话启动

想让当前的 Codex、Claude Code 或 Antigravity 帮你出题，可以把下面这段话发给它。先让客户端获得项目目录的读写权限和本机终端权限，替换为实际路径。只支持文本聊天的网页无法凭本地路径访问电脑。

> 请读取 /path/to/agentX-plus/README.md 的“会话启动”。用当前会话运行该目录的 start，按返回的 request 原创 5 道 BookBridge 翻译练习题，写入 responses.json 并继续 finish。返回题库和含答案 HTML 的绝对路径。不要另启 AI、调用外部 API 或运行被测 Agent。

当前会话按客户端已有的订阅或 API 设置工作。项目无需额外密钥，也不读取登录令牌。客户端自身的用量与计费取决于实际账户。仅发送目录名不会触发自动执行。

使用 macOS / Linux 和 Python 3.11–3.13。在仓库根目录设置 ROOT 后，可从其他工作目录调用。省略子命令默认启动五题会话。

```sh
ROOT="$(pwd -P)"  # 在本仓库根目录执行
python3 -B "$ROOT" start --count 5
```

1. 当前 AI 根据返回的 `request` 文件编写题面、参考译文、总结和评分表，写入 `responses` 指定的文件。仅执行 `start` 会停在等待答卷阶段。
2. 让同一会话执行返回的 `finish_command`。中断后用 `python3 -B "$ROOT" status "会话目录的绝对路径"` 获取下一步。成功时 `state` 为 `finished`，返回 `bank` 和 `report`。
3. 需要测试时，另行指定真实被测 Agent、服务和模型。把上一步的 `bank` 传给 `config` 或 `test`。评审页含答案，仅留给评审方。

### 登录方式与出题流程

从左侧选择一条路径。**订阅登录和客户端已配 API 都使用当前会话**。只有选择独立 CLI 或直连模型服务时，才由 TaskForge 另行发起调用。

[![TaskForge 登录与出题流程。订阅和客户端 API 共用 start 与 finish，独立 CLI 用 build --author，直连 API 用 build --api。通过校验后入库，测试单独启动。](agentm/figures/04-auth-flow.svg)](agentm/figures/04-auth-flow.svg)

图中命令省略了 `python3 -B "$ROOT"` 前缀和部分参数。`GAAC_AUTHOR_*_KEY` 代表出题与复核服务各自的密钥变量，测试阶段的 `GAAC_UPSTREAM_KEY` 单独配置。新增入口和真实账户均未验证。

[放大流程图](agentm/figures/04-auth-flow.svg) · [按服务查密钥与完整命令](docs/AGENT-RUNBOOK.md) · [题库架构与运行时序](agentm/README.md#架构设计)

### 下载后直接运行

在项目根目录执行。仅需 macOS 或 Linux 和 Python 3.11–3.13，无需 GPU、模型密钥或安装依赖。使用新输出目录。

```sh
python3 -B -m taskforge doctor
python3 -B -m taskforge demo --out .runs/first
```

打开 `.runs/first/report.html`。录制译文通过本机模拟服务返回，预期 5 份交付、7 次模型请求。此演示使用便携客户端，不运行 BookBridge。时延和用量只用于检查流程。实际测试见[接入被测程序](#接入被测程序)。

### 启用 AgentX 回放

在项目根目录执行以下命令。**离线演示无需 GPU、模型密钥或正式题库。** 已有可用的 `.venv` 时直接从第 2 步开始。

### 1. 安装环境

使用 macOS 或 Linux。下面以 Python 3.13 为例。核心控制器使用 Python 标准库，完整演示和 AgentX 回放需要安装[固定版本依赖](requirements-agentx.txt)。

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements-agentx.txt
```

### 2. 校验代码并预览计划

```sh
.venv/bin/python -B -m axplus verify
.venv/bin/python -B -m axplus plan --goals quality
```

`verify` 应显示 `16 files OK`，表示本地 gaac-data 模块与锁定摘要一致。`plan` 只检查计划和部分依赖，不访问模型。初始配置下，`answer` 的 `missing` 会列出 `agent` 和 `tasks`。下一步的演示会自行提供这两项。

### 3. 生成第一份报告

```sh
HF_HUB_OFFLINE=1 .venv/bin/python -B tools/offline_demo.py
```

脚本首行打印本次输出目录。成功时退出码为 0，末行显示 `有值指标 15 缺口 {}`。打开该目录下的 **`run/report.html`** 即可查看结果。

演示会在本机启动临时服务和子进程，调用真实 AgentX 命令行。题目、模型响应、评审和资源凭证均为模拟数据，耗时仅用于检查流程。若只想看报告样式，可直接打开[桌面预览](reports/previews/preview-1440.png)或[手机预览](reports/previews/preview-390.png)。

## 系统架构

[![GAAC AgentX Plus 架构图。目标和配置进入 Harness，控制器调度作答、回放与专项实验，汇总证据后生成报告。](docs/figures/01-architecture.svg)](docs/architecture.html)

[出题登录与启动流程](#登录方式与出题流程) · [程序流程图](docs/figures/02-control.svg) · [运行时序图](docs/figures/03-runtime.svg) · [Trace 数据流图](docs/figures/04-trace.svg) · [部署拓扑图](docs/figures/05-deployment.svg)

| 角色 | 职责 | 实现 |
| --- | --- | --- |
| 题库生成 Agent | 按目标出题，校验参考作品与评分表，按种子抽取练习题 | [TaskForge](agentm/README.md) · [生成器](taskforge/agent.py) · [五题验证](docs/BOOKBRIDGE-BANK.md) |
| 测试 Agent | 根据依赖、已测指标和缺口选择一个就绪工具，记录状态并决定下一步 | [agent.py](axplus/agent.py) |
| 被测 Agent | 默认由仓内 BookBridge 在独立进程中完成翻译并提交 Markdown 译稿 | [被测端说明](agents/bookbridge-agent/README.md) · [run_task](agents/bookbridge-agent/run_task) |
| 计量网关 | 用同一试次 ID 关联题目、请求、作品和耗时 | [trial.py](axplus/trial.py) |
| 质量评审 | 检查文件、题目规则、独立判分结果和轨迹合规性 | [quality.py](axplus/quality.py) · [rubric.py](axplus/rubric.py) |
| 回放与流式计量 | AgentX 按会话回放，`timed` 保留录制的等待与重叠。两者只重放模型请求 | [replay.py](axplus/replay.py) · [wire.py](axplus/wire.py) |
| 专项实验 | 操作缓存、施加负载、注入受控故障，核对资源与恢复证据 | [scenarios.py](axplus/scenarios.py) · [resources.py](axplus/resources.py) |
| 指标与报告 | 分场景计算指标、诊断缺项、生成 JSON 与 HTML | [metrics.py](axplus/metrics.py) · [review.py](axplus/review.py) · [html_report.py](axplus/html_report.py) |

默认使用本地策略。可选的规划模型只接收目标、候选工具和观测摘要，只能选择一个就绪工具。调用失败或返回越权动作时，控制器记录原因并退回本地策略。工具参数、进程控制和评分由本地代码管理。

## 接入被测程序

### 安装 BookBridge

默认被测程序位于 [`agents/bookbridge-agent/`](agents/bookbridge-agent/README.md)，已包含应用源码、`run_task`、依赖锁文件和练习样例。在主仓根目录为它创建独立环境，与测试 Agent 的根目录 `.venv` 分开。无需启动 Web 工作台，也无需在本机下载模型。

```sh
BB=agents/bookbridge-agent
python3 -m venv "$BB/.venv"
"$BB/.venv/bin/python" -m pip install -r "$BB/requirements/app.lock"
python3 -B -m taskforge doctor
```

`bookbridge_path` 显示所选路径，`bookbridge_missing` 列出缺少或不可执行的文件。ZIP 解压若丢失执行权限，执行 `chmod +x "$BB/run_task"`。文件检查不验证依赖、模型或登录状态。

| 想做什么 | 使用方式 |
| --- | --- |
| 从题库抽题，逐项核对译文 | [用现成题库选一题](agents/bookbridge-agent/README.md#从一题开始)或[交接新生成的题库](docs/AGENT-RUNBOOK.md#4-将题库交给测试-agent) |
| 用一个固定样例检查请求和交付 | 继续下方[生成配置](#生成配置)，使用 `scene.json` 的基础文件规则 |
| 比较其他版本或其他实现 | BookBridge 外部目录用 `--bb /绝对路径/bookbridge-agent`，其他可信程序用 [`--executable`](docs/CONTRACTS.md) |

从旧版迁移时，已有 JSON 配置仍包含生成时的绝对路径。请用新的输出文件重新生成配置。工具不会自动切换到同级独立仓。直接运行 `axplus` 时，以所选配置中的 `agent` 为准。

### 生成配置

下面使用仓内 [scene.json](agents/bookbridge-agent/examples/gaac/core-metrics/scene.json) 做单题练习。该题沿用深度研究赛道的 Markdown 文件接口，仅检查基础交付。以下命令使用[测试 Agent 环境](#1-安装环境)，模型服务需兼容 Chat Completions。将地址和模型名替换为实际值，服务根地址省略 `/v1`。

```sh
.venv/bin/python -B -m tools.bookbridge.quickstart \
  --upstream http://127.0.0.1:18080 \
  --model gaac-qwen3-4b
```

[配置工具](tools/bookbridge/quickstart.py)创建 `config/local.json`，默认单题、单轮、一个作答槽，拒绝覆盖已有文件。用 `--bb` 指定其他 BookBridge 路径。要运行 AgentX 回放，可在生成配置时加 `--tokenizer` 指向本地分词器目录。

> `127.0.0.1` 指运行测试的机器。在 Mac 连接远端 3090 时，填写可达的服务地址或已建立的本地转发地址。需要鉴权时通过环境变量 `GAAC_UPSTREAM_KEY` 提供密钥。

### 先检查，再执行

```sh
.venv/bin/python -B -m axplus plan --config config/local.json --goals quality
```

确认 `answer` 的 `missing` 为空，并核对模型地址和被测程序。下面的 `run` 会启动该程序并向模型发送请求。

```sh
.venv/bin/python -B -m axplus run --config config/local.json \
  --goals quality --out .runs/bb-quality-01
```

打开 `.runs/bb-quality-01/report.html`，检查任务是否合格、是否被接受，以及还缺哪些证据。要进一步验证时序回放，改用 `--goals timed-freeze-1` 和新的输出目录。BookBridge 原始调用为非流式，配置工具已启用 `streaming_copy`。首响和每 Token 耗时来自流式回放副本，服务需要支持分块用量上报。

## 测试目标与指标

`--goals` 接受场景名、指标编号或两者的组合。先用 `plan` 查看将执行的动作，尤其注意以下区别。

| 目标 | 实际范围 |
| --- | --- |
| `quality` | 只做基准作答与逐题评测 |
| `AG-1` | 基准作答及配置中各个背景并发档位的带压复测 |
| `agentx-freeze-1` | 本轮作答、冻结 Trace、使用 AgentX 以一个根会话回放 |
| `INF-2` | 展开与 TTFT 相关的回放引擎、Trace 来源和全部配置并发档位 |
| `all` | 包含参考 Trace、计费、缓存切换、压力与故障实验。缺少 `frozen_traces` 时，`reference` 会被阻塞 |

**单卡联调建议从一个作答槽、一个回放会话开始。** [开发配置](config/development.json)含 16 路并发档位。执行全量测试前，先按[部署指南](docs/architecture.html#deployment)核对设备余量、缓存恢复能力和测量适配器。

### 15 项指标覆盖

按 GAAC A 版 v0.2 实现。下表的“实测”指 [RTX 3090 与 Qwen3-4B 第二轮练习](docs/LAB-3090-20261218.md)中取得了可复算的样本。正式门槛、权重和人工签核仍待定。

| 类别 | 指标 | 实机证据 |
| --- | --- | --- |
| 任务交付 | AG-1 任务合格率、A02 交付时间 | 2 项实测 |
| 资源效率 | A03 每个被接受任务的实付成本、AG-3 每 GPU 卡时合格任务数 | 2 项待核，分别缺实付账单和 GPU 分配租约 |
| 推理 | INF-1 请求成功率、INF-2 首 Token 延迟、INF-7 每输出 Token 耗时、INF-6 达标吞吐 | 4 项实测 |
| KV Cache | KV-2 缓存开启后首响降幅、KV-4 上下文恢复首响、E3.4 首次恢复正确率 | 3 项实测 |
| 韧性 | RES-1 压力下达标吞吐保持率、RES-2 过载恢复时间、AG-4 故障后任务合格率、AG-5 任务无损恢复率 | 4 项实测 |

查看[逐项算法和算例](docs/TEST_MATRIX.md)、[原版 BookBridge 对照](docs/BOOKBRIDGE-3090-20261218.md)以及[增强入口的复测与失败记录](docs/LAB-3090-20261218.md)。样本量和负载条件各异，项目不生成官方总分。

## 报告与证据

每次汇总在 `--out` 指定的目录生成报告。只需将 `report.html` 传到电脑或手机，即可用支持本地 HTML 的浏览器离线查看。部分文件预览器会禁用筛选和图表切换。

| 文件 | 用途 |
| --- | --- |
| `report.html` | 查看本次运行概览、指标明细和缺项 |
| `quality-report.json` | 核对逐题评分、合格状态、接受状态和作品摘要 |
| `performance-report.json` | 查看各工具的数值、单位、分位数、样本量和缺失原因 |
| `review.json` | 核查 `measured`、`unmeasured`、`gaps` 和 `evidence_ready` |
| `events.jsonl`、`memory.json` | 追踪动作顺序、决策策略与最后状态 |
| `<工具名>/result.json`、`<工具名>/evidence/` | 复查工具结果及原始证据。回放请求可按 ID 对照 `sent.jsonl` 和 `terminal.jsonl` |

**如何解读结果？** 工具完成表示它产出了所需数据。任务合格还需检查交付、质量、计量和轨迹。任务被接受还需独立验真。例如作品规则分满分时，若模型从未上报 `cached_tokens` 导致对账失败，仍可能判为不合格。

已有 JSON 时可单独重建 HTML，无需再次调用模型。`report-context.json` 用于补充模型和压力窗口参数。[3090 示例报告](reports/GAAC-3090-20261218.html)合并了多个批次，重建命令见[离线复核](docs/LAB-3090-20261218.md#离线复核)。

```sh
.venv/bin/python -B -m axplus report --out .runs/bb-quality-01
```

## 运行管理

- **查询进度**　启动后在另一终端执行 `.venv/bin/python -B -m axplus status --out .runs/bb-quality-01`，读取已保存的状态。
- **暂停与继续**　控制器以前台进程运行。在输出目录创建 `STOP` 文件，当前动作结束后暂停。移走该文件，使用原命令继续尚未执行的动作。
- **异常与复测**　重启时会检查运行指纹和已有结果。遗留的 `running` 会标记为 `interrupted`，避免重复写入。修复失败或阻塞后使用新目录复测。缓存恢复未确认时，先检查 `cache/evidence/restore.json` 和服务实际配置。
- **退出码**　练习模式的 `run` 正常返回 0 表示没有未完成动作。存在缺口时返回 2。`acceptance` 和 `formal` 模式还要求 `evidence_ready` 为真。合成运行的该字段始终为假。

## 开发与验证

仓库以本地 Git 提交为准。初始基线标签为 `baseline/bb-pilot-1`。源码 ZIP 适合直接运行，Git bundle 适合恢复含提交历史的工作副本。将备份文件路径换成实际位置，目标目录请使用新名称。

```sh
git clone /path/to/gaac-agentX-plus.bundle restored-gaac
git -C restored-gaac fsck --full
git -C restored-gaac log --oneline -5
```

上一版 `dd1f1ca` 对应的完整环境通过 63 项回归。标准库副本通过 59 项，跳过 4 项可选集成测试。参阅[历史验证记录](docs/INTEGRATION.md)。本次目录启动、会话续接、API 出题及复核均未运行测试。运行材料、密钥和 `.runs/` 原始记录由使用者另行保管，默认不随源码归档。

在已安装 AgentX 的项目环境中运行回归测试。下列命令包含真实 AgentX CLI 与本机模拟推理服务，BookBridge 联调用例默认跳过。

```sh
AX_ENGINE_TEST=1 HF_HUB_OFFLINE=1 \
  .venv/bin/python -B -m unittest discover -s tests -v
```

已准备好[仓内 BookBridge 环境](#安装-bookbridge)时，加上 `AX_BOOKBRIDGE_TEST=1` 启用真实作答进程与本机模拟模型的联调。本次新增路径用例尚未运行。历史浏览器验证和已知限制见[验证记录](docs/GUIDE_CHECKS.md)。

扩展测试场景时，在 [工具目录与依赖](axplus/agent.py)中声明目标，在 [场景实现](axplus/scenarios.py)和[指标计算](axplus/metrics.py)中实现执行与统计。同步更新[测试用例](tests/)和[测试清单](docs/TEST_MATRIX.md)，再运行 `.venv/bin/python -B -m tools.guide.build` 更新图解与依赖数据。

## 数据与许可

- **本地运行边界**　仅运行可信命令和代码。正式场地需隔离选手进程、隐藏题、参考作品和计量证据。`.runs/` 可能含题面、模型正文和工具响应。分享 HTML 前也应核对任务标识和模型名称。
- **数据集**　项目未附带正式题库。[12 个数据发布件](.agents/skills/gaac-download/references/sources.json)列出地址、大小、许可及校验和。[下载工具](.agents/skills/gaac-download/SKILL.md)默认仅列计划。可运行 `.venv/bin/python .agents/skills/gaac-download/scripts/datasets.py agentx-256k` 查看单项信息。
- **BookBridge**　[来源与更新](agents/bookbridge-agent/README.md#来源与更新)记录随仓源码的独立仓基线和文件范围。模型、私有配置、历史数据库与原仓 Git 元数据均未引入。
- **评测基线**　同一 GAAC 工作区内可查 A 版指标 v0.2 和作品与性能评测图 v0.3，独立下载包使用[测试清单](docs/TEST_MATRIX.md)。gaac-data 的 11 项主表用于接口参考。
- **gaac-data**　[提取脚本](tools/vendor.py)按[固定提交](https://github.com/gaac-org/gaac-data/tree/5c5f52021e5f6a2f23f5f62f862228ed8b396c72)引入所需模块，保留 [LICENSE](vendor/gaac-data/LICENSE)、[NOTICE](vendor/gaac-data/NOTICE) 和[文件摘要](vendor/lock.json)。第三方许可适用于对应组件，数据集按各自许可使用。
- **AgentX**　使用 [agentx-harness 1.0.14](https://github.com/SemiAnalysisAI/agentx-harness/tree/agentx-v1.0.14) 提供的 [AIPerf 原始请求回放](https://github.com/SemiAnalysisAI/agentx-harness/blob/agentx-v1.0.14/docs/tutorials/raw-payload-replay.md)入口。自定义 GAAC 实验结果不具备 AgentX 榜单提交资格。
