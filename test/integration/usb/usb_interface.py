"""USB interfaces, emulated by the kernel (dummy_hcd and the HID gadget function).

There is a class for each protocol; the tests decide how the interface misbehaves.
"""

from __future__ import annotations

import fcntl
import os
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

import anyio
import pytest

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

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
# The HID gadget accepts this many reports before somebody reads them
BUFFERS = 4
SETTLE = 0.3
USBDEVFS_RESET = 0x5514

# EMI1 message codes
L_DATA_REQ = 0x11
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

# EMI2: PEI_Switch.req, and the modes
PEI_SWITCH = 0xA9
EMI2_NORMAL = bytes.fromhex("1e123456789a")
EMI2_LINK_LAYER = bytes.fromhex("00183456780a")
EMI2_BUSMONITOR = bytes.fromhex("90183445678a")

# cEMI: M_PropRead, M_PropWrite; the properties are (object type, property ID)
PROP_READ_REQ = 0xFC
PROP_READ_CON = 0xFB
PROP_WRITE_REQ = 0xF6
PROP_WRITE_CON = 0xF5
COMM_MODE = (8, 52)
SUBNET_ADDR = (0, 57)
DEVICE_ADDR = (0, 58)


@dataclass
class Interface:
    """The USB side, which is the same for all protocols."""

    path: Path
    bus: int
    device: int
    # Reply when knxd asks for the EMI types
    tells_type: bool = True
    # Ignore everything for this many seconds when knxd selects the EMI type, i.e. when it opens the interface
    deaf_time: float = 0
    # Every reply takes this many seconds
    reply_delay: float = 0
    # Stop reading after this many requests, until resume() is called
    pause_after: int = 0
    # The same, at once. The USB device then accepts BUFFERS more reports; the next one is stuck
    paused: bool = False
    # Don't confirm telegrams
    confirms: bool = True
    # The EMI type that knxd has selected. 0: the interface has been switched on or reset
    selected: int = 0
    # How often knxd has asked for the EMI types
    type_requests: int = 0
    # All EMI messages from knxd
    requests: list[bytes] = field(default_factory=list)
    _busy_until: float = 0
    _resumed: anyio.Event = field(default_factory=anyio.Event)
    _fd: int = -1

    # EMI type, and the codes of L_Data.con and L_Data.ind
    EMI: ClassVar[int]
    L_DATA_CON: ClassVar[int] = 0x2E
    L_DATA_IND: ClassVar[int] = 0x29
    # A_GroupValue_Write of 1 to group 1/2/3 from 1.1.50, without the message code
    TELEGRAM: ClassVar[bytes] = bytes.fromhex("bc11320a03e10081")
    # The requests when knxd opens the interface, and when it closes it
    OPEN: ClassVar[list[bytes]]
    CLOSE: ClassVar[list[bytes]]

    @staticmethod
    def group_message(request: bytes) -> tuple[bytes, bytes]:
        """Group address and content of an L_Data.req."""
        return request[4:6], request[7:]

    @property
    def link_layer(self) -> bool:
        """The interface forwards all telegrams from the bus."""
        raise NotImplementedError

    async def _request(self, request: bytes) -> None:
        raise NotImplementedError

    async def serve(self) -> None:
        self._fd = os.open(self.path, os.O_RDWR | os.O_NONBLOCK)
        try:
            while True:
                await anyio.wait_readable(self._fd)
                if self.paused or (self.pause_after and len(self.requests) >= self.pause_after):
                    await self._resumed.wait()
                await self.read_one()
        finally:
            os.close(self._fd)

    async def read_one(self) -> None:
        try:
            report = os.read(self._fd, REPORT_SIZE)
        except OSError:  # not configured
            await anyio.sleep(0.01)
            return
        await self._report(report)

    async def _report(self, report: bytes) -> None:
        body = report[8 : 3 + report[2]]
        if report[7] == 0x0F:  # bus access server: feature service
            if body[0] == 0x01 and body[3] == 0x01:  # get supported EMI types
                self.type_requests += 1
                if self.tells_type:
                    await self.report_type()
            elif body[0] == 0x03 and body[3] == 0x05:  # set active EMI type
                self.selected = body[4]
                self._busy_until = max(self._busy_until, time.monotonic() + self.deaf_time)
        elif report[7] == 0x01 and body[0] == self.EMI:  # tunnel
            self.requests.append(body[3:])
            if self.selected == self.EMI and time.monotonic() >= self._busy_until:
                await self._request(body[3:])

    def resume(self) -> None:
        self.paused = False
        self.pause_after = 0
        self._resumed.set()

    def unplug(self) -> None:
        (GADGETS / NAME / "UDC").write_text("\n")

    def usb_reset(self) -> None:
        """Reset the device, like usbreset does. It forgets the EMI type."""
        self.selected = 0
        with Path(f"/dev/bus/usb/{self.bus:03}/{self.device:03}").open("wb") as device:
            fcntl.ioctl(device, USBDEVFS_RESET, 0)

    async def report_type(self) -> None:
        """Bus access server feature "supported EMI types": a bit for each."""
        await self._send(0x0F, bytes([0x02, 0, 0, 0x01, 0, 1 << (self.EMI - 1)]))

    async def report_connected(self) -> None:
        """Bus access server feature "bus connection status": connected."""
        await self._send(0x0F, bytes([0x04, 0, 0, 0x03, 0x01]))

    async def report_reset(self) -> None:
        """The interface has been reset."""
        await self.reply(bytes([0xA0]))

    async def telegram(self) -> None:
        """A telegram arrives on the bus."""
        if self.link_layer:
            await self.reply(bytes([self.L_DATA_IND]) + self.TELEGRAM)

    async def reply(self, message: bytes) -> None:
        await self._send(0x01, bytes([self.EMI, 0, 0]) + message)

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

    async def wait_for_link_layer(self) -> None:
        with anyio.fail_after(15):
            while not self.link_layer:  # noqa: ASYNC110
                await anyio.sleep(0.05)


