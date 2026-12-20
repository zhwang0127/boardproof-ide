# BoardProof IDE

面向 MCU 板级开发的 AI 原生 IDE 原型。第一个可复验场景是 Rev.B 传感器在对端掉线重连后停止上报。VS Code 工作台和 DeepSeek Harness 的 MCP 工具共用一个本地台架服务。

## 工程内核与验收范围

[工程内核](packages/project-core/boardproof_core) 负责读取工程、准备实验、校验候选条件、查询结果和离线复核。VS Code 通过 CLI 调用，与 MCP 共用 `ProjectCore`。台架服务独立持有 SQLite、采集与动作日志，受理时会重新核对本机固定的基线记录。插件只提供排障提示和工具界面。[架构提案与迁移顺序](docs/architecture.md)

当前执行器仅运行 JSON 场景模型。单轮 `PASS` 表示模拟通道按时收到了挑战值，`VERIFIED` 表示记录可按其原始规则重算。两者都不证明固件已经修复，复核摘要中的 `fix_status` 为 `NOT_ASSESSED`。Keil 构建独立产生 `keil_elf_bin` 制品，构建编号只标识一次构建，`runtime_build_id` 在未取得运行时身份时为空。

从旧版升级时，在项目虚拟环境中重新执行 `python -m pip install -e .`，再重启已运行的 Daemon 与 MCP 进程。新请求使用 `sensor-reconnect/v2`，旧 v1 证据仍可导出和复核。升级后请用新幂等键重新采集基线。已运行过的键仍指向旧请求。

## 五分钟复现实验

需要 Python 3.11+。在仓库根目录创建并激活虚拟环境，再安装项目。

```sh
python -m venv .venv
# Windows PowerShell
.\.venv\Scripts\Activate.ps1
# macOS / Linux
# source .venv/bin/activate
python -m pip install -e .
boardproof demo --project examples/rev-b
```

命令启动临时 gRPC 台架，先复现旧版本故障，再引用该轮的事件验证候选修复。输出中两个实验各有独立的 `run_id`、挑战序列、制品摘要、通道计数和事件时间线。示例的预期结果如下。

| 实验 | 判定 | 依据 |
| --- | --- | --- |
| 旧固件 | `FIRMWARE_FAIL` | 对端就绪后经过 8,000 ms 虚拟时间，独立上报通道仍缺少挑战序列 |
| 候选修复 | `PASS` | `report_out` 在期限内按序返回本轮的三个挑战值 |
| 仅在辅助串口回放相同值 | `FIRMWARE_FAIL` | 事件来自 `aux_debug`，未满足上报出口的判定条件 |

所有结果标记为 `domain: simulation`。台架使用独立身份文件、虚拟时钟和可注入故障的传感器模型。v2 请求和结果带有 `execution: scenario_model` 与 `artifact_kind: simulation_json`，使用 `symbols_sha256` 和 `model_sha256` 固定两份 JSON。若缺失文件、制品种类不兼容或两份模型的构建 ID 不匹配，台架会在受理前拒绝。示例 SVD 中的 `SIM_SENSOR` 是教学寄存器。实板固件、时序、寄存器地址须由实际工程和芯片资料验证。

## 导出与离线复核

要保留一次演示的完整实验记录，在运行时指定证据文件。下面的第二条命令可在 Daemon 退出后、或在另一台安装了 BoardProof 的机器上执行。

```sh
boardproof demo --project examples/rev-b --evidence-out reconnect.boardproof.json
boardproof verify-evidence reconnect.boardproof.json
```

复核会列出候选实验和它引用的失败实验。对于正常完成的记录，工具校验固定的模拟制品、Manifest、提交请求、台架身份、启动挑战与动作日志，再根据原始通道事件和时间窗重算判定。一次演示预期得到整体 `VERIFIED`，其中旧版的判定为 `FIRMWARE_FAIL`，候选为 `PASS`。可加 `--expect-sha256 DIGEST` 与另行保存的导出摘要核对。文件内的摘要用于检查内容一致性，来源认证需要独立的可信摘要。

新导出包采用 `boardproof.simulation-evidence/v2`，重算时核对稳定的 `reason_code`。历史 v1 包使用原始规则，验证结果会显示适用版本。旧版 Daemon 保存在 SQLite 中的实验仍可导出。缺少原始请求或因进程中断而无法重算的记录会得到 `PARTIAL`，具体原因在 `gaps` 中。记录内容或摘要不一致时，命令以非零状态退出。未导出的临时演示数据库在退出时会删除。

