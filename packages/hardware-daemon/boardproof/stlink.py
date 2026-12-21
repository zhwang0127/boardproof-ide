"""ST-Link via pyOCD, local USB enumeration and explicit STM32F407 operations."""
import io
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from serial.tools import list_ports

from boardproof_core.contracts import digest


def probes():
    try:
        import libusb_package
        from pyocd.probe.stlink_probe import StlinkProbe
        from pyocd.probe.stlink.usb import STLinkUSBInterface as USB
    except ImportError as exc:
        raise ValueError('Install the hardware extra with python -m pip install -e ".[hardware]"') from exc
    if libusb_package.get_libusb1_backend() is None:
        raise ValueError("No USB backend available for ST-Link")
    found = StlinkProbe.get_all_connected_probes()
    usb_count = sum(1 for d in libusb_package.find(find_all=True, idVendor=USB.USB_VID)
                    if d.idProduct in USB.USB_PID_EP_MAP)
    return found, usb_count


def devices():
    ports = [{"device": p.device, "serial_number": p.serial_number, "description": p.description,
              "vid": p.vid, "pid": p.pid, "location": p.location} for p in sorted(list_ports.comports())]
    links, gaps = [], []
    try:
        attached, total = probes()
        links = [{"probe_serial": p.unique_id, "description": p.description} for p in attached]
        if total > len(links):
            gaps.append("ST-Link USB devices are present but inaccessible. Check the driver, permissions or ownership.")
    except Exception as exc:
        gaps.append(f"ST-Link discovery failed: {exc}")
    return {"domain": "hardware", "stlink": links, "serial_ports": ports, "gaps": gaps}


def read_identity(target):
    idcode = target.read32(0xE0042000)
    identity = {"idcode": f"0x{idcode:08x}", "device_id": f"0x{idcode & 0xfff:03x}",
                "revision_id": f"0x{idcode >> 16:04x}"}
    # Only interpret system memory for the expected STM32F405/407/415/417 family.
    if idcode & 0xfff == 0x413:
        uid = bytes(target.read_memory_block8(0x1FFF7A10, 12))
        if len(uid) != 12 or uid in (bytes(12), b"\xff" * 12):
            raise ValueError("Invalid STM32 UID")
        identity.update(uid=uid.hex(), flash_kib=target.read16(0x1FFF7A22))
    return identity


class Link:
    def __init__(self, session):
        self.session = session

    def identify(self):
        return read_identity(self.session.target)

    def reset(self):
        from pyocd.core.target import Target
        self.session.target.reset(Target.ResetType.SYSTEM)
        self.session.target.flush()

    def flash(self, binary):
        from pyocd.flash.file_programmer import FileProgrammer
        # Use a named CMSIS-Pack target with a real flash algorithm. Never mass erase.
        memory = self.session.target.memory_map
        for address in (0x08000000, 0x08000000 + len(binary) - 1):
            region = memory.get_region_for_address(address)
            if region is None or not region.is_flash or region.flash is None:
                raise ValueError("No device-pack flash algorithm covers the image")
        programmer = FileProgrammer(self.session, chip_erase="sector", keep_unwritten=True,
                                    smart_flash=False, trust_crc=False, progress=lambda _: None)
        programmer.program(io.BytesIO(binary), file_format="bin", base_address=0x08000000)
        target = self.session.target
        target.flush()
        observed = bytes(target.read_memory_block8(0x08000000, len(binary)))
        if observed != binary:
            raise ValueError("Flash readback differs from the selected BIN")
        return {"verified_bytes": len(observed), "readback_sha256": digest(observed)}


@contextmanager
def connect(probe_serial, pack=None):
    """Call only while holding the probe lock. pyOCD changes cwd during session setup."""
    original = Path.cwd()
    try:
        attached, _ = probes()
        matches = [p for p in attached if p.unique_id.casefold() == probe_serial.casefold()]
        if len(matches) != 1:
            raise ValueError("Expected exactly one ST-Link with the requested serial number")
        from pyocd.core.session import Session
        options = {"auto_unlock": False, "connect_mode": "attach", "no_config": True,
                   "resume_on_disconnect": False, "cache.enable_memory": False,
                   "load.post_reset": "off", "pack.debug_sequences.enable": False,
                   "target_override": "cortex_m", "frequency": 1000000}
        if pack is not None:
            options.update(pack=str(pack), target_override="stm32f407vgtx")
        with tempfile.TemporaryDirectory(prefix="boardproof-probe-") as private:
            try:
                with Session(matches[0], project_dir=private, options=options) as session:
                    if pack is not None and not session.target.memory_map.get_boot_memory():
                        raise ValueError("Missing STM32F407VGTx flash algorithm")
                    yield Link(session)
            finally:
                os.chdir(original)
    except (OSError, ValueError):
        raise
    except Exception as exc:
        raise ValueError(f"ST-Link connection or action failed: {exc}") from exc
