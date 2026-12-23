# 本地开发验证记录

[项目入口](../README.md) · v0.1 L0 · 2026-12-17 · 未人工签核

环境为 macOS arm64、Python 3.13.3、AgentX Harness 1.0.14。未访问被测 GPU 服务。使用本地生成的词表、合成题目、回环 HTTP 和可信进程。测试过程没有拉取题库、模型权重、外部分词器或轨迹发布件。没有正式质量基线或可以外推的性能数据。

| 检查 | 实际结果与证据 |
|---|---|
| 同步代码 | git fetch 更新远端引用，远端 HEAD 与 main 均为 5c5f52021e5f6a2f23f5f62f862228ed8b396c72。保留原预览工作树。python3 -m axplus verify 核对 16 个文件 |
| 开发测试 | 运行 README 中带 AX_ENGINE_TEST=1 的 unittest 命令，19 项通过，含真实 CLI 两轮回放。见 [原始输出](verification/unittest.log) |
| 真实引擎与模拟业务连通 | 运行 tools/offline_demo.py。每类 1 道合成题，1 轮，模型回放根并发 1，带压作答背景并发 2。统一 Trace 和本轮 Trace 各 3 条，实际 AgentX 两次导出各 3 条。在此缩小配置下执行 18 个动作，15 项有合成观测值，证据就绪标记为 false |
| 数据 skill | quick_validate.py 通过。默认计划无网络调用，模拟字节流覆盖大小及哈希校验、错误时不覆盖。下载地址来自上游清单，未实际下载验证 |
| 未验证 | 真实提交、独立计费、GPU 租约和缓存配置、显存竞争、生产检索、现场故障、真实规划模型的策略质量、全并发矩阵、正式人工判分及授权隔离 |

本地原始记录在忽略版本控制的 .runs 中。查看 [合成作答质量](../.runs/synthetic-zxq7o2nv/run/quality-report.json)、[合成性能](../.runs/synthetic-zxq7o2nv/run/performance-report.json)、[复核摘要](../.runs/synthetic-zxq7o2nv/run/review.json) 和 [工具事件](../.runs/synthetic-zxq7o2nv/run/events.jsonl)。真实引擎输出分别在 [本次作答](../.runs/synthetic-zxq7o2nv/run/agentx-freeze-1/evidence/aiperf/profile_export.jsonl) 和 [统一输入](../.runs/synthetic-zxq7o2nv/run/agentx-reference-1/evidence/aiperf/profile_export.jsonl)。命令行是真实程序，推理、题目、检查点、计量回执、规划响应和评分均为合成。每次重新演示生成独立目录。

## 开发中发现并处理的问题

- 初次合成测试缺少缓存实验父目录和统一输入。修复目录创建，并为统一对照独立生成基准记录。
- 上游审计文本读取未及时关闭文件，触发 ResourceWarning。提取脚本保留原始哈希并对本地副本修正。
- 真实 CLI 初次回放时，模拟 SSE 缺少 object 字段，AgentX 判两条失败。完善模拟服务的标准分块类型后通过。
- 连续回放相同输入时，AgentX 1.0.14 的 mmap 数据集缓存命中导致 Worker 缺少 _conversation_cache，第二次未发出请求。详见[失败导出](../.runs/synthetic-qh3e_ku8/run/agentx-reference-1/evidence/aiperf/profile_export.jsonl)。现已仅为子进程设置 AIPERF_DATASET_MMAP_CACHE_ENABLED=false，保留推理端 KV 开关。重跑两路回放通过。
