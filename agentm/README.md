# TaskForge 题库 Agent

TaskForge 是 [GAAC AgentX Plus](../README.md) 的题库生成 Agent。它为每题准备题面、参考作品、答案要点、评分表和正反例。测试 Agent 负责发题、计量和判定，默认由[仓内 BookBridge](../agents/bookbridge-agent/README.md) 负责作答。

[让通用 Agent 接手](../docs/AGENT-RUNBOOK.md) · [五题复测](../reports/BookBridge-v2-20261218.html) · [快速开始](#快速开始) · [架构设计](#架构设计) · [运行时序](#运行时序) · [接入测试 Agent](#接入测试-agent) · [待解决问题](#待解决问题)

## 最近更新

**2026-12-18 · 随仓被测 Agent**

- `doctor`、`build`、`config` 和 `test` 默认使用 `agents/bookbridge-agent/`。外部版本仍可用 `--bb`。会话出题和 `--portable` 可独立使用。本次未运行 BookBridge 联调，旧版实测记录保留原口径。

**2026-12-18 · 会话启动和 API 直连 · 未验证**

- 新增[登录方式与出题流程图](#登录方式与出题流程)，展示四种认证配置如何进入三条出题路径，以及出题与测试的密钥边界。
- 新增[目录入口](../__main__.py)。当前 AI 负责原创内容，[会话模块](../taskforge/session.py)保存计划、定位答卷、校验入库和生成评审页，支持中断后继续。
- [模型 API](../taskforge/api.py)可用于出题和复核，按显式参数选择 OpenAI、Claude、Gemini 或兼容服务。使用独立的 `GAAC_AUTHOR_*` 密钥。当前会话和 CLI 使用各自客户端的认证方式。
- 本次只写代码与文档，未运行新增流程，未验证订阅、接口、模型或计费。以下为此前版本的记录。

**2026-12-18 · 通用 Agent 接入**

- [真机复测](../docs/INTEGRATION.md)已完成。干净副本通过 59 项，另有 4 项在完整环境通过。常规接入优先参考[操作指南](../docs/AGENT-RUNBOOK.md)。

- `prepare` 导出会话出题包，`build --author` 支持 Codex、Claude Code、Antigravity CLI。可按检索词从授权的本地 Markdown 和纯文本材料中选取片段。自动出题按调用次数和单次超时限制开销。
- `split` 生成独立练习库、留出库和公开练习题面。两库都保留练习标识，不能作为正式评测隔离证明。
- `test` 驱动测试 Agent 作答并生成报告，支持 BookBridge、内置示例和指定可执行程序。计量不全时保留报告并返回错误。`review` 可提交带引文的复核意见，不能覆盖规则分。

**2026-12-18 · bb-pilot-2 · 兼容性与判分修正**

- `python3 -m taskforge demo --out .runs/first` 在新目录构建修订练习库，使用内置翻译客户端、本机模拟模型和测试 Agent 生成 `report.html`。仅需 Python 3.11–3.13。5 份录制译稿分为 7 次请求，模拟计量仅供流程验证。
- [第二版规则](../taskforge/examples/revision-2.json)收紧“票根”和日语雨伞要求，接受交还灯塔方的同义表达，增加错误接收人反例。对原稿离线复算依次为 70、75、85、75、100 分。第 3 题未通过雨伞必过项。仅第 5 题合格。首测与默认 v1 数据保持原样。
- `build --revised --portable --bank 新目录` 重建 v2。便携模式仅检查每章最多 500 字的输入，使用 BookBridge 测试便携题库时会补做真实解析。配置支持 `--rounds`，未交付的试次计入分母，已登记文件丢失则拒绝复算。

**2026-12-18 · bb-pilot-1 · 翻译练习**

- Codex 生成 [5 道题](../bank/bookbridge-v1/index.json)，覆盖文学、数量与单位、日语通知、对话术语和跨章衔接。每题的三项评分自检均通过。
- 支持本地出题程序按反馈修正、固定种子随机抽题，以及在离线 HTML 中逐题对照参考译文和实际交付。
- [首轮实测](../docs/BOOKBRIDGE-BANK.md)使用 RTX 3090 上的 Qwen3-4B，并发 1。BookBridge **交付 5/5，按首版规则合格 1/5**。AgentX 和时序回放各成功 7/7 次。结果仅供练习，未经人工签核。

## 快速开始

**让现在的 AI 出题**　将[会话启动指令](../README.md#会话启动)发给已登录的本地 Agent。提供包含 `taskforge/` 的仓库根目录，`agentm/` 仅保存说明与图。订阅或已配 API 的会话均可走同一套文件交接协议。客户端需要本机终端和项目读写权限。

### 登录方式与出题流程

[![订阅登录与客户端 API 共用当前会话。独立 CLI 和 TaskForge 直连 API 分别使用工具认证和出题专用密钥。所有路径经过校验入库后，可另行启动测试。](figures/04-auth-flow.svg)](figures/04-auth-flow.svg)

[放大流程图](figures/04-auth-flow.svg) · [查看各服务完整配置与命令](../docs/AGENT-RUNBOOK.md)

| 认证由谁管理 | 出题 | 复核已有交付 |
| --- | --- | --- |
| 当前客户端，订阅登录或已配 API | `start` → 会话写入答卷 → `finish` | `review` 导出复核包，交由会话填写意见 |
| 独立 CLI，按工具配置认证 | `build --author` | `review --judge` |
| TaskForge 直连模型，读取服务专用密钥 | `build --api` | `review --api` |

会话结果默认保存在 `.runs/session-*/result/`。独立 CLI 或直连 API 建库后，用 `report` 导出 HTML。评审页含答案，测试 Agent 只向被测 Agent 发送公开题面。实际登录、接口和费用未验证。[历史验证记录](../docs/INTEGRATION.md)。

### 离线查看与重建样例

以下旧版操作在项目根目录运行，需要 Python 3.11–3.13。

**离线看题**　无需 GPU 或密钥。成功时显示 `5 verified`。HTML 含参考答案，仅供评审使用。

```sh
python3 -B -m taskforge verify
python3 -B -m taskforge report --out .runs/bookbridge-catalog.html
```

**重建五题**　先[安装仓内 BookBridge 依赖](../agents/bookbridge-agent/README.md#安装)。默认读取[出题计划](../taskforge/examples/bookbridge-plan.json)和[本轮 Codex 答卷](../taskforge/examples/bookbridge-codex.json)，调用 BookBridge 解析器核对分块。只需便携校验时加 `--portable`。输出目录必须是新目录。

```sh
python3 -B -m taskforge build --bank .runs/bb-rebuild-01
python3 -B -m taskforge verify --bank .runs/bb-rebuild-01
```

## 架构设计

上面的[登录流程图](#登录方式与出题流程)说明由谁出题。下图展开 `build` 读取已保存答卷或调用本地程序时的处理过程，示例使用 BookBridge 解析器。选择 `--portable` 时改用内置分章校验。

[![架构图。出题计划与答卷进入 TaskForge，校验后按公开题面、评审材料、版本与来源分别保存。](figures/01-architecture.svg)](figures/01-architecture.svg)

原始设计 v0.3 规划了练习题库和正式题库。当前[生成器](../taskforge/agent.py)只生成练习题，支持以下输入方式，每次选择一种。

- `start` 与 `finish` 交给当前会话出题，`status` 用于接手。
- `build --api` 直连选定的模型 API，须指定 `--agent-model`。这条路径不启动任何 AI 客户端。
- `--responses` 从保存的答卷重建题库，不请求模型。
- `--author codex`、`--author claude` 或 `--author antigravity` 由已登录的 CLI 逐题生成。
- `--provider` 由受信任的本地程序逐题生成内容，按[出题接口](../docs/BOOKBRIDGE-BANK.md#重建及扩题)返回 JSON。

| 使用者 | [BB-02 文件](../bank/bookbridge-v1/bb-02/) | 用途 |
| --- | --- | --- |
| 被测 Agent | [task.json](../bank/bookbridge-v1/bb-02/task.json) | 测试 Agent 提取公开字段，生成 `public.json` 发题 |
| 评审人员 | [translation.md](../bank/bookbridge-v1/bb-02/translation.md) · [summary.md](../bank/bookbridge-v1/bb-02/summary.md) · [rubric.md](../bank/bookbridge-v1/bb-02/rubric.md) | 核对参考译文、答案要点和得分依据 |
| 评分程序与题库维护者 | [rubric.json](../bank/bookbridge-v1/bb-02/rubric.json) · [validation.json](../bank/bookbridge-v1/bb-02/validation.json) | 执行评分规则、复算正反例 |

## 运行时序

[![运行时序图。逐题校验，内容错误时向本地出题程序反馈，整批复验通过后才写入新题库。](figures/02-runtime.svg)](figures/02-runtime.svg)

入库要求参考译文满分、等价表达合格、错误变体触发指定必过项。内容校验失败时，自动出题程序每题最多尝试 **3 次**，含首次，同时受整批调用上限约束。会话方式由当前 AI 修订原答卷并重新执行 `finish`。任一题最终失败，整批停止，目标目录不保留半成品。

## 接入测试 Agent

[![集成图。TaskForge 生成配置，GAAC AgentX Plus 发题给 BookBridge，结合独立评分和网关记录判定合格。可选的性能分支回放模型请求。](figures/03-integration.svg)](figures/03-integration.svg)

**抽题与预览**　使用[仓内 BookBridge](../agents/bookbridge-agent/README.md) 的 `run_task` 和独立 `.venv`。以下命令从默认题库随机抽取两道不同的题，不连接模型。省略 `--count` 可选全部五题。请填入实际服务地址、模型名和新配置文件名。若使用新题库，在 `config` 和 `report` 中传入相同的 `--bank`。更换被测版本后重新生成配置。

```sh
mkdir -p .runs
python3 -B -m taskforge config --count 2 --seed 42 \
  --upstream http://127.0.0.1:18080 --model gaac-qwen3-4b --out .runs/bb-draw-01.json
python3 -B -m axplus plan --config .runs/bb-draw-01.json --goals quality
```

**执行测试**　确认服务返回完整的 token 用量和缓存明细后执行。`quality` 会调用模型作答并判分。图中虚线分支需另选 [Trace 回放目标](../README.md#测试目标与指标)。

```sh
python3 -B -m axplus run --config .runs/bb-draw-01.json --goals quality --out .runs/bb-draw-01
python3 -B -m taskforge report --run .runs/bb-draw-01 --out .runs/bb-draw-01/book.html
```

[评分程序](../taskforge/grade.py)按词组、次数和顺序计分，各项得满分或零分。练习合格需 **至少 80/100 分且全部必过项通过**，同时通过目标语初筛和[文件、计量、轨迹检查](../axplus/quality.py)。例如 BB-02 漏译“净重”，得 20 + 25 + 20 + 0 + 10 = 75 分，且未通过净重必过项。

## 待解决问题

| 当前限制 | 后续验证方向 |
| --- | --- |
| [BB-05](../reports/BookBridge-5-20261218.html#bb-05) 的正确同义表达被拒，离线扩词后从 80 分升至 100 分，首测保持原值 | 用新样本同时验证正确改写和错误交接对象，验证不同复核模型与人工评审的一致性 |
| 已按原文去重并拆分留出集，同一系统用户仍可读取评审文件 | 按来源与相似度排查泄漏，在独立账户或沙箱中验证权限 |
| 旧版 Codex 文件交接已实测，三种 CLI 仅有替身进程记录。本次会话启动、续接及 API 路径均未验证 | 后续分别验证客户端授权、账户与计费、模型回复和异常处理，核对出题与测试服务的密钥隔离 |
| 多轮对照仅通过本地模拟验证，真实试测限于翻译任务，借用 `deep-research` 的 Markdown 接口 | 扩展 PPT、财报、深度研究的原生交付与评分，按任务核对多轮、并发和 [15 项指标](../docs/TEST_MATRIX.md)的实测覆盖 |

[源码](../taskforge/agent.py) · [回归测试](../tests/test_taskforge.py) · [首测证据与复算命令](../docs/BOOKBRIDGE-BANK.md#工程验证记录)
