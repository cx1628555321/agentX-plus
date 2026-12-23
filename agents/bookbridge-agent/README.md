# BookBridge · 翻译练习被测 Agent

[返回 GAAC AgentX Plus](../../README.md) · [题库生成](../../agentm/README.md) · [计量与判分接口](../../docs/CONTRACTS.md)

## 最近更新

**2026-12-18 · 0.2.1 · L0**　将 BookBridge 作为随仓提供的默认被测程序。源码基线为独立仓 `gaac-evaluation-adapter` 分支提交 `637af0f1ae7a6ac9c993cef150bcae20037c166b`。本次未运行被测程序或连接推理服务。原独立仓的 [3090 实验](../../docs/BOOKBRIDGE-3090-20261218.md)仅供对照。

## 在本仓中的职责

TaskForge 提供练习题，GAAC AgentX Plus 负责调度、计量和判分。BookBridge 只接收公开任务，分章调用推理服务，按题面要求交付一份 Markdown 译稿。支持无需检索的中译英、中译日翻译练习。

| 环节 | 对应代码 |
| --- | --- |
| 测试 Agent 启动独立作答进程 | [adapter.py](../../tools/bookbridge/adapter.py) → [run_task](run_task) |
| 解析题目、读取网关注入的模型配置、写入交付稿 | [gaac_task.py](bookbridge/gaac_task.py) |
| 切分长文、翻译、检查和修复 | [chunking.py](bookbridge/chunking.py) · [worker.py](bookbridge/worker.py) · [agent.py](bookbridge/agent.py) |
| 请求模型及临时保存进度 | [model.py](bookbridge/model.py) · [store.py](bookbridge/store.py) |
| 独立评审 | [TaskForge 评分程序](../../taskforge/grade.py) · [测试 Agent 质量核对](../../axplus/quality.py) |

标准入口每题使用临时数据库，进程结束后清理。实验室故障恢复场景另用 [durable.py](../../tools/bookbridge/durable.py) 持久化试次状态。两条路径的恢复结果应分开记录。

## 安装

在 **gaac-agentX-plus 根目录** 执行。面向 macOS / Linux，建议使用 Python 3.12 或 3.13。独立环境只安装 BookBridge 应用依赖，测试 Agent 的环境另行管理。若使用 ZIP 解压且执行权限丢失，先执行 `chmod +x agents/bookbridge-agent/run_task`。

```sh
BB=agents/bookbridge-agent
python3 -m venv "$BB/.venv"
"$BB/.venv/bin/python" -m pip install -r "$BB/requirements/app.lock"
python3 -B -m taskforge doctor
```

`doctor` 中的 `bookbridge_path` 应指向本目录。`bookbridge_files` 只检查入口与解释器的文件和执行权限。依赖、模型可用性和鉴权需另行核对。使用已有兼容推理服务即可，无需启动工作台或在本机部署 GPU 模型。

## 从一题开始

先准备配置。示例使用 [五题练习库](../../bank/bookbridge-v1/index.json)，固定种子抽一题。地址和模型名按实际服务替换，根地址省略 `/v1`。`config` 不向模型发送请求。

```sh
python3 -B -m taskforge config --bank bank/bookbridge-v1 --count 1 --seed 42 \
  --upstream http://127.0.0.1:18080 --model gaac-qwen3-4b --out .runs/bookbridge.json
python3 -B -m axplus plan --config .runs/bookbridge.json --goals quality
```

确认配置中的 `agent` 指向预期路径且 `answer` 的 `missing` 为空。若服务需要密钥，只在测试进程环境中注入 `GAAC_UPSTREAM_KEY`。出题账户与被测服务分别配置。以下 `run` 会调用真实模型，使用新的输出目录。

```sh
python3 -B -m axplus run --config .runs/bookbridge.json --goals quality --out .runs/bookbridge-01
python3 -B -m taskforge report --bank bank/bookbridge-v1 \
  --run .runs/bookbridge-01 --out .runs/bookbridge-01/comparison.html
```

评测人员查看 `report.html` 和含答案的 `comparison.html`，核对交付物、判分、请求计量和轨迹。任务合格条件见[题库判分说明](../../agentm/README.md#接入测试-agent)。同一批次不再重复执行 `taskforge test`。

## 来源与更新

随仓保存的文件来自上述本地提交，包括原版 `bookbridge/` 应用包、`run_task`、`pyproject.toml`、`requirements/app.lock`、`.gitignore`、[GAAC 基础样例](examples/gaac/translation-smoke.json)和[三项单题练习及请求生成器](examples/gaac/core-metrics/)。此 README 面向评测接入。原仓的运维脚本、测试报告、虚拟环境、私有配置、数据库、模型和用户书稿均未引入。

本目录由主仓 Git 直接跟踪，无需初始化子模块。更新时从独立仓选定提交，仅同步上述文件并记录版本。保留现有接入说明，使用 `--bb /绝对路径/bookbridge-agent` 可对照不同版本。切换版本或移动目录后重新生成配置。已有配置保留原绝对路径。