VS Code 命令面板提供 **BoardProof: 导出实验证据** 和 **BoardProof: 离线复核实验证据**。也可以在资源管理器中右键 `*.boardproof.json` 打开复核结果。

## 持久化运行与证据回查

在第一个终端启动服务。状态保存在示例工程的 `.boardproof/` 下，也可用 `--state` 指定目录。

```sh
boardproof serve --project examples/rev-b
```

在同一虚拟环境的另一个终端运行以下命令。将 `BASELINE_RUN_ID` 替换为第一轮输出的 ID。

```sh
boardproof health --project examples/rev-b
boardproof run --project examples/rev-b --build baseline --key first-observation
boardproof run --project examples/rev-b --build candidate --evidence BASELINE_RUN_ID --key verify-fix
boardproof run --project examples/rev-b --build candidate --evidence BASELINE_RUN_ID --fault aux_replay --key negative-control
boardproof result BASELINE_RUN_ID --project examples/rev-b
boardproof export-run CANDIDATE_RUN_ID --project examples/rev-b --output candidate.boardproof.json
```

相同幂等键与相同请求返回原实验。服务在受理时计算请求摘要，在同一 SQLite 事务中固定制品与新鲜挑战。CLI 的 `--evidence` 使用示例场景的预设预测。MCP 调用方在 `prepare_scenario` 中提供完整的 [gate 对象](schemas/scenario.schema.json)。

- 候选必须引用同一工程版本的 v2 基线。基线须在无故障注入下确认运行身份、记录 `rig.peer_ready`、持续观测健康的 `report_out` 至 8,000 ms 窗口结束，并得到 `RECONNECT_TIMEOUT`。
- 引用的事件 ID 必须包含 `peer_ready`，时间范围需覆盖整个重连窗口。只有启动复位、缺少快照、窗口过短或引用失败的候选实验均会被拒绝。
- 每个假设包含 `hypothesis`、`expected` 与 `condition`。例如两个预测分别给出 `{"observable":"report_link_lost","equals":false}` 和 `{"observable":"report_link_lost","equals":true}`。也可对窗口中是否出现样本 `report_sample_seen` 做相反预测。`prediction_checks` 列出基线观测与各预测的符合情况。

运行 `python docs/experiments/reconnect_gate.py` 可对比正常重连失败与启动复位的受理结果。

模拟副作用依次持久化为 `INTENT_RECORDED → EXECUTING → CONFIRMED`。如果进程在 `EXECUTING` 阶段被强制终止，下次启动会保留原记录并将台架置为 `UNKNOWN_PAUSED`。需要继续演示时可用新的空 `--state` 目录建立独立的模拟台架。原目录保留供取证。

## VS Code 与 Keil

在安装了 Keil MDK 和 Arm Compiler 6 的 Windows 上，可以直接从仓库根目录构建 Rev.B 示例。构建会按 Manifest 选择 µVision 的目标，调用原生编译、链接和镜像导出工具。

```powershell
$build = boardproof build --project examples/rev-b | ConvertFrom-Json
$build.regions | Format-Table name, kind, used_bytes, capacity_bytes
Get-Content -LiteralPath $build.receipt
```

每次构建在工程的 `.boardproof/builds/<build_id>/` 下生成 `firmware.elf`、`firmware.bin`、`firmware.map` 和 `build.log`。程序核对 ELF 中各加载段与 BIN 的内容后，写入带 SHA-256 的 `build.json`。区域预算来自本次链接映射，记录中包含对应行号。示例在复位后调用传感器断开和恢复处理函数，结果写入可调试变量 `reconnect_observed`。编译和链接可在未连接板卡时执行。

