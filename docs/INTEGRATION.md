# 通用 Agent 接入与 BookBridge 验证

[操作指南](AGENT-RUNBOOK.md) · [五题复测](../reports/BookBridge-v2-20261218.html) · [单题接入](../reports/BookBridge-handoff-20261218.html) · [脱敏结果与摘要](verification/taskforge-live.json)

2026-12-18 · L0 工程验证 · 未人工签核。供维护者复现出题、运行测试和核对证据。正式题源、竞赛门槛、独立评审和发布时间待定。

> 本文记录截至本地提交 `dd1f1ca` 的历史结果。之后新增的目录启动、`start/status/finish` 与 API 出题及复核均未执行。真实账户的订阅权益、登录与费用未验证。配置见[通用 Agent 指南](AGENT-RUNBOOK.md)。

前次接入编写的[会话回归用例](../tests/test_session_entry.py)和 [API 模拟用例](../tests/test_author_api.py)均未运行。后续由维护者运行 `python3 -B -m unittest discover -s tests -p 'test_session_entry.py'` 与 `python3 -B -m unittest discover -s tests -p 'test_author_api.py'`。检查从其他目录启动、修订答卷、重复进入、拒绝篡改、请求格式、密钥选择、调用上限和异常停止。即使这些用例通过，真实服务的权限与计费仍须单独验证。

## 仓内被测程序接入

2026-12-18 将独立仓 `637af0f1ae7a` 的 [BookBridge 应用和评测入口](../agents/bookbridge-agent/README.md) 引入主仓提交 `f6895ca`。导入时逐项比对 Git 对象与文件模式，23 个来源文件一致。新环境安装、仓内作答进程、模拟网关联调和真实推理均待验证。[待执行清单](TEST_MATRIX.md#仓内-bookbridge-接入检查)单列本轮变更。

## 此前验证过的路径

| 路径 | 实际检查 | 结果与边界 |
| --- | --- | --- |
| 当前 Codex 会话 | 读取 `prepare` 出题包，原创[场馆通知](../taskforge/examples/one-response.json)，驱动 TaskForge 和测试 Agent 调用真实 BookBridge | 题目校验通过。修复后 1/1 交付，100 分。与内置五题分开统计 |
| 自动出题与复核 | [独立替身进程](../tests/test_drivers.py)模拟三种 CLI，检查参数、标准输入输出、错误 JSON 修正、调用上限、超时、非零退出和复核引用 | 接口测试通过。Codex CLI 0.142.4 仅检查命令帮助，未通过第二个 Codex 进程计费。未发现 `claude` 与 `agy` 可执行文件。三家线上 CLI 登录、真实模型返回与费用均未验证 |
| 题库及报告 | [便携测试](../tests/test_portable.py)和[原题库测试](../tests/test_taskforge.py)覆盖目录保护、规则复算、摘要、分章、抽样、多轮、未交付及篡改 | 练习规则使用字面词组、顺序和次数。语义意见为同一 Codex 会话自检，不影响合格统计 |
| 外部程序 | 单独执行本地测试客户端，检查收到公开题面、缺计量时报告仍保存且进程返回错误 | 仅验证可信程序的接口。未实现文件系统沙箱。独立账户、正式考题隔离及近似题去重待验证 |
| 真实推理与 Trace | Mac 上运行 BookBridge、计量网关和 AgentX。SSH 转发到 RTX 3090，vLLM 0.11.0，Qwen3-4B | 5 题 1 轮，作答槽 1，回放根会话并发 1，单题预算 120 秒。仅本轮 AG-1、A02、INF-1、INF-2、INF-6、INF-7 有值，不外推容量 |

## 实测复盘

基线为本地提交 `19aa584`，修复批次 `4c36c21`，通用 Agent 接入 `8a373ea`。BookBridge 保持提交 `637af0f`，模型服务名 `gaac-qwen3-4b`。主机为 macOS arm64，Python 3.13.3，AgentX Harness 1.0.14，gaac-data 锁定 `5c5f52021e5f`。

1. **单题失败与修复。** 首次已交付，规则分 80。服务未返回 `cached_tokens`，且南门禁止入场的被动表达未命中必过项。保留失败记录，增加正确表述与允许入场反例，给测试命令补上计量失败退出和 HTML 原因。检查服务器空闲后临时启用缓存明细，实测预热请求的缓存计数为 0 与 208。复测译稿摘要相同，计量完整、规则分 100，合格。修复用过该输出，此题只作回归样例。
2. **五题复测。** 第二版中 BB-01 要求保留票根，BB-03 增加伞柄同义词并要求正确使用日文雨伞用字，BB-05 将交还动作与灯塔方绑定。五题得分依次为 70、75、85、75、100。BB-03 未通过必过项。仅 BB-05 合格，合格率为 1 ÷ 5 = 20%。首测同为 20%，具体合格题已改变。题库自检和题目质量评分使用不同分母。
3. **回放。** 7 个非流式请求冻结后使用流式副本。AgentX 与时序回放分别成功 7/7，未合并作答和回放的请求量。AgentX 使用本地合成分词器加载原始请求体，计数取服务端用量。交付耗时包含排队，记录中的 TTFT 为回放数据。
4. **恢复。** 已核对原启动参数一致、模型就绪、工作进程正常。临时远端目录已清除，未更改 BookBridge 源码。真实请求、原始模型输出和运维信息保存在本机 `.runs/integration/`，不进入 Git 和下载包。旧实验文档中的 `.runs/` 或同级项目链接只适用于原工作区。

## 回归方式

执行离线测试时用新目录。完整测试另需安装固定版本的 AgentX 及[仓内 BookBridge 的独立环境](../agents/bookbridge-agent/README.md#安装)。此前版本曾在 320 至 1320 像素的八种宽度和两种无脚本配置下检查部署页。下列历史结果不覆盖仓内路径切换。

```sh
python3 -SB -m taskforge doctor
python3 -SB -m taskforge demo --out .runs/isolated-demo
python3 -SB -m unittest discover -s tests -v
AX_ENGINE_TEST=1 AX_BOOKBRIDGE_TEST=1 HF_HUB_OFFLINE=1 .venv/bin/python -B -m unittest discover -s tests -v
```

完整环境已通过 [63 项测试](verification/full-integration.log)。对提交 `7c3e162` 导出的[干净副本](verification/clean-install.log)禁用 site-packages 后，59 项通过、4 项跳过。跳过的 1 项需要 AgentX，3 项需要同级 BookBridge。离线演示交付 5/5、请求 7 次，关键文档相对链接可解析。对五题复测、单题接入与演示三份 HTML 在 320、390、768、1280 像素宽度离线检查了跳转、展开与横向溢出。测试结果用于检查工程流程。三种真实云端 CLI、联网检索、标准题保密评测、英日语人工复核与其他系统平台不在本次通过范围内。
