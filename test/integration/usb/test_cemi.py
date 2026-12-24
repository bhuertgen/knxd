"""Opening a cEMI interface: knxd sets the mode and checks the interface's own address."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from usb_checks import assert_works, wait_for_message
from usb_interface import DEVICE_ADDR, SUBNET_ADDR, CemiInterface, Interface

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ..conftest import Processes

    Start = Callable[..., Awaitable[int]]

WRITE_ADDRESS = [bytes.fromhex("f600000139100111"), bytes.fromhex("f60000013a100146")]


@pytest.fixture
def kind() -> type[Interface]:
    return CemiInterface


@pytest.mark.parametrize("reply_delay", [0, 0.02, 0.2])
@pytest.mark.parametrize("address", ["1.1.60", "1.1.70"])
async def test_configured_address_is_not_changed(
    interface: CemiInterface, start: Start, procs: Processes, address: str, reply_delay: float
) -> None:
    interface.reply_delay = reply_delay
    port = await start(f"addr = {address}")
    await interface.wait_for(3)
    await assert_works(port, interface)
    assert interface.requests[:3] == interface.OPEN
    assert (interface.properties[SUBNET_ADDR], interface.properties[DEVICE_ADDR]) == (0x11, 0x3C)
    assert ("but config specifies" in procs.stderr_tail("knxd")) == (address != "1.1.60")


@pytest.mark.parametrize("subnet_device", [(0, 0), (0xFF, 0xFF)])
@pytest.mark.parametrize("reply_delay", [0, 0.2])
async def test_missing_address_is_set(
    interface: CemiInterface, start: Start, subnet_device: tuple[int, int], reply_delay: float
) -> None:
    interface.reply_delay = reply_delay
    interface.properties[SUBNET_ADDR], interface.properties[DEVICE_ADDR] = subnet_device
    port = await start("addr = 1.1.70")
    await interface.wait_for(5)
    assert interface.requests == interface.OPEN + WRITE_ADDRESS
    await assert_works(port, interface)


async def test_slow_first_reply(interface: CemiInterface, start: Start) -> None:
    """knxd doesn't wait for it, but uses the replies that arrive late."""
    interface.first_reply_delay = 1.2
    interface.properties[SUBNET_ADDR], interface.properties[DEVICE_ADDR] = 0, 0
    port = await start("addr = 1.1.70")
    await interface.wait_for(5)
    assert interface.requests == interface.OPEN + WRITE_ADDRESS
    await assert_works(port, interface)


@pytest.mark.parametrize("replies", [False, True])
async def test_unknown_address_is_not_changed(
    interface: CemiInterface, start: Start, procs: Processes, replies: bool
) -> None:
    """The interface doesn't reply, or not with an address."""
    interface.tells_address = False
    interface.has_address = not replies
    port = await start("addr = 1.1.70")
    await wait_for_message(procs, "Cannot read the interface's address")
    assert interface.requests == interface.OPEN
    await assert_works(port, interface)
