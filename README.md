# BoardProof IDE

面向 MCU 板级开发的 AI 原生 IDE 原型。第一个可复验场景是 Rev.B 传感器在对端掉线重连后停止上报。VS Code 工作台和 DeepSeek Harness 的 MCP 工具共用一个本地台架服务。

## 接入实板与板图

[硬件和 EDA 使用指南](docs/hardware-eda.md) 包含实例绑定、实板服务、烧录确认、复位、故障恢复和 PCB 查询。以下命令在仓库根目录执行。设备枚举无须打开工程或连接目标芯片。

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[arm,hardware]"
.\.venv\Scripts\boardproof devices
```

| 入口 | 功能 |
| --- | --- |
| `devices`、`identify` | 发现 ST-Link、串口，按探针序列号读取芯片身份 |
| `rig-serve`、`rig-status` | 启动独占的实板服务并检查绑定，默认只读 |
| `flash`、`reset`、`acknowledge` | 按构建编号烧录并回读，单独复位，人工核对不确定的动作 |
| `pcb` | 读取嘉立创 EDA、KiCad 板图，按网络、位号或焊盘追踪连接 |
| `drc` | 调用本机 kicad-cli 运行 PCB 规则检查 |

实板服务与模拟台架使用独立端口。仓库示例使用虚拟绑定，无法直接烧录。实板操作尚未在连接的开发板上验收。

## 工程内核与验收范围

[工程内核](packages/project-core/boardproof_core) 负责读取工程、准备实验、校验候选条件、查询结果和离线复核。VS Code 通过 CLI 调用，与 MCP 共用 `ProjectCore`。台架服务独立持有 SQLite、采集与动作日志，受理时会重新核对本机固定的基线记录。插件只提供排障提示和工具界面。[架构提案与迁移顺序](docs/architecture.md)

目前自动重连判定支持两种执行方式。复核摘要中的 `VERIFIED` 表示记录可以按相应规则重算。两种方式均未执行实板实验，`fix_status` 保持 `NOT_ASSESSED`。

| 命令 | 执行输入 | PASS 的含义 |
| --- | --- | --- |
| `boardproof demo` | JSON 场景模型 | 模拟上报通道在规定窗口内收到了本轮挑战序列 |
| `boardproof check-arm` | Keil 编译的 ARM BIN 与配套 ELF | 在 Cortex-M4 指令仿真中，示例复位程序运行至 WFI 并将重连后的订阅状态写为 1 |

从旧版升级时，在项目虚拟环境中重新执行 `python -m pip install -e .`，再重启已运行的 Daemon 与 MCP 进程。新请求使用 `sensor-reconnect/v2`，旧 v1 证据仍可导出和复核。升级后请用新幂等键重新采集基线。已运行过的键仍指向旧请求。

## 从 C 源码验证重连逻辑

在安装 Keil MDK 和 Arm Compiler 6 的 Windows 上，从仓库根目录运行。需要 Python 3.11+ 和项目虚拟环境，首次安装请先执行 `python -m venv .venv`。

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[arm]"
.\.venv\Scripts\boardproof check-arm --project examples/rev-b
```

也可以在 VS Code 命令面板选择 **BoardProof: 构建并验证 ARM 重连逻辑**。保存修改后运行。两个入口均不依赖台架服务，也不读取 `sim/`。

1. 工程内核固定 Rev.B 工程的清单、Keil 工程、源文件、本地头文件和 scatter 文件。µVision 从 `.boardproof/builds/<build_id>/inputs/` 中的副本构建，摘要与编译器版本写入 `build.json`。支持自包含的 STM32F407VGT6、RevB、armclang 示例，系统头文件和工具链本体未随快照归档。这个配置不接受外部 Pack、自定义构建步骤或项目外的显式输入路径。
2. 运行前检查快照、制品长度与摘要、ELF 加载段、复位向量、栈指针和观测变量。读取一次的 BIN 字节用于执行和存证。使用 Unicorn 模拟 Cortex-M4，从复位入口执行至 WFI，最多执行 10,000 条指令，另设一秒主机超时。
3. 观察 [startup.c](examples/rev-b/src/startup.c) 对 `reconnect_observed` 的实际写入，记录写入位置、次数、值、停止位置和指令数。检查范围为单次断开后恢复订阅，真实传感器、UART、8 秒时限和偶发故障概率仍需实板验证。

