# 测试环境接入约定

[项目入口](../README.md) · 开发版 v0.1

以 [development.json](../config/development.json) 为底稿。运行目录为项目根。配置中命令是 argv 数组，不经 shell。评审工具从标准输入读一个 JSON 对象，只向标准输出写一个 JSON 对象。相对路径按项目根解析，被测程序工作目录例外。生产接入建议用绝对路径。只使用受信任的本地配置。正式题库不得提供可执行命令。

## 默认翻译被测程序

TaskForge、单题配置和实验室翻译场景共用 [BookBridge 路径配置](../tools/bookbridge/target.py)，默认目录为 [`agents/bookbridge-agent/`](../agents/bookbridge-agent/README.md)。可用 `--bb` 指向另一个可信版本。被测程序、解释器和原生样例都从所选目录取，另行指定的 TaskForge 题库由 `--bank` 选择。运行前检查生成配置的 `agent` 和 `tasks` 路径。目录迁移后需要新配置。

标准作答经 [adapter.py](../tools/bookbridge/adapter.py) 将公开题面和输出目录传给 [run_task](../agents/bookbridge-agent/run_task)。被测端使用独立 `.venv/bin/python`，通过测试网关调用模型，每题在临时数据库中处理。评审侧独立读取评分表，出题凭据与参考译文无需传入被测进程。进程分离不能保证同一用户下的文件系统隔离。

## 3090 联调扩展

[最新实验记录](LAB-3090-20261218.md) 中的 [场景启动器](../tools/lab/run.py) 生成供 Harness 规划的本地配置，支持 mixed、translation、faults、recovery、kv、combined、pressure、replay 和 cache。独立启动器只连接事先准备的本机服务，不负责重启模型。示例命令请在已配置的测试主机上、项目根目录使用。

```sh
python3 -Bu -m tools.lab.run mixed --lab "$LAB" --name mixed_new
python3 -Bu -m tools.lab.run recovery --lab "$LAB" --name recovery_new
python3 -Bu -m tools.lab.run pressure --lab "$LAB" --baseline "$BASELINE" --name pressure_new
```

LAB 为测试专用目录。基线 BASELINE 指向包含 answer/result.json 和原始网关文件的运行目录。每组用新名称。示例环境的推理地址为本机 18080 端口，服务名 gaac-qwen3-4b。LAB 内应有以下实测资源。

- service.json 记录 state 为 ready、mode 为 on 和推理服务组长 pid，original.json 的 command 数组第 5 项指向已有 tokenizer。需 vLLM 的本机 metrics、分块用量和缓存用量，进程关联使用 Linux 进程组与 nvidia-smi。缓存测试另需受信任的 switch.py 控制器。
- `translation`、`faults`、`recovery` 使用仓内 BookBridge 或 `--bb` 指向工程的独立环境运行[持久化适配入口](../tools/bookbridge/durable.py)。这三个场景的恢复行为与标准 `run_task` 分开记录。旧实验的 `LAB/bb` 目录不再自动选用。LAB 下 `.venv/bin/aiperf` 为 AgentX 入口，`office/bin/python` 仅用于合成的三类作品，需要[办公依赖](../tools/lab/requirements.txt)。
- [自适应配置](../tools/lab/adaptive.json) 只用于准备好的短时实验。额外压测前核实有效上下文、缓存块数、温度和当前活跃任务。kv_words 和 load_words 是提示中重复词数，模型实际 Token 数由服务计量。校准逐路递增，达到资源目标或并发上限就停止增压。自适应压力模式不将未观测到过载的恢复值计作零。length_buckets 是升序的输入 Token 档位上界，缺失用量归为 unknown。
- 配置 delivery_signal 为 true 后，作答进程需要在全部文件原子落盘后创建 GAAC_READY 指定的文件。检查点钩子 checkpoint_verifier 在进程组停止后、重启前采集只读状态。恢复验证的 state_verifier 同时得到 before 和当前文件。独立试验库中的提交台账仅适用于可信练习环境。

### 费用与租约导入

accounting 可用原有命令或 [文件适配器](../axplus/resources.py)。文件模式示例为 `{"bills":"/path/paid.json","leases":"/path/leases.json","scenario_cny_per_gpu_hour":1}`。实际填写到 accounting 的值中。缺一侧不会抛弃另一侧的有效凭证。单价选项只用于灵敏度分析。以下为模拟输入，正式来源由计量方核验。

```json
{"kind":"paid","currency":"CNY","source":"example","verified":true,
 "lines":[{"id":"receipt-1","trial":"t1","category":"gpu","amount":8},
          {"id":"receipt-2","trial":"t2","category":"tool","amount":2}]}
```

