# Claude Code

本项目的共同工作约定见 [AGENTS.md](AGENTS.md)。处理题库生成、抽题、试测或复核时，请读取 [.agents/skills/gaac-evaluate/SKILL.md](.agents/skills/gaac-evaluate/SKILL.md)。当前会话可以直接生成答卷，无需再次启动 Claude。

按[会话启动](README.md#会话启动)使用仓库根路径。当前 Claude Code 会话沿用客户端认证。仅在用户明确选择 Anthropic API 直连时使用 `--api anthropic` 与 `GAAC_AUTHOR_ANTHROPIC_KEY`。不要请求用户粘贴密钥。
