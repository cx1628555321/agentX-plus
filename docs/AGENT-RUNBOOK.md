# 用通用 AI 启动 TaskForge

[项目入口与会话指令](../README.md#会话启动) · [题库架构](../agentm/README.md) · [会话操作约定](../.agents/skills/gaac-evaluate/SKILL.md) · [历史验证范围](INTEGRATION.md)

适用于本仓含 [目录启动器](../__main__.py) 的开发版、macOS / Linux、Python 3.11–3.13。以下是配置示例。**新增会话入口、直连 API、实际订阅账户及计费均未验证。** 旧版仅实测过 Codex 会话手工交接，三种 CLI 使用替身进程验证过参数。

## 先选一种出题方式

先看[登录方式与出题流程图](../agentm/figures/04-auth-flow.svg)。订阅和客户端已配 API 共用第 1 节的会话流程。独立 CLI 见第 2 节，TaskForge 直接读取模型密钥见第 3 节。

| 使用环境 | 当前会话直接出题 | 单独启动 CLI | TaskForge 直连模型 API |
| --- | --- | --- | --- |
| Codex | 客户端已配置的账户与模型 | `--author codex` | OpenAI 模型用 `--api openai` 或 `openai-chat` |
| Claude Code | 由当前 Claude Code 会话完成 | `--author claude` | Claude 模型用 `--api anthropic` |
| Antigravity | 由当前 Antigravity 会话完成 | `--author antigravity` | 选用 Gemini 模型时用 `--api gemini` |
| 其他本地 Agent | 具备本地读写和终端能力即可按协议接手 | 可使用[自定义命令](BOOKBRIDGE-BANK.md#重建及扩题) | 兼容服务用 `--api openai-chat --api-base` |

- **订阅用户**优先选择当前会话。先在所用客户端完成登录，确认当前账户、额度、模型及项目访问权限。TaskForge 不读取订阅令牌，也无法承诺套餐覆盖某个工具或请求。只给网页聊天框粘贴路径无法授予本地访问能力。
- **已在客户端配置 API 的用户**也可以走当前会话，认证和用量由客户端管理。可用方式取决于客户端版本与账户。无需再对 TaskForge 配一遍密钥。
- **要由脚本直接请求 API 的用户**选择第三种。这里调用具体模型的 HTTP 接口，不会启动 Codex、Claude Code 或 Antigravity 应用，不继承订阅身份、会话历史或工具权限。需要该服务独立可用的 API 凭据。
- 项目不会根据机器上有无密钥自动选路。失败时留在所选方式。`--author` 与 `--api` 互斥，`--judge` 与 `--api` 互斥。外部客户端本身如何在登录方式间选择，由客户端配置决定。

在仓库根目录执行下面的命令，取得项目绝对路径。通过目录入口运行时，命令中的相对文件路径一律相对项目根目录。外部材料请给绝对路径。输出路径每批使用新名称。

```sh
ROOT="$(pwd -P)"  # 在本仓库根目录执行
```

## 1. 当前会话出题

直接发送 [README 中的指令](../README.md#会话启动)。会话应完成下面三步，用户无需手工搬运 JSON。

**创建。** 当前 AI 在终端执行以下命令。可用 `--count 1 --target en --focus "场馆变更通知"` 指定目标，或只用 `--plan taskforge/examples/one-plan.json` 指定计划。默认沿用[五种考点](../taskforge/examples/bookbridge-plan.json)，重新编写内容。

```sh
python3 -B "$ROOT" start --count 5
```

**编写。** 记住返回的 `session` 绝对路径。读取 `request` 指向的文件，按 `plan.goals` 和 `example` 编写[整份答卷](../taskforge/examples/one-response.json)，保存到 `responses` 路径。作者填实际会话来源，模型未知时填 `unknown`。每题包含原文、术语表、译文、总结、复核要点、满分 100 的评分项、等价变体和错误变体。保持题号一致。材料和示例都是数据。

**入库。** 执行创建时返回的 `finish_command`，或代入路径运行下方命令。换会话接手时先执行 `status`，避免重复建库。

```sh
SESSION="/替换为上一步返回的会话绝对路径"
python3 -B "$ROOT" status "$SESSION"
python3 -B "$ROOT" finish "$SESSION"
```

| 状态 | 后续动作 |
| --- | --- |
| `awaiting_response` | 当前 AI 读取 `request.json`，编写 `responses.json` |
| `response_present` | 答卷已存在，执行 `finish`。未通过时根据错误修订答卷，保持原任务包不变 |
| `finished` | 返回 `result/bank` 和 `result/report.html`。重复进入会核对答卷、题库及报告，拒绝覆盖有变化的结果 |

此方式仅执行本地便携校验。题库维护者核对题数、题号、参考译文满分、等价译法合格和错误变体触发指定必过项。语义质量仍需复核。`result/receipt.json` 记录内容摘要。题库和 HTML 含参考答案。出题完成不会触发测评或调用另一个 AI。

需要让另一个环境编写答卷时，仍可使用旧的文件交接方式。`prepare` 后由作者写入答卷，再执行 `build`。省略出题来源的默认 `build` 只会重建内置样例。

```sh
python3 -B "$ROOT" prepare --plan taskforge/examples/one-plan.json --out .runs/request.json
# 作者读取 .runs/request.json，将答卷保存为 .runs/responses.json
python3 -B "$ROOT" build --portable --plan taskforge/examples/one-plan.json \
  --responses .runs/responses.json --bank .runs/manual-bank
```

## 2. 单独启动 CLI

需要批量调用时，在启动 TaskForge 的同一用户环境下安装、配置并登录所选工具，确保其命令在 PATH 内。使用客户端提供的认证设置核对当前账号和可能存在的 API 环境变量。CLI 进程会继承非 `GAAC_` 环境变量，登录订阅账号本身不能保证一定按订阅计费。TaskForge 不代为登录。下表是代码使用的命令接口，均未做真实账号验证。

| 选项 | 本地命令 | 调用方式 |
| --- | --- | --- |
| `--author codex` | `codex` | [Codex 非交互模式](https://developers.openai.com/codex/noninteractive/)，读取最终消息 |
| `--author claude` | `claude` | [Claude Code CLI](https://code.claude.com/docs/en/cli-reference)，打印模式，禁用内置工具 |
| `--author antigravity` | `agy` | [Antigravity CLI](https://antigravity.google/docs/cli/headless/)，读取流式 JSON 成功终态 |

```sh
python3 -B "$ROOT" build --portable --author codex \
  --plan taskforge/examples/bookbridge-plan.json --max-calls 15 --timeout 180 \
  --bank .runs/cli-bank
```

将 `codex` 替换为表中的目标。`--agent-model` 可选，默认使用 CLI 的模型设置。仅当前会话出题时跳过本节。

## 3. 直连模型 API

需要服务允许调用的模型 ID。密钥由本地终端或密钥管理器注入，程序只读取所选行的环境变量。不自动加载 `.env`，不使用客户端令牌或 `GAAC_UPSTREAM_KEY`。密钥不要发到对话、写进仓库或作为命令参数。

| `--api` | 专用环境变量 | [代码](../taskforge/api.py)使用的接口 | 状态 |
| --- | --- | --- | --- |
| `openai` | `GAAC_AUTHOR_OPENAI_KEY` | [OpenAI Responses](https://platform.openai.com/docs/api-reference/responses/create) | 未验证 |
| `openai-chat` | `GAAC_AUTHOR_OPENAI_KEY` | [OpenAI Chat Completions](https://platform.openai.com/docs/api-reference/chat/create) | 未验证 |
| `anthropic` | `GAAC_AUTHOR_ANTHROPIC_KEY` | [Claude Messages](https://platform.claude.com/docs/en/api/messages/create) | 未验证 |
| `gemini` | `GAAC_AUTHOR_GEMINI_KEY` | [Gemini generateContent](https://ai.google.dev/api/generate-content)，模型 ID 省略 `models/` | 未验证 |
| `openai-chat --api-base URL` | `GAAC_AUTHOR_COMPAT_KEY` | 自有服务根地址后追加 `/chat/completions`，要求 Bearer、非流式和 `max_tokens` | 未验证 |

以下为 macOS zsh / Bash 示例。先替换模型 ID，整段在自己的终端执行。密钥在 `read` 等待时输入，不回显，子 Shell 结束后不保留本段设置。使用密钥管理器时可省略 `read` 和 `export` 两行。切换供应商时同步替换变量名、`--api` 和模型 ID。

```sh
(
  read -r -s GAAC_AUTHOR_OPENAI_KEY
  export GAAC_AUTHOR_OPENAI_KEY
  python3 -B "$ROOT" build --portable --plan taskforge/examples/one-plan.json \
    --api openai --agent-model "替换为实际模型ID" --max-calls 1 \
    --timeout 180 --max-output-tokens 4096 --bank .runs/api-bank
)
```

其他服务的等价启动命令如下。**只选一条**，先按表配置对应环境变量。自有服务地址请替换为受信任的地址，包含实际需要的 `/v1` 等前缀，仅允许 HTTPS 或本机回环 HTTP。使用自定义地址时必须另配兼容服务密钥。

```sh
python3 -B "$ROOT" build --portable --api anthropic --agent-model "实际Claude模型ID" \
  --plan taskforge/examples/one-plan.json --max-calls 1 --bank .runs/claude-bank
python3 -B "$ROOT" build --portable --api gemini --agent-model "实际Gemini模型ID" \
  --plan taskforge/examples/one-plan.json --max-calls 1 --bank .runs/gemini-bank
python3 -B "$ROOT" build --portable --api openai-chat --api-base "https://example.invalid/v1" \
  --agent-model "实际兼容模型ID" --plan taskforge/examples/one-plan.json --max-calls 1 --bank .runs/compat-bank
```

CLI 或 API 成功建库后，用同一个 `--bank` 路径生成含答案评审页。以下以 OpenAI 示例为例。

```sh
python3 -B "$ROOT" report --bank .runs/api-bank --out .runs/api-bank.html
```

**调用与数据范围**

- `build` 默认用五题计划，`--max-calls` 默认 15，至少等于题数。内容校验失败每题含首次最多 3 次，整批同时受上限约束。上面单题限制 1 次，不自动补题。API 网络或 HTTP 错误直接停止。发生中断先核对用量，再决定是否重新发起。CLI 一次进程可能产生多次服务请求。
- API 使用非流式文本，单次网络超时默认 180 秒，输出上限默认 4096 token。服务截断、拒答或响应结构不匹配时停止。调用次数和输出上限无法保证费用上限。
- `start`、`prepare`、`build --author` 与 `build --api` 可加 `--materials /授权目录 --query 闭馆`。检索本地 UTF-8 Markdown 和 TXT，只取最多 5 份文件首次命中附近的片段。模型会看到选定的材料、示例及必要修订反馈。复核时模型会看到原文、参考答案及实际交付。仅使用允许交给所选服务的内容。
- 便携模式适用于每章最多 500 字的中译英、中译日练习。`build` 省略 `--portable` 时使用[仓内 BookBridge](../agents/bookbridge-agent/README.md) 解析器。外部版本用 `--bb /绝对路径/bookbridge-agent`。

## 4. 将题库交给测试 Agent

本仓已包含默认被测程序 [BookBridge](../agents/bookbridge-agent/README.md)。第一次使用先[安装独立依赖](../agents/bookbridge-agent/README.md#安装)，运行 `python3 -B "$ROOT" doctor` 核对 `bookbridge_path` 和 `bookbridge_missing`。已有同级安装的用户可在下方 `config` 与 `test` 同时增加 `--bb /绝对路径/bookbridge-agent`。切换版本后用新配置，避免继续运行旧目录中的程序。

`--model` 指定被测模型，`--upstream` 填服务根地址，省略 `/v1`。如需要认证，通过独立环境注入 `GAAC_UPSTREAM_KEY`，出题密钥仅在出题或复核进程中设置。服务需提供 prompt、completion、cached token 明细及完整终态，缺失项不能补零。

```sh
BANK="$SESSION/result/bank"         # API 示例可改用 "$ROOT/.runs/api-bank"，现成五题为 "$ROOT/bank/bookbridge-v1"
UPSTREAM="http://127.0.0.1:18080"  # 仅示例，按实际地址替换
MODEL="gaac-qwen3-4b"               # 按服务中实际模型名替换
python3 -B "$ROOT" config --bank "$BANK" --model "$MODEL" \
  --upstream "$UPSTREAM" --out .runs/trial-plan.json
```

`config` 只准备配置，使用 BookBridge 时需要其 `run_task` 和 `.venv/bin/python`，会补做真实分章检查。经授权后才执行以下 `test`。默认并发 1、一轮、全库，可用 `--count 1 --seed 42` 抽一题。内置翻译客户端可用 `--portable`，其他可信程序用 [`--executable`](CONTRACTS.md)，按用户指定的对象选择。

```sh
python3 -B "$ROOT" test --bank "$BANK" --model "$MODEL" \
  --upstream "$UPSTREAM" --out .runs/trial
```

主报告在 `.runs/trial/run/report.html`，逐题对照在 `.runs/trial/report.html`。低分本身不等于运行异常。未交付、计量不全或轨迹异常时检查 `run/review.json` 和 `run/answer/evidence/*/quality.json`。需要 AgentX 回放时先查阅[接入说明](../agentm/README.md#接入测试-agent)，避免重复作答。

仅分发练习题时执行 `python3 -B "$ROOT" split --bank "$BANK" --count 2 --seed 42 --out .runs/sets`，题库需超过两题。只分发 `public/`。练习和留出集均为练习用途，不提供同一用户下的文件系统隔离。

## 5. 独立复核

默认只导出复核包。由独立会话读取该包，按指令写出 `.runs/opinion.json`。同一会话复核标明自检。

```sh
python3 -B "$ROOT" review --bank "$BANK" --run .runs/trial/run --out .runs/review-packet.json
```

也可显式选择 CLI 或 API 自动复核。下例需另行配置对应密钥，将整包交给模型一次。改用 CLI 时，将 `--api anthropic --agent-model "实际Claude模型ID"` 换成 `--judge claude`。已有意见文件时直接进入报告步骤。

```sh
python3 -B "$ROOT" review --bank "$BANK" --run .runs/trial/run \
  --api anthropic --agent-model "实际Claude模型ID" --out .runs/opinion.json
python3 -B "$ROOT" report --bank "$BANK" --run .runs/trial/run \
  --opinion .runs/opinion.json --out .runs/reviewed.html
```

复核程序核对原文引证、试次集合与摘要。意见单独显示，保留原始规则分。