相同题目两次尝试若只接受一次，则 A03 为 (8 + 2) ÷ 1 = 10 元/任务。所有应计尝试都要有明细，免费也要明确写零。交易号须唯一且已归属。无法核验时将 verified 保持为 false。

```json
{"source":"example","verified":true,"trials":["t1","t2"],"window":[1000,2800],
 "leases":[{"gpu":"gpu-0","lease_id":"lease-1","start":1000,"end":2800,"share":1}]}
```

时间为 Unix 秒。若这两个试次来自不同应用，并且在分配窗口内完成且均合格，则 AG-3 为 2 ÷ (1 × 1800 ÷ 3600) = 4 任务/卡时。按卡核对起止和份额，重复相同租约仅计一次。gpu_observer 记录本机服务与 GPU 的对应关系、边界计数及卡时情景值，生成的 allocation.json 默认未核定分配，不能代替经计量方验证的租约。

## 作答与任务

BookBridge 练习题可参考 [3090 记录](BOOKBRIDGE-3090-20261218.md) 与 [适配器](../tools/bookbridge/adapter.py)。将 agent 设为用 Python 执行适配器的绝对路径，依次传 run、BookBridge 根目录和其 Python 解释器。graders 中 deep-research 传 judge，state_verifier 传 state。仅限可信的单一 Markdown 翻译练习题。控制器将 schema、task_set、version 和 needs_search 随公开题面传递，评分规则单独保留。中断试验单独切换到 [只读观察器](../tools/bookbridge/observe.py) 的 run 和 state。重新翻译已确认片段可证明未保留进度，缺少证据时状态取空。

默认仅冻结单路流式请求。对非流式 Chat Completions，可显式设置 streaming_copy 为 true。原始请求保存不变，在回放副本中启用 stream、include_usage 和 continuous_usage_stats，分别记录 source_hash 与 replay_hash。服务须支持相应参数。首块时间和每 Token 时间仅属于该流式回放。probe_template 可为合成状态探针设置 chat_template_kwargs，例如禁用思考模式。

agent 填入被测程序命令，tasks 填若干独立任务文件的路径。upstream 填不含 /v1 的服务根地址，model 须与 Trace 中的模型名相同。tools 是工具名到服务根地址的映射，search 可填检索服务地址。模型密钥读 GAAC_UPSTREAM_KEY，检索密钥读 GAAC_SEARCH_KEY，工具密钥读 GAAC_TOOL_KEY_ 加大写工具名，非字母数字改为下划线。不要把密钥写进题目或请求体。

每题最小示例，下列题面和检查项均为本地示例。

```json
{
  "track": "finance",
  "task_id": "finance-demo",
  "time_limit_s": 300,
  "prompt": "根据题面给出的 40 和 2，在第一张表的 B2 写出求和公式和结果，提交说明。",
  "deliverables": [{"path":"analysis.xlsx"},{"path":"report.md","min_bytes":20}],
  "grading": {
    "kind": "objective",
    "pass_score": 60,
    "checks": [
      {"id":"answer","file":"analysis.xlsx","type":"numeric_cell","sheet":1,"cell":"B2","value":42,"tolerance":0.001,"weight":2},
      {"id":"formula","file":"analysis.xlsx","type":"formula","sheet":1,"cell":"B2","pattern":".+","required":true},
      {"id":"report","file":"report.md","type":"fact","value":"42"}
    ]
  }
}
```

track 支持 ppt、finance、deep-research。交付分别要求 .pptx、.xlsx 与 .md、.md。可在 inputs 中提供工作区相对文件名到本地来源文件路径的映射。每轮同批任务一起发题，task_slots 控制并行度，排队占用时限。作答程序在 out 目录写文件，退出码 0 作为完成信号，完整交付通过后以进程完成时刻近似文件可取时刻。原生文件、实际可取性和独立计量由赛务再次核实。

| 作答程序读取的变量 | 语义 |
|---|---|
| GAAC_TASK_PATH、GAAC_OUTPUT_DIR | 公开题面 JSON 路径、作品目录。参考评分表不写入公开题面 |
| GAAC_TASK_ID、GAAC_TRACK、GAAC_TRIAL_ID | 任务、赛道、本次尝试。续跑沿用同一标识 |
| OPENAI_BASE_URL、OPENAI_MODEL、OPENAI_API_KEY | 计量网关的试次专用地址、模型和占位密钥 |
| GAAC_TOOL_URL、GAAC_SEARCH_URL | 在工具地址后加 /工具名/路径，检索调用按 gaac-data 网关协议 |
| GAAC_CHECKPOINT、GAAC_RESUME、GAAC_DEADLINE | 已确认步骤写入检查点。续跑时 GAAC_RESUME 为 1。截止时间为 Unix 秒 |

