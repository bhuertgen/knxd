"""A USB interface, emulated by the kernel. knxd finds and uses it like a real one, via libusb.

This needs root and loads kernel modules, thus it only runs when KNXD_USB_GADGET=1 is set.
"""

from __future__ import annotations

import os
import subprocess
from typing import TYPE_CHECKING

import anyio
import pytest

from usb_interface import Emi1Interface, Interface, plugged_in

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
    from pathlib import Path

    from ..conftest import Processes


@pytest.fixture
def gadget() -> Iterator[tuple[Path, int, int]]:
    if os.environ.get("KNXD_USB_GADGET") != "1":
        pytest.skip("needs root and kernel modules: set KNXD_USB_GADGET=1")
    subprocess.run(["modprobe", "-a", "dummy_hcd", "usb_f_hid"], check=True)
    with plugged_in() as device:
        yield device


@pytest.fixture
def kind() -> type[Interface]:
    """The kind of interface; tests may override this."""
    return Emi1Interface


@pytest.fixture
async def interface(gadget: tuple[Path, int, int], kind: type[Interface]) -> AsyncIterator[Interface]:
    device = kind(*gadget)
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
            "name = usb-test",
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
