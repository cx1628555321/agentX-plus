# BookBridge 练习题库与首测记录

[当前使用指南](AGENT-RUNBOOK.md) · [第二版验证](INTEGRATION.md) · 以下保留第一版试测及复算方式。

**[打开 5 题对照报告](../reports/BookBridge-5-20261218.html)** · [题库目录](../bank/bookbridge-v1/) · [原始评测报告](../.runs/taskforge-pilot/live/report.html) · 2026-12-18 · bb-pilot-1 · L0 工程验证

[TaskForge](../agentm/README.md) 负责出题、校验和抽题，生成评测配置。GAAC AgentX Plus 调用 BookBridge、计量并汇总判分结果。题库维护者核对参考作品与评分表，评测工程师复算得分和请求记录，英日语评审判断译文是否准确自然。当前五题全部用于练习，正式题库、正式门槛和人工签核待定。

## 这次验证了什么

本次由当前 Codex 会话（模型标识 `gpt-6.3-astra`）按[五个出题目标](../taskforge/examples/bookbridge-plan.json)原创中文材料，完成参考译文、总结、逐项评分表与正反例，保留[本次生成内容](../taskforge/examples/bookbridge-codex.json)。未联网搜题或下载数据集。未使用其他模型独立审题。被测方为本机 [BookBridge](../agents/bookbridge-agent/run_task) 的 `637af0f` 版本，实际调用 RTX 3090 上的 Qwen3-4B。

