"""Bounded Cortex-M4 adapter. No peripherals, host callbacks or physical device access."""
import struct

from boardproof_knowledge.firmware import FLASH, FLASH_END, RAM, RAM_END
from boardproof_core.arm import MAX_INSTRUCTIONS


def execute(binary, layout):
    try:
        import unicorn as uc
        from unicorn.arm_const import UC_ARM_REG_PC, UC_ARM_REG_SP, UC_CPU_ARM_CORTEX_M4
    except ImportError as exc:
        raise ValueError('ARM execution requires the optional dependency. Run python -m pip install -e ".[arm]"') from exc

    address = layout["symbol_address"]
    state = {"engine": "unicorn", "engine_version": uc.__version__, "steps": 0, "writes": 0,
             "stop": "LIMIT", "write_pc": None, "value": None, "stop_pc": None}

    def on_write(cpu, access, target, size, value, data):
        if target < address + 4 and target + size > address:
            if target != address or size != 4:
                state["stop"] = "PARTIAL_WRITE"
                cpu.emu_stop()
                return
            state["writes"] += 1
            state["write_pc"] = cpu.reg_read(UC_ARM_REG_PC)

    def on_instruction(cpu, pc, size, data):
        state["steps"] += 1
        if not FLASH <= pc < FLASH + len(binary):
            state["stop"] = "OUTSIDE_IMAGE"
            cpu.emu_stop()
        elif size == 2 and binary[pc - FLASH:pc - FLASH + 2] == b"\x30\xbf":
            state["stop_pc"] = pc
            state["stop"] = "WFI"
            cpu.emu_stop()

    try:
        cpu = uc.Uc(uc.UC_ARCH_ARM, uc.UC_MODE_THUMB | uc.UC_MODE_MCLASS)
        cpu.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M4)
        cpu.mem_map(FLASH, FLASH_END - FLASH, uc.UC_PROT_READ | uc.UC_PROT_EXEC)
        cpu.mem_map(RAM, RAM_END - RAM, uc.UC_PROT_READ | uc.UC_PROT_WRITE)
        cpu.mem_write(FLASH, binary)
        cpu.mem_write(address, b"\xa5" * 4)
        cpu.reg_write(UC_ARM_REG_SP, layout["initial_sp"])
        cpu.hook_add(uc.UC_HOOK_MEM_WRITE, on_write)
        cpu.hook_add(uc.UC_HOOK_CODE, on_instruction)
        cpu.emu_start(layout["reset_pc"], FLASH + len(binary), count=MAX_INSTRUCTIONS, timeout=1_000_000)
        if state["stop"] == "LIMIT" and cpu.reg_read(UC_ARM_REG_PC) == FLASH + len(binary):
            state["stop"] = "OUTSIDE_IMAGE"
        if state["writes"]:
            state["value"] = struct.unpack("<I", cpu.mem_read(address, 4))[0]
    except uc.UcError as exc:
        state.update(stop="CPU_ERROR", error=str(exc))
    return state