测试中断时向 GAAC_CHECKPOINT 原子写入形如 `{"confirmed":["operation-1"]}` 的凭证列表。控制器在进程仍运行时终止该进程组，并在原目录启动同一命令。工具超时通过第一个工具请求的延迟 504 模拟，上下文超限通过第一个模型请求的 400 模拟。现场使用前核验工具确实能触发、确认点确实位于有进度可保存的阶段。

## 质量和独立工具

objective 支持 numeric_cell、formula、slide_text、fact、citation 及部件数量检查。公式使用不含等号的表达式正则，numeric_cell 读取缓存值。slide_text 需要 slide、value。citation 检查同一行的 fact 和精确 url。数量检查 charts、parts、formulas、editable_shapes、links 使用 minimum。检查项默认权重 1，百分制按通过权重除以总权重计算。示例三项权重 2、1、1，前两项通过得 75 分。必过项失败时不能合格。也能使用 gaac-data 的 rubric 文本检查。内置客观检查不能证明编辑联动、改值重算、引文支撑或专家质量。需要独立验证才能确认任务被接受。

| 配置键 | 标准输入主要字段 | 期望输出 |
|---|---|---|
| graders 下的赛道名 | trial、含参考材料位置及评分表的 task、out、native | quality_score 为 0 至 100，quality_pass、native_pass 为布尔值，criteria 列出逐项证据。外接判分优先，PPT 须独立判定 |
| accounting | trials 包含试次、发题、交付、预算和目录 | verified 为 true，bills 将 trial 映射到应计实付元，leases 为 gpu、lease_id、start、end、share 的对象数组。时间为秒，分配比例在 (0,1]，同卡同租约须唯一 |
| cache_control | mode 为 off、on、restore，upstream。开关阶段另给 model、concurrency、workload 摘要 | 开关阶段返回 effective、cleared、warmed、hardware、version、config_excluding_cache。恢复阶段返回 restored。由环境适配器保存原配置、确认开关生效、清理预热和恢复 |
| pressure_verifier | path、scenario | 依据独立显存或引擎记录返回 memory_competition 布尔值和证据引用。缺失时竞争档保留观测但不出正式数值 |
| state_verifier | trial、folder、fault、events、checkpoint、resumed、process 等 | 独立核实 state_ok，writes 按实际顺序列出每次外部写的操作键，必须保留重复值。中断另给 retained 已保留提交键列表 |

上表中命令仅受本机操作者管理。须由现场提供真实计量与控制适配器。样例测试替身不具备这些权限，禁止用来签核。若切换过缓存却未确认恢复，请先检查 cache/evidence/restore.json 和引擎实际配置。

## 回放与规划

- frozen_traces 是对象列表，每项含 folder 和 trial，指向带 gateway/ 的作答目录与会话名。可从基准运行的 answer/result.json 读取 trials。对迁入的上游归档，按相同布局提供 gateway/requests.jsonl、gateway/capture/会话名.jsonl 和可用的 gateway/bodies/请求号.json。保留原始记录，按任务分组。公开的匿名长度轨迹不能直接作为该输入。
- 仅回放单路流式 POST /v1/chat/completions。保留 messages、tools 等原始请求参数，网关可补 include_usage。分块提供累计 usage.completion_tokens 或逐块 token_ids、logprobs。首块已含若干 Token 时按实际扣除。仅末尾上报 usage 时 TPOT 待核。
- aiperf 指向 agentx-harness 发行包中的入口，tokenizer 必须是本地目录。每个根会话一份 JSONL，每行是完整消息历史。流式测量点在本机转发客户端到被测服务之间。原生引擎统计单独保留。timed 使用真实等待间隔和重叠时间推断先后关系，无法从缺失的显式依赖还原任意因果关系。两种回放都不会再写外部工具。
- concurrency 是根会话档位。会话不足时循环选取到该档数量，此时重复前缀可能提高缓存命中。横向比较须使用足量互异输入。时限为开发示例，slo 同时约束首响和完整耗时。resilience 的窗口按单调时钟左闭右开，min_bg 是背景实发下限，max_inflight 是前景客户端线程数。竞争和恢复须分开验证。
- 可选 planner 配置如 `{"url":"http://127.0.0.1:8000/v1/chat/completions","model":"planner-model"}`，密钥从 AX_PLANNER_KEY 读取。控制器只传目标、就绪工具、已测和缺失编号。实际题面、答案和 Trace 不传给规划模型。工具参数由本地控制，禁止生成任意命令。
- mode 可设 practice、acceptance、formal。后两者要求全量目标、三类均有接受记录、15 项可计算、无未完成工具。formal 另检查每类至少两道不同题作为“多题”的开发检查。正式样本量、质量阈值和评分权重待赛务核定。工程检查不构成参赛资格或签核。
