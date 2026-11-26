"""Read the linker outputs that describe the actual image."""
import re

from elftools.common.exceptions import ELFError
from elftools.elf.elffile import ELFFile


def verify_image(elf_path, bin_path):
    image = bin_path.read_bytes()
    try:
        with elf_path.open("rb") as stream:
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