| 退出码 | 结果 | 含义 |
| --- | --- | --- |
| 0 | PASS | 观测值为 1 |
| 2 | FIRMWARE_FAIL | 观测值为 0 |
| 3 | INCONCLUSIVE | 未观察到有效写入、未到达预期停止点或仿真异常 |
| 1 | 命令错误 | 构建失败、制品不匹配或运行依赖缺失 |

每次执行返回独立的 `run_id`，可加 `--evidence-out 文件名` 指定输出路径。默认记录写入 `.boardproof/evidence/<run_id>.boardproof.json`。以下示例演示如何按构建编号重跑和复核。重跑不调用 Keil，使用原构建的输入副本，当前工程清单必须匹配。

```powershell
$run = .\.venv\Scripts\boardproof check-arm --project examples/rev-b | ConvertFrom-Json
.\.venv\Scripts\boardproof check-arm --project examples/rev-b --build-id $run.build_id
.\.venv\Scripts\boardproof verify-evidence $run.evidence_file --expect-sha256 $run.evidence_sha256
```

ARM 证据包包含 ELF、BIN、构建记录、清单及观测，可能含调试路径和固件内容，分享前请核对。离线复核会校验制品并用记录的观测重算判定，不执行导入的代码。要再次运行镜像，请使用本机构建编号。新增或改动工程文件后，省略 `--build-id` 可以重新构建。

执行 `.\.venv\Scripts\python.exe docs/experiments/reconnect_ab.py` 可在临时目录保留或撤销恢复订阅的一行代码，比较两份镜像及结果。CI 使用小型 ELF 夹具运行实际 Thumb 指令。检测到 Keil 时，测试还会编译并运行两份 C 源码。

## 五分钟复现场景模型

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

本机工具链通过 `UV4.exe` 所在路径或 Windows 注册表发现，也可用 `--keil-root` 指定包含 `UV4` 和 `ARM` 的安装目录。当前构建入口支持 Arm Compiler 6 的可执行目标、单个原始 BIN，要求所选 Keil 目标的器件名与 Manifest 一致。Rev.B 示例从固定快照构建。其他目标沿用原工程目录下的临时项目副本，并且会运行工程自定义的构建步骤。[µVision 命令行参考](https://www.keil.com/support/man/docs/uv4cl/uv4cl_commandline.htm)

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
| `discover_devices` | 只读枚举本机探针和串口，不连接芯片 |
| `query_board_pads` | 在工程清单指定的板图中查询网络、位号或追踪焊盘 |
| `check_arm_build` | 按本地 `build_id` 仿真已编译的 Rev.B 镜像，无需启动台架或调用 Keil |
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
| 工作台 | TypeScript 扩展、Keil 导入与 AC6 编译链接、产物回查、台架状态和事件视图 | 实板调试桥接、PCB 高亮与人工回执 |
| AI 编排 | Harness MCP 客户端配置、工具服务、分层上下文和事件级门禁 | 真实模型会话验收、诊断构建 Diff、HITL 挂起和恢复 |
| 工程资料 | Manifest、SVD 查询、armlink 内存区域和 GCC 函数栈帧报告 | 手册/勘误检索、引脚复用关联和调用图 |
| 工程内核 | 共享实验用例、按版本重算、固定 Rev.B 本地源码、按构建记录验证镜像 | 持久化调查任务、外部工具与 Pack 依赖快照 |
| 台架 | 回环 gRPC、模拟设备、崩溃恢复、可离线复核的实验证据与三维判定 | UART 流式采集、电源驱动、取证冻结和六轮实板 HIL |

[示例工程](examples/rev-b) · [数据契约](schemas) · [工作台](packages/ide-extension) · [台架服务](packages/hardware-daemon) · [资料引擎](packages/knowledge-engine)