@dataclass
class Emi1Interface(Interface):
    """An EMI1 interface with a BCU that can lose settings, or not reply."""

    # Ignore this many write requests to an address
    lose: dict[int, int] = field(default_factory=dict)
    # After a reset, the BCU ignores everything for this many seconds
    restart_time: float = 0
    replies: bool = True
    # No reply when reading this address
    no_reply_for: int = -1
    # Before each reply, send one for the other address, with a good value
    noise: bool = False
    # Set in the status when it is read
    status_flags: int = 0
    memory: dict[int, int] = field(default_factory=lambda: {SYSTEM_STATUS: RUNNING, ADDRESS_TABLE_LENGTH: 1})

    EMI = 1
    L_DATA_CON = 0x4E
    L_DATA_IND = 0x49
    OPEN: ClassVar = [bytes.fromhex(m) for m in ("4c010116", "4601011600", "4c010116", "4601006012", "4c010060")]
    CLOSE: ClassVar = [bytes.fromhex("46010060c0")]

    async def _request(self, request: bytes) -> None:
        if (reply := self._bcu(request)) is None:
            return
        if self.noise and reply[0] == PC_GET_VALUE_CON:
            other = "0060" if request[2:4] == bytes.fromhex("0116") else "0116"
            value = "00" if other == "0060" else "12"
            await self.reply(bytes.fromhex("4b01" + other + value))
        await anyio.sleep(self.reply_delay)
        await self.reply(reply)

    def _bcu(self, request: bytes) -> bytes | None:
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
        elif request[0] == L_DATA_REQ and self.link_layer and self.confirms:
            return bytes([self.L_DATA_CON]) + request[1:]
        return None

    @property
    def link_layer(self) -> bool:
        return self.memory == {SYSTEM_STATUS: LINK_LAYER, ADDRESS_TABLE_LENGTH: 0}


