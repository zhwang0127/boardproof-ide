# 实板与 EDA 接入指南

当前支持 STM32F407VGT6、Keil AC6、RevB 目标。实板路径需要真实板卡资料，`examples/rev-b` 是模拟与指令测试用例。它的启动函数只计算一次订阅状态，不能用来确认真实传感器或串口通信。

## 查看设备

在仓库根目录的虚拟环境中安装依赖。下文 PowerShell 示例都沿用这个工作目录和环境。

```powershell
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[arm,hardware]"
boardproof devices
boardproof identify --probe PROBE_SERIAL
```

`devices` 枚举 pyOCD 可见的 ST-Link 和 pySerial 串口元数据，不打开串口。驱动不可用的诊断在 `gaps`。VS Code 中也可以选择 **BoardProof: 发现 ST-Link 和串口**，再用 **BoardProof: 读取 STM32 芯片身份** 选择具体探针。

`identify` 独占指定探针并用 attach 连接，不申请停核、烧录、复位或自动解锁。调试连接本身可能改变目标工作条件。已经被 BoardProof 服务占用时使用 `rig-status`。先读取 DBGMCU_IDCODE，只对 0x413 系列继续读取 UID 和 Flash 容量。UID 按从低地址到高地址的原始字节顺序显示为 24 位十六进制串。IDCODE 不能独立确定 PCB 版号，需按板上的标识核对。
[ST 参考手册 RM0090](https://www.st.com/resource/en/reference_manual/rm0090-stm32f407-advanced-armbased-32bit-mcus-stmicroelectronics.pdf) · [STM32F407 系统地址定义](https://github.com/STMicroelectronics/cmsis-device-f4/blob/master/Include/stm32f407xx.h) · [pyOCD 会话选项](https://pyocd.io/docs/options.html)

## 读取板图和检查连线

将设计文件放在 MCU 工程内。工程清单的 `eda_design` 示例使用 KiCad。首次读取后从返回结果获得 `pcb_sha256`，核对文件和版本再把摘要写进清单。嘉立创 EDA 使用 `"tool": "easyeda"` 和相应文件路径，多板工程还应设置 `pcb_uuid`。

```json
{
  "tool": "kicad",
  "design_revision": "Rev.B",
  "pcb_path": "hw/rev_b/main.kicad_pcb"
}
```

```powershell
boardproof pcb --project PROJECT --file hw/main.epro2 --net I2C1_SCL
boardproof pcb --project PROJECT --file hw/main.epru --document PCB_UUID --ref TP5
boardproof pcb --project PROJECT --trace U3.1
boardproof pcb --project PROJECT --easyeda-live --net I2C1_SCL
boardproof drc --project PROJECT
```

- 嘉立创 EDA 的离线入口读取 V3 文本工程日志 `.epru`，也可直接读取内含一份日志的 `.epro2` 工程。代码按文档、记录 ID、逻辑时钟和删除标记选择数据。文件模式的坐标为元件原点，保留源单位。旧版数组格式未支持。[官方 V3 格式和样例](https://image.lceda.cn/files/lceda-pro-file-format-v3_2025.10.21.zip)
- 嘉立创 EDA 连接模式需要运行中的本地 EasyEDA bridge 和已加载的 [Run API Gateway](https://jlc-ext.com/item/oshwhub/run-api-gateway)。在专业版中打开 PCB。工具在本机 49620–49629 查找现有桥接服务，多个窗口时请传入 `--window WINDOW_ID`。固定只读操作从当前文档读取焊盘，坐标单位为 mil。不会打开其他文档或改动设计。在线快照不用于替代烧录前核对的工程文件。
- KiCad 直接读取 `.kicad_pcb`，支持封装位号、新旧网络引用和旋转后的焊盘中心，坐标单位为毫米。DRC 另需 PATH 中的 `kicad-cli`，报告保留在命令输出的 `report`。命令运行成功不代表报告没有违规项。[板图格式](https://dev-docs.kicad.org/en/file-formats/sexpr-pcb/) · [KiCad CLI](https://docs.kicad.org/9.0/en/cli/cli.html)
- `--trace U3.1` 找到 U3 的 1 号焊盘并返回所有同网焊盘。位号以 TP 开头的器件列入 `test_point_candidates`。实际点测前还需核对位置、参考地和板版。位号、网络名只是示例。资料的来源、版本缺口和冲突见 `facts`、`gaps`、`conflicts`。

VS Code 命令 **BoardProof: 查询嘉立创 EDA 或 KiCad 板图** 支持输入网络名、`@TP5` 或 `#U3.1`。MCP 的 `query_board_pads` 只查询清单中的文件，`discover_devices` 只枚举设备。MCP 无烧录和复位入口。

## 实板绑定和独占

在真实工程的 `board-project.manifest.json` 中核对 MCU、真实 silicon_rev、器件 ID、板版和工具链。将 `active_rig_binding` 的探针类型设为 `stlink_v2` 或 `stlink_v3`，核对 `rig_id`、`board_serial`、`connected_board_revision` 和 `uart_topology`。虚拟探针与 SIM 版本会被拒绝。若清单声明 PCB 文件，服务还会检查摘要、可解析的焊盘和板版冲突。

在本机工程的 `.boardproof/rig.local.json` 保存实际设备绑定。这个目录默认被 Git 忽略。下面是占位示例，UID 必须取自前面的读取结果。

```json
{
  "rig_id": "bench-01",
  "board_revision": "Rev.B",
  "board_serial": "BOARD-SERIAL",
  "probe_serial": "PROBE-SERIAL",
  "uid": "REPLACE-WITH-IDENTIFY-UID",
  "serial_port": "COM7",
  "serial_usb_serial": "BRIDGE-USB-SERIAL",
  "power_channel": "supply-01/channel-1"
}
```

串口、USB 串口序列号和供电通道可按实际接线省略。设置 `serial_usb_serial` 时会检查串口是否仍对应该采集桥。供电通道当前只做资源预留。锁覆盖同一系统用户下的 BoardProof 进程，按探针序列号、芯片 UID、串口名和供电通道互斥。其他系统用户及 Keil、串口助手等外部程序不会遵循此锁，实验前须确认这些资源未被外部程序占用。

```powershell
boardproof rig-serve --project PROJECT --binding PROJECT/.boardproof/rig.local.json
# 在第二个已激活环境的终端中检查身份
boardproof rig-status --project PROJECT
```

服务只在本机 43172 端口监听，使用独立会话凭据，同一用户下其他本地进程可能访问它。关闭服务后释放整套资源。不要同时运行多个指向同一设备的调试环境。

## 有写入权限的受控操作

烧录会改写 Flash，复位会中断运行。以下示例只供已经核对好真实目标和镜像的操作员使用。停止只读服务后，以 `--allow-write` 重新启动。烧录还要指定可信的 [Keil STM32F4xx_DFP](https://www.keil.arm.com/devices/stmicroelectronics-stm32f407vgtx/processors/) 设备包。复位本身不需要设备包。

```powershell
boardproof rig-serve --project PROJECT --binding PROJECT/.boardproof/rig.local.json --allow-write --pack PATH_TO_DFP.pack
```

在另一个终端先核对 `rig-status` 和 `boardproof build --project PROJECT` 返回的制品。只允许工程内当前清单对应、带输入快照的 Keil 构建。对照固件用途、目标板、构建编号和 BIN 摘要后再单独执行需要的命令。

```powershell
boardproof flash --project PROJECT --build-id BUILD_ID --confirm-sha256 BIN_SHA256 --key FLASH_ACTION_ID
boardproof reset --project PROJECT --confirm-uid CHIP_UID --key RESET_ACTION_ID
```

烧录按扇区执行并逐字节回读，底层编程算法可能让目标停核或复位。回读一致只能证明 Flash 中的字节匹配，无法证明运行中的应用已启动。服务不会自动触发重连实验。

在用户主目录的 `.boardproof/hardware/` 保存资源锁、会话凭据和 SQLite 动作日志。每个动作选用新的唯一键。相同键和相同请求只返回已确认结果。中断后处于 `EXECUTING` 或 `UNKNOWN_PAUSED` 的动作不会自动重放。用 `rig-status` 查看待核对的键，现场检查并确认状态后，用原绑定执行 `boardproof acknowledge --project PROJECT --key ACTION_ID --confirm-uid CHIP_UID`。这只记录人工核对并解除暂停，不重做原动作。
