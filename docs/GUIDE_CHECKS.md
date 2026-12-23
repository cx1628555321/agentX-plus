# 架构与部署指南验证记录

[现行图解](architecture.html) · [项目入口](../README.md) · 2026-12-18 · v0.1 · L0 工程记录，未人工签核

面向首次接入和运行评测的工程人员。部署人员从项目根验证本机依赖、计划和合成演示，评测人员核对作品、原始请求、分母与计量凭证。能打开报告、目标工具无未完成项是流程检查条件。正式阈值、签核与正式样本量待定。

## 版本与可复算入口

**仓内接入更新**　2026-12-18，源码摘要 `d8ca3f684291`。通过 `python3 -B -m tools.guide.build` 生成 SVG 和 HTML，使用离线 Chromium 打印 PDF。首次打印时安装和运行说明分成两页，调整打印布局后 PDFKit 读取到 9 页非空内容，已查看第 5 页部署图和第 7 页完整接入步骤。未运行被测 Agent、回归用例或线上模型。

- 本机为 macOS 14.5 arm64，Python 3.13.3，agentx-harness 1.0.14。BookBridge 取同级项目 637af0f1ae7a。gaac-data 模块核对 [lock.json](../vendor/lock.json) 的 5c5f52021e5f6a2f23f5f62f862228ed8b396c72，16 个文件一致。
- 原始图解和上一次集成的摘要分别为 `4f838920e4f4`、`4e096e6e5d91`。本次引入[仓内 BookBridge](../agents/bookbridge-agent/README.md)，摘要增加被测路径、入口和任务解析模块，见 [build.py](../tools/guide/build.py) 的 files 函数。图形源为 [diagrams.py](../tools/guide/diagrams.py)，正文、交互和样式保存在同目录。目标依赖由 [plan 函数](../axplus/agent.py) 展开。
- 下列命令可在本项目根目录重建和检查。浏览器检查需要将 `BROWSER_PYTHON` 指向配好 Playwright 和 Chromium 的独立解释器，普通读者无需安装。重新生成后核对图文与现行实现再替换打印版。报告、页面内索引和证据链接依赖项目目录，图形、正文和计划数据已嵌入 HTML。

```sh
.venv/bin/python -B -m axplus verify
.venv/bin/python -B -m tools.guide.build
HF_HUB_OFFLINE=1 .venv/bin/python -B tools/offline_demo.py
AX_ENGINE_TEST=1 AX_BOOKBRIDGE_TEST=1 HF_HUB_OFFLINE=1 .venv/bin/python -B -m unittest discover -s tests -v
"$BROWSER_PYTHON" -B tests/guide_browser.py .runs/guide-check
cp .runs/guide-check/print.pdf docs/architecture.pdf
```

## 历史检查

以下为仓内引入 BookBridge 前的记录。本次只重建文档，未重跑模拟或真实模型测试。

| 范围 | 结果和证据 |
|---|---|
| 生成与回归 | [44 项测试通过](../.runs/guide-check/tests.log)。包括 SVG 解析、生成结果一致性、相对链接与锚点、19 个目标在两类配置下的依赖、生成器拒绝覆盖已有文件以及回放。 |
| 合成演示 | [演示日志](../.runs/guide-check/demo.log)与[复核摘要](../.runs/synthetic-lrzgb204/run/review.json)记录一轮三类各一题、3 个作答槽、根会话 1、质量背景并发 2、探针会话 2。实际调用 AgentX CLI，模型与评分等均为替身。18 个工具完成，15 项有模拟值，gaps 为空，evidence_ready 为 false。 |
| BookBridge 接入 | [两项配置与接入检查](../.runs/guide-check/bookbridge.log)。实际执行原版 run_task，用本机模拟模型分别运行 quality 与 timed-freeze-1，各一次、单题单槽。检查题目被接受、指标集合与计划一致且输出 HTML。初次模拟服务未提供 cached_tokens，出现[规则满分但计量未通过](../.runs/guide-check/trial-diagnosis/answer/evidence/trial-0000-0/quality.json)。修正模拟响应后重跑，保留真实服务缺数时的原判定。 |
| 离线浏览 | [Chromium 记录](../.runs/guide-check/browser.log)覆盖 320、390、540、700、768、861、1024、1320 像素，检查页面宽度、跳转、原图缩放、SVG 下载、计划切换、复制按钮或手动选择回退。320 和 1320 像素另测关闭脚本。初版检查使用了被页面策略禁止的动态求值，改用元素断言，保留[失败日志](../.runs/guide-check/browser-initial.log)。 |
| 打印 | [PDFKit 检查](../.runs/guide-check/pdf-verify.log)核对 9 页非空、第 6 和 7 页含展开的命令、第 8 页有 15 个指标编号。部分含中文行的 PDFKit 文本提取顺序反转，复核时按正反两个方向检索，另用页面预览核对编号。 |

## 使用边界

本轮未重启或压测 3090，未下载正式题库。历史真实性能与未核计量项以[实验记录](LAB-3090-20261218.md)为准。当前 Mac 上已有软件环境，新机器从空环境安装、用户现场模型与鉴权、iOS / Android 真机和独立人工复核未验证。专用启动器的服务、GPU 权限和缓存控制需由现场人员核对。模拟测试仅验证接入路径，无法作出正式质量或性能结论。