@dataclass
class Emi2Interface(Interface):
    mode: bytes = EMI2_NORMAL

    EMI = 2
    OPEN: ClassVar = [bytes([PEI_SWITCH]) + EMI2_NORMAL, bytes([PEI_SWITCH]) + EMI2_LINK_LAYER]
    CLOSE: ClassVar = [bytes([PEI_SWITCH]) + EMI2_NORMAL]

    async def _request(self, request: bytes) -> None:
        if request[0] == PEI_SWITCH:
            self.mode = request[1:]
        elif request[0] == L_DATA_REQ and self.link_layer and self.confirms:
            await self.reply(bytes([self.L_DATA_CON]) + request[1:])

    @property
    def link_layer(self) -> bool:
        return self.mode == EMI2_LINK_LAYER


@dataclass
class CemiInterface(Interface):
    # The first reply takes this many seconds
    first_reply_delay: float = 0
    # Don't reply to requests for the address
    tells_address: bool = True
    # Reply that the address doesn't exist
    has_address: bool = True
    # The interface's own address: 1.1.60
    properties: dict[tuple[int, int], int] = field(
        default_factory=lambda: {COMM_MODE: 1, SUBNET_ADDR: 0x11, DEVICE_ADDR: 0x3C}
    )

    EMI = 3
    TELEGRAM = bytes.fromhex("00bce011320a03010081")
    # Set the mode, read the subnet and device address
    OPEN: ClassVar = [bytes.fromhex(m) for m in ("f6000801341001" + "00", "fc000001391001", "fc0000013a1001")]
    CLOSE: ClassVar = []

    @staticmethod
    def group_message(request: bytes) -> tuple[bytes, bytes]:
        return request[6:8], request[9:]

    async def _request(self, request: bytes) -> None:
        name = (int.from_bytes(request[1:3], "big"), request[4] if len(request) > 4 else 0)
        await anyio.sleep(self.first_reply_delay or self.reply_delay)
        self.first_reply_delay = 0
        if request[0] == PROP_WRITE_REQ:
            self.properties[name] = request[7]
            await self.reply(bytes([PROP_WRITE_CON]) + request[1:7])
        elif request[0] == PROP_READ_REQ and not self.has_address:  # no elements, "invalid object"
            await self.reply(bytes([PROP_READ_CON]) + request[1:5] + bytes([0x00, 0x01, 0x07]))
        elif request[0] == PROP_READ_REQ and self.tells_address:
            await self.reply(bytes([PROP_READ_CON]) + request[1:7] + bytes([self.properties[name]]))
        elif request[0] == L_DATA_REQ and self.link_layer and self.confirms:
            await self.reply(bytes([self.L_DATA_CON]) + request[1:])

    @property
    def link_layer(self) -> bool:
        return self.properties[COMM_MODE] == 0


def _wait(check: Callable[[], bool], what: str) -> None:
    end = time.monotonic() + 5
    while not check():
        if time.monotonic() > end:
            pytest.fail(f"timed out waiting for {what}")
        time.sleep(0.02)


def _plug_in(root: Path) -> bool:
    for controller in Path("/sys/class/udc").glob("dummy_udc*"):
        # This fails if another test uses the port. But when tests plug in their devices at the
        # same time, the kernel sometimes reports that although it has worked.
        with suppress(OSError):
            (root / "UDC").write_text(controller.name)
        if (root / "UDC").read_text().strip():
            return True
    return False


def _find_device() -> tuple[int, int] | None:
    for path in Path("/sys/bus/usb/devices").glob("*/serial"):
        with suppress(OSError):  # another test has just unplugged its device
            if path.read_text().strip() == NAME:
                return int((path.parent / "busnum").read_text()), int((path.parent / "devnum").read_text())
    return None


@contextmanager
def plugged_in() -> Generator[tuple[Path, int, int]]:
    """Plug in the USB device. Returns the gadget's side of it, and its bus and device number."""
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
