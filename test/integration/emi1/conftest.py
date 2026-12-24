"""An EMI1 USB interface, emulated by the kernel (dummy_hcd and the HID gadget function).

`interface` is the USB device; the tests decide which settings it loses. knxd finds and
uses it like a real one, via libusb.

This needs root and loads kernel modules, thus it only runs when KNXD_USB_GADGET=1 is set.
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator

    from ..conftest import Processes

GADGETS = Path("/sys/kernel/config/usb_gadget")
NAME = f"knxd-test-{os.getpid()}"
# Vendor and product ID for test devices, from pid.codes
VENDOR = "0x1209"
PRODUCT = "0x0001"
# KNX USB transfer protocol: vendor-defined HID reports of 64 bytes, including the report ID 1
REPORT_DESCRIPTOR = bytes.fromhex(
    "06a0ff0901a1010901a10006a1ff0903150026ff007508953f850181020904150026ff007508953f85019102c0c0"
)
REPORT_SIZE = 64
SETTLE = 0.3
USBDEVFS_RESET = 0x5514

# EMI1 message codes
L_DATA_REQ = 0x11
L_DATA_CON = 0x4E
L_DATA_IND = 0x49
PC_SET_VALUE = 0x46
PC_GET_VALUE = 0x4C
PC_GET_VALUE_CON = 0x4B

# BCU memory
SYSTEM_STATUS = 0x0060
ADDRESS_TABLE_LENGTH = 0x0116
LINK_LAYER = 0x12
RESET = 0xC0
# Normal operation of the BCU, all layers are active
RUNNING = 0x2E


@dataclass
class Interface:
    """An EMI1 interface with a BCU that can lose settings, or not reply."""

    path: Path
    bus: int
    device: int
    # Ignore this many write requests to an address
    lose: dict[int, int] = field(default_factory=dict)
    # After a reset, the BCU ignores everything for this many seconds
    restart_time: float = 0
    # The same when knxd selects EMI1, i.e. when it opens the interface
    deaf_time: float = 0
    replies: bool = True
    # Reply when knxd asks for the EMI types
    tells_type: bool = True
    # No reply when reading this address
    no_reply_for: int = -1
    # Every reply takes this many seconds
    reply_delay: float = 0
    # Before each reply, send one for the other address, with a good value
    noise: bool = False
    # Set in the status when it is read
    status_flags: int = 0
    # Stop reading after this many EMI1 requests, until resume() is called
    pause_after: int = 0
    memory: dict[int, int] = field(default_factory=lambda: {SYSTEM_STATUS: RUNNING, ADDRESS_TABLE_LENGTH: 1})
    # All EMI1 messages from knxd
    requests: list[bytes] = field(default_factory=list)
    _busy_until: float = 0
    _resumed: anyio.Event = field(default_factory=anyio.Event)
    _fd: int = -1

    async def serve(self) -> None:
        self._fd = os.open(self.path, os.O_RDWR | os.O_NONBLOCK)
        try:
            while True:
                if self.pause_after and len(self.requests) >= self.pause_after:
                    await self._resumed.wait()
                await anyio.wait_readable(self._fd)
                try:
                    report = os.read(self._fd, REPORT_SIZE)
                except OSError:  # not configured
                    await anyio.sleep(0.01)
                    continue
                await self._report(report)
        finally:
            os.close(self._fd)

    async def _report(self, report: bytes) -> None:
        body = report[8 : 3 + report[2]]
        if report[7] == 0x0F:  # bus access server: feature service
            if body[0] == 0x01 and body[3] == 0x01 and self.tells_type:  # get supported EMI types: EMI1
                await self._send(0x0F, bytes([0x02, 0, 0, 0x01, 0, 0x01]))
            elif body[0] == 0x03:  # set active EMI type
                self._busy_until = max(self._busy_until, time.monotonic() + self.deaf_time)
        elif report[7] == 0x01 and body[0] == 0x01:  # tunnel, EMI1
            request = body[3:]
            self.requests.append(request)
            if (reply := self._bcu(request)) is not None:
                if self.noise and reply[0] == PC_GET_VALUE_CON:
                    other = "0060" if request[2:4] == bytes.fromhex("0116") else "0116"
                    value = "00" if other == "0060" else "12"
                    await self._send(0x01, bytes([0x01, 0, 0]) + bytes.fromhex("4b01" + other + value))
                await anyio.sleep(self.reply_delay)
                await self._send(0x01, bytes([0x01, 0, 0]) + reply)

    def _bcu(self, request: bytes) -> bytes | None:
        if time.monotonic() < self._busy_until:
            return None
        address = int.from_bytes(request[2:4], "big")
        if request[0] == PC_SET_VALUE:
            if self.lose.get(address, 0) > 0:
                self.lose[address] -= 1
            elif address == SYSTEM_STATUS and request[4] == RESET:
                self.memory = {SYSTEM_STATUS: RUNNING, ADDRESS_TABLE_LENGTH: 1}
                self._busy_until = time.monotonic() + self.restart_time
            else:
                self.memory[address] = request[4]
        elif request[0] == PC_GET_VALUE and self.replies and address != self.no_reply_for:
            flags = self.status_flags if address == SYSTEM_STATUS else 0
            return bytes([PC_GET_VALUE_CON]) + request[1:4] + bytes([self.memory[address] | flags])
        elif request[0] == L_DATA_REQ and self.link_layer:
            return bytes([L_DATA_CON]) + request[1:]
        return None

    @property
    def link_layer(self) -> bool:
        """The interface forwards all telegrams from the bus."""
        return self.memory == {SYSTEM_STATUS: LINK_LAYER, ADDRESS_TABLE_LENGTH: 0}

    def resume(self) -> None:
        self.pause_after = 0
        self._resumed.set()

    def unplug(self) -> None:
        (GADGETS / NAME / "UDC").write_text("\n")

    def usb_reset(self) -> None:
        """Reset the device, like usbreset does."""
        with Path(f"/dev/bus/usb/{self.bus:03}/{self.device:03}").open("wb") as device:
            fcntl.ioctl(device, USBDEVFS_RESET, 0)

    async def report_connected(self) -> None:
        """Bus access server feature "bus connection status": connected."""
        await self._send(0x0F, bytes([0x04, 0, 0, 0x03, 0x01]))

    async def report_reset(self) -> None:
        """The BCU has been reset."""
        await self._send(0x01, bytes([0x01, 0, 0, 0xA0]))

    async def telegram(self, frame: bytes) -> None:
        """A telegram arrives on the bus."""
        if self.link_layer:
            await self._send(0x01, bytes([0x01, 0, 0, L_DATA_IND]) + frame)

    async def _send(self, protocol: int, body: bytes) -> None:
        # `body` starts after the protocol ID; the body length doesn't include the EMI ID and vendor code
        size = len(body) - 3
        report = bytes([0x01, 0x13, len(body) + 5, 0, 8, 0, size, protocol]) + body
        await anyio.wait_writable(self._fd)
        os.write(self._fd, report.ljust(REPORT_SIZE, b"\0"))

    async def wait_for(self, count: int) -> None:
        """Wait for `count` requests in total, and a bit longer in case there are more."""
        with anyio.move_on_after(15):
            while len(self.requests) < count:  # noqa: ASYNC110
                await anyio.sleep(0.02)
        await anyio.sleep(SETTLE)


def _wait(check: Callable[[], bool], what: str) -> None:
    end = time.monotonic() + 5
    while not check():
        if time.monotonic() > end:
            pytest.fail(f"timed out waiting for {what}")
        time.sleep(0.02)


def _plug_in(root: Path) -> bool:
    for controller in Path("/sys/class/udc").glob("dummy_udc*"):
        try:
            (root / "UDC").write_text(controller.name)
        except OSError:  # used by another test
            continue
        return True
    return False


def _find_device() -> tuple[int, int] | None:
    for path in Path("/sys/bus/usb/devices").glob("*/serial"):
        if path.read_text().strip() == NAME:
            return int((path.parent / "busnum").read_text()), int((path.parent / "devnum").read_text())
    return None


@pytest.fixture
def gadget() -> Iterator[tuple[Path, int, int]]:
    """Plug in the USB device. Returns the gadget's side of it, and its bus and device number."""
    if os.environ.get("KNXD_USB_GADGET") != "1":
        pytest.skip("needs root and kernel modules: set KNXD_USB_GADGET=1")
    subprocess.run(["modprobe", "-a", "dummy_hcd", "usb_f_hid"], check=True)
    root = GADGETS / NAME
    function = root / "functions/hid.usb0"
    config = root / "configs/c.1"
    strings = root / "strings/0x409"
    link = config / "hid.usb0"
    try:
        for path in (root, strings, config, function):
            path.mkdir()
        for path, value in {
            root / "idVendor": VENDOR,
            root / "idProduct": PRODUCT,
            root / "max_speed": "full-speed",
            strings / "manufacturer": "knxd",
            strings / "product": "KNX-USB test interface",
            strings / "serialnumber": NAME,
            function / "report_length": str(REPORT_SIZE),
        }.items():
            path.write_text(value)
        (function / "report_desc").write_bytes(REPORT_DESCRIPTOR)
        link.symlink_to(function)
        _wait(lambda: _plug_in(root), "a free USB port")
        _wait(lambda: _find_device() is not None, "the USB device")
        location = _find_device()
        assert location is not None
        number = (function / "dev").read_text().strip()
        path = next(p.parent for p in Path("/sys/class/hidg").glob("*/dev") if p.read_text().strip() == number)
        node = Path("/dev") / path.name
        _wait(node.exists, str(node))
        yield node, *location
    finally:
        if root.exists():
            if (root / "UDC").exists() and (root / "UDC").read_text().strip():
                (root / "UDC").write_text("\n")
            link.unlink(missing_ok=True)
            for path in (function, config, strings, root):
                if path.exists():
                    path.rmdir()


