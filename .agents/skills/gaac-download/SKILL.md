---
name: gaac-download
description: 为 gaac-agentX-plus 规划 GAAC、AgentX、KV 和开环压测数据的本地下载，按需核验已下载文件。仅在用户明确要求实际下载时抓取指定发布件。
---

从本文件所在目录运行。先用 `python3 scripts/datasets.py` 查看 ID、下载地址、许可、大小与 SHA-256。精确清单见 [sources.json](references/sources.json)，来源为 gaac-org/gaac-data 的 5c5f520 版 data/releases.json，链接可用性待联网实取时核对。

- AgentX 负载用 agentx-256k 或 agentx-full。GAAC 自录画像用 own256k、ownfull、fin_v2、subagent。长停顿与缓存研究可用 gaac-v11-lmcache。开环到达可用两个 bailian 数据集。
- 这些发布件是轨迹或请求流。仅含长度和前缀的行不能当作完整原文回放，也不能代替原生作品、评分表、模型或 tokenizer。正式题库和参考作品须由赛务提供，勿推测地址。
- 仅作准备时运行 `python3 scripts/datasets.py agentx-256k --dest ../../../datasets`，默认离线且不创建目录。此处路径按项目布局计算。
- 用户明确授权实际下载指定 ID 后，核对许可和空间，仅对该 ID 加 `--fetch`。不覆盖已有不同内容，不自动解压、运行或转发。使用 `--verify` 复核本地字节数和哈希。
- 遇到 404、权限问题、哈希或大小不符时报告 ID 和错误，保留原文件，先核对维护方的新清单。不得静默换源或放宽校验。