本机工具链通过 `UV4.exe` 所在路径或 Windows 注册表发现，也可用 `--keil-root` 指定包含 `UV4` 和 `ARM` 的安装目录。当前构建入口支持 Arm Compiler 6 的可执行目标、单个原始 BIN，要求所选 Keil 目标的器件名与 Manifest 一致。构建使用原工程目录下的临时项目副本，将对象和列表输出定向到本轮目录；工程自定义的构建步骤也会随 µVision 执行。[µVision 命令行参考](https://www.keil.com/support/man/docs/uv4cl/uv4cl_commandline.htm)

1. 执行 `boardproof import-keil --project examples/rev-b`，生成工程根目录的 `compile_commands.json`。入口和目标名取自 Manifest。导入器读取 STM32F4 目标、文件组、宏、头文件路径，以及工程中存在的优化、scatter 和 Flash 驱动字段。语义索引支持 armclang 和 Arm GCC，对于有局部选项的文件会返回待核对项。
2. 在 `packages/ide-extension` 执行 `pnpm install --frozen-lockfile` 与 `pnpm run compile`。开发环境使用 Node.js 24 和 pnpm 11。
3. 用 VS Code 打开本仓库，按 F5 启动 **BoardProof · Rev.B**。在扩展开发窗口的用户设置中将 `boardproof.python` 指向第一个步骤使用的虚拟环境解释器。保持上节的 Daemon 运行。
4. 在命令面板选择 **BoardProof: 构建 Keil 固件** 可查看内存区域、产物摘要，并打开日志、映射或构建记录。该命令独立于 Daemon。台架命令用于提交模拟重连实验并查看事件时间线。

## DeepSeek Harness 与资料查询

`boardproof mcp --project examples/rev-b` 通过 stdio 提供 MCP 服务。它和工作台一样连接本机 `127.0.0.1:43171` 的 Daemon。把示例配置中的工程路径和可执行文件改为本机绝对路径，再加入 Harness 的 MCP 客户端配置。[配置示例](packages/harness-plugins/deepseek-client.yaml) · [DeepSeek Harness 客户端文档](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/mcp/mcp-client/README.md)

| 工具 | 功能 |
| --- | --- |
| `project_context` | 组合嵌入式工程规则、实时工程与台架信息、按症状选择的排查剧本 |
| `query_register_svd` | 校验资料摘要，返回显式寄存器地址、读副作用、来源、版本、缺项与冲突 |
| `inspect_rig_health` | 查看板卡版本、序列号、设备标识与占用状态 |
| `prepare_scenario` / `submit_scenario` | 计算本地制品摘要、校验门禁并提交实验 |
| `get_run_result` | 返回阶段、事件及独立的 verdict、evidence_status 和 rig_disposition |
| `verify_run_evidence` | 读取已完成实验及其引用，回传复核摘要、各轮判定与缺口 |

```sh
boardproof svd --project examples/rev-b SIM_SENSOR STATUS
boardproof stack path/to/compiler-output.su
```

栈报告分开列出函数栈帧、运行时最低剩余栈和静态可证上界。只有单个编译器 `.su` 文件时，上界保持 `null`，并列出调用图、中断嵌套和动态栈缺口。

## 验证与实现范围

```sh
python -m unittest discover -s tests/hil-acceptance -v
python -m unittest discover -s tests/firmware-build -v
```

测试覆盖规格书六种注入场景，包括基线与候选、两类通道断开、子进程强杀后的零重放，以及辅助串口回放的负向对照。另有身份冲突、并发幂等、窗口超时、门禁引用、Keil 导入、SVD 来源、栈缺口和官方 MCP 客户端集成测试。[测试代码](tests/hil-acceptance/test_reconnect.py)

| 层 | 已实现 | 后续里程碑 |
| --- | --- | --- |
| 工作台 | TypeScript 扩展、Keil 导入与 AC6 编译链接、产物回查、台架状态和事件视图 | 实板下载、调试桥接、PCB 高亮与人工回执 |
| AI 编排 | Harness MCP 客户端配置、工具服务、分层上下文和事件级门禁 | 真实模型会话验收、诊断构建 Diff、HITL 挂起和恢复 |
| 工程资料 | Manifest、SVD 查询、armlink 内存区域和 GCC 函数栈帧报告 | KiCad 网络与坐标索引、手册/勘误检索和调用图 |
| 工程内核 | 共享实验用例、制品类型校验、按版本重算、结构化预测 | 固定源文件与头文件、按构建记录选择镜像、持久化调查任务 |
| 台架 | 回环 gRPC、模拟设备、崩溃恢复、可离线复核的实验证据与三维判定 | ST-Link/UART/电源适配、流式采集、取证冻结和六轮实板 HIL |

[示例工程](examples/rev-b) · [数据契约](schemas) · [工作台](packages/ide-extension) · [台架服务](packages/hardware-daemon) · [资料引擎](packages/knowledge-engine)