| 题目 | 任务 | 请求数 | 首测得分 | 复核重点 |
| --- | --- | ---: | ---: | --- |
| [01 雨停以前](../reports/BookBridge-5-20261218.html#bb-01) | 文学中译英 | 1 | 100，合格 | 词表接受 ticket，需复核“票根”的细节损失 |
| [02 仓库的更正单](../reports/BookBridge-5-20261218.html#bb-02) | 数量及单位中译英 | 1 | 75 | 1.25 千克正确，漏译“净重” |
| [03 取伞通知](../reports/BookBridge-5-20261218.html#bb-03) | 地点更正中译日 | 1 | 70 | 混入“深绿色の伞”，伞柄的译法也需复核 |
| [04 两台同名设备](../reports/BookBridge-5-20261218.html#bb-04) | 对话术语中译英 | 1 | 75 | 仅两处使用 verdant，第三处用 the new one 指代 |
| [05 潮汐簿的三次交接](../reports/BookBridge-5-20261218.html#bb-05) | 三章连续中译英 | 3 | 80 | 归还对象正确，原词表未覆盖 handed it over to the lighthouse administrator |

**5/5 份译稿交付，按首版规则合格 1/5，合格率 20%。** 每题 5 项共 100 分，每项按[规则](../taskforge/grade.py)全得或零分。练习合格需要至少 80 分、全部必过项通过、目标语与格式初筛通过，且文件、计量和轨迹检查通过。例如[第 2 题](../bank/bookbridge-v1/bb-02/rubric.md)为 20 + 25 + 20 + 0 + 10 = 75 分，净重必过项也未通过。词组匹配无法完整判断语义、指代或文风，分数仅供这批样本排查问题。

**第 5 题暴露了评分遗漏。** 80 分达到分数线，但归还给灯塔方这一必过项未命中。仅对原译文增加[候选同义表达](../taskforge/examples/pilot-review.json)后，离线重算为 100 分，把接收人换成邮差仍被拒绝。该规则使用了本轮输出，尚需新样本验证。保留原题库、首测记录和统计值。

## 题库怎样使用

当前默认被测程序已随仓提供，首次使用请先[安装 BookBridge](../agents/bookbridge-agent/README.md#安装)。下文历史实验当时使用独立仓，源码链接现指向同一提交的仓内副本。

每题的 `task.json` 是公开题面，含原文、目标语言、风格、术语和交付约束。评审侧保留 `translation.md`、`summary.md`、`rubric.json`、`rubric.md` 和 `validation.json`。配置指向题面，独立评分进程读取评分表。评审 HTML 含参考译文，不发给选手。本机同用户练习未做文件系统隔离。翻译任务沿用 BookBridge 的 `deep-research` Markdown 接口，关闭检索，仅考查翻译。

在 gaac-agentX-plus 根目录运行，使用项目 Python 环境。校验、抽题和查看计划均无需 GPU。下例从 5 题中无放回抽 2 题，Python 3.13.3 下种子 42 抽得 01 和 05。省略 `--count` 按题库顺序选全 5 题。配置文件须用新路径。

```sh
.venv/bin/python -B -m taskforge verify
.venv/bin/python -B -m taskforge config --upstream http://127.0.0.1:18080 \
  --model gaac-qwen3-4b --count 2 --seed 42 --out config/local-bb-draw.json
.venv/bin/python -B -m axplus plan --config config/local-bb-draw.json --goals quality
```

真实运行前，将示例地址换成已就绪的服务或本机隧道端口，确认服务返回完整 token 用量和缓存明细，包含真实零值。以上配置沿用[单题接入工具](../tools/bookbridge/quickstart.py)，要求所选 BookBridge 的 `.venv` 和 `run_task` 可用。生成配置时可加 `--tokenizer 本地分词器目录` 支持 AgentX 回放。以下命令会实际调用模型。

```sh
.venv/bin/python -B -m axplus run --config config/local-bb-draw.json --goals quality --out .runs/bb-draw-01
.venv/bin/python -B -m taskforge report --run .runs/bb-draw-01 --out .runs/bb-draw-01/book.html
```

### 重建及扩题

以下命令从本次 Codex 留下的文本重建题库，调用真实 BookBridge 解析器检查任务和分章，不再请求模型。已有题库受保护。省略 `--run` 可生成仅含题目、参考答案和评分表的评审页。

```sh
.venv/bin/python -B -m taskforge build --bank .runs/bb-rebuild-01
.venv/bin/python -B -m taskforge report --bank .runs/bb-rebuild-01 --out .runs/bb-catalog.html
```

增加题目时用 `build --plan 新目标.json --responses 新答卷.json --bank 新目录`，文件结构沿用上面的出题目标和生成内容。也可将 `--responses` 换为 `--provider 本地配置.json`，接入受信任的出题程序。当前未内置云端模型账号或自动调用 Codex 的凭据。配置的 `generate` 是可执行命令参数数组。

```json
{"author":"Codex","model":"实际模型标识","generate":["/absolute/path/to/author"],"hook_timeout_s":180}
```

程序从标准输入读入 `goal`、`instruction`、`example`、`avoid_titles` 和上次校验错误 `repair`，从标准输出返回一份与示例同结构的单题 JSON。TaskForge 检查原文重复、实际分章、权重与正反例。使用程序出题时，遇到内容校验失败反馈原因，每题最多尝试三次。整批通过后才生成新目录。固定答卷需由作者按报错修订。

## 工程验证记录

- **入库**　[索引](../bank/bookbridge-v1/index.json)摘要前缀 `ca7ab7372aff3697`。[5 题解析和分章通过](../bank/bookbridge-v1/events.json)。每题分别检查参考译文满分、等价表达通过和错误变体触发指定必过项，共 15/15 项符合预期。该数字只计算题库自检。
- **实测**　Mac 上运行 Harness、BookBridge CLI 与 AgentX 1.0.14，SSH 转发到 RTX 3090 单卡，vLLM 0.11.0。1 轮、1 作答槽、每题预算 120 秒，交付耗时含排队。[5 次作答](../.runs/taskforge-pilot/live/answer/result.json)共产生 7 个非流式模型请求，均有计量记录。原请求[冻结](../.runs/taskforge-pilot/live/freeze/result.json)后使用流式副本，根会话并发 1，[AgentX 回放](../.runs/taskforge-pilot/live/agentx-freeze-1/result.json)和[时序回放](../.runs/taskforge-pilot/live/timed-freeze-1/result.json)各成功 7/7。AgentX 以本地合成分词器装载原始请求体，计数来自服务端。样本仅用于链路验证，未做容量估计。[本轮 6 项有值](../.runs/taskforge-pilot/live/review.json)，覆盖 AG-1、A02、INF-1、INF-2、INF-6 和 INF-7。
- **环境恢复**　测试临时重启推理服务开启[缓存计量](../.runs/taskforge-pilot/meter.json)。[记录](../.runs/taskforge-pilot/live.log)中 SSH 附加转发端口 1080 和 7890 已被占用，实测服务通道正常。结束后核对[原启动参数、模型和工作进程](../.runs/taskforge-pilot/restore.json)均恢复。未修改 BookBridge 项目代码。
- **验证方法**　[53 项回归通过](../.runs/taskforge-pilot/tests.log)，含[题库测试](../tests/test_taskforge.py) 9 项。模拟出题程序先返回错误权重，收到反馈后修正并成功入库。浏览器离线禁用脚本，在 [320、390、768、1280 像素](../.runs/taskforge-pilot/html.log)下核对五题、25 项评分、跳转、展开和横向溢出。真机与人工翻译质量未验证。

以下命令复算本次报告、检查布局并执行本地回归。含 `.runs` 的路径指向这台 Mac 保存的原始记录。浏览器检查用的 `BROWSER_PYTHON` 指向另行准备好 Playwright 和 Chromium 的 Python 解释器。

```sh
.venv/bin/python -B -m taskforge report --run .runs/taskforge-pilot/live \
  --notes taskforge/examples/pilot-review.json --out reports/BookBridge-5-20261218.html
"$BROWSER_PYTHON" -B .runs/taskforge-pilot/check_html.py
AX_ENGINE_TEST=1 AX_BOOKBRIDGE_TEST=1 HF_HUB_OFFLINE=1 .venv/bin/python -B -m unittest discover -s tests -v
```