@pytest.fixture
async def interface(gadget: tuple[Path, int, int]) -> AsyncIterator[Interface]:
    device = Interface(*gadget)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(device.serve)
        yield device
        tasks.cancel_scope.cancel()


@pytest.fixture
def start(
    interface: Interface, procs: Processes, tmp_path: Path, tool: Callable[[str], str]
) -> Callable[..., Awaitable[int]]:
    """Start knxd with extra options for the USB driver; returns the port for clients."""

    async def run(*options: str, wait: bool = True) -> int:
        lines = [
            "[main]",
            "name = emi1-test",
            "addr = 1.1.1",
            "client-addrs = 1.1.200:4",
            "connections = server,interface",
            "debug = debug",
            "",
            "[debug]",
            "error-level = info",
            "",
            "[server]",
            "server = knxd_tcp",
            "port = 0",
            "",
            "[interface]",
            "driver = usb",
            f"bus = {interface.bus}",
            f"device = {interface.device}",
            *options,
        ]
        config = tmp_path / "knxd.ini"
        config.write_text("\n".join(lines) + "\n")
        await procs.spawn("knxd", [tool("knxd"), str(config)])
        if not wait:
            return 0
        ports = await procs.wait_for_ports("knxd", ["server"])
        return ports["server"]

    return run
