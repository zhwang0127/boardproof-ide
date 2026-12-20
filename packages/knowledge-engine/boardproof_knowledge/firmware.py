"""Read the linker outputs that describe the actual image."""
import re
import struct
from io import BytesIO

from elftools.common.exceptions import ELFError
from elftools.elf.elffile import ELFFile


def verify_image(elf_path, bin_path):
    return verify_image_bytes(elf_path.read_bytes(), bin_path.read_bytes())


def verify_image_bytes(elf_bytes, image):
    try:
        with BytesIO(elf_bytes) as stream:
            elf = ELFFile(stream)
            if (elf.elfclass != 32 or not elf.little_endian or elf["e_machine"] != "EM_ARM"
                    or elf["e_type"] != "ET_EXEC"):
                raise ValueError("Expected a little-endian 32-bit ARM executable")
            segments = [s for s in elf.iter_segments("PT_LOAD") if s["p_filesz"]]
            if not segments:
                raise ValueError("ELF has no initialized load segments")
            base = min(s["p_paddr"] for s in segments)
            end = max(s["p_paddr"] + s["p_filesz"] for s in segments)
            if end - base != len(image):
                raise ValueError("BIN length differs from the ELF load range")
            for s in segments:
                offset = s["p_paddr"] - base
                if image[offset:offset + s["p_filesz"]] != s.data():
                    raise ValueError("BIN bytes differ from an ELF load segment")
            return {"machine": "ARM", "entry_address": hex(elf["e_entry"]), "load_address": hex(base)}
    except ELFError as exc:
        raise ValueError(f"Invalid ELF: {exc}") from exc


FLASH, FLASH_END = 0x08000000, 0x08100000
RAM, RAM_END = 0x20000000, 0x20020000


def inspect_reconnect_image(elf_bytes, binary):
    """Resolve the Rev.B observation point and reset vector from the exact bytes to execute."""
    image = verify_image_bytes(elf_bytes, binary)
    if int(image["load_address"], 16) != FLASH or not 8 <= len(binary) <= FLASH_END - FLASH:
        raise ValueError("Unexpected Rev.B flash range")
    sp, pc = struct.unpack_from("<II", binary)
    if not RAM < sp <= RAM_END or sp % 8:
        raise ValueError("Invalid Cortex-M4 initial stack pointer")
    if pc != int(image["entry_address"], 16) or not pc & 1 or not FLASH + 8 <= pc - 1 < FLASH + len(binary):
        raise ValueError("Expected a Thumb reset vector matching the ELF entry point")

    try:
        elf = ELFFile(BytesIO(elf_bytes))
        table = elf.get_section_by_name(".symtab")

        def symbol(name, kind):
            matches = table.get_symbol_by_name(name) if table else None
            if not matches or len(matches) != 1 or matches[0]["st_info"]["type"] != kind:
                raise ValueError(f"Expected one {kind} symbol named {name}")
            entry = matches[0]
            index = entry["st_shndx"]
            if not isinstance(index, int) or not 0 < index < elf.num_sections():
                raise ValueError(f"Undefined ELF symbol: {name}")
            section = elf.get_section(index)
            address = entry["st_value"] & ~1 if kind == "STT_FUNC" else entry["st_value"]
            size = entry["st_size"]
            flags = 6 if kind == "STT_FUNC" else 3  # Allocated executable code or writable allocated data.
            if (section["sh_flags"] & flags != flags or not size or address < section["sh_addr"]
                    or address + size > section["sh_addr"] + section["sh_size"]):
                raise ValueError(f"Invalid ELF section for {name}")
            return address, size

        start, size = symbol("Reset_Handler", "STT_FUNC")
        address, width = symbol("reconnect_observed", "STT_OBJECT")
    except (ELFError, struct.error, IndexError) as exc:
        raise ValueError(f"Invalid ELF symbol table: {exc}") from exc
    if start != pc - 1 or start + size > FLASH + len(binary):
        raise ValueError("Reset_Handler differs from the active reset vector")
    if width != 4 or address % 4 or not RAM <= address <= RAM_END - 4:
        raise ValueError("Expected an aligned 32-bit reconnect_observed in SRAM")
    return {"initial_sp": sp, "reset_pc": pc, "reset_end": start + size, "symbol_address": address}


REGION = re.compile(
    r"^\s*(Load|Execution) Region (\S+) \((?:Exec base|Base):\s*(0x[0-9a-f]+),"
    r"(?:\s*Load base:\s*0x[0-9a-f]+,)?\s*Size:\s*(0x[0-9a-f]+),\s*Max:\s*(0x[0-9a-f]+)",
    re.IGNORECASE)


def map_regions(text):
    regions = []
    for number, line in enumerate(text.splitlines(), 1):
        match = REGION.match(line)
        if match:
            kind, name, base, size, maximum = match.groups()
            used, capacity = int(size, 16), int(maximum, 16)
            regions.append({"kind": kind.lower(), "name": name, "base": hex(int(base, 16)),
                            "used_bytes": used, "capacity_bytes": None if capacity == 0xffffffff else capacity,
                            "source_line": number})
    return regions
