"""What the tests for USB interfaces have in common: starting, checking and stopping knxd."""

from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream

from eibd_wire import EIB_GROUP_PACKET, EIB_OPEN_GROUPCON, message, open_group_socket  # ty: ignore[import-not-found]

if TYPE_CHECKING:
    from pathlib import Path

    from usb_interface import Interface

    from ..conftest import Processes

LOOPBACK = "127.0.0.1"
WAIT = 5.0
GIVE_UP_WAIT = 15.0

# The interface's TELEGRAM as seen by a client
RECEIVED = message(EIB_GROUP_PACKET, bytes.fromhex("11320a030081"))
# A_GroupValue_Write of 1 to group 1/2/3
SEND = message(EIB_GROUP_PACKET, bytes.fromhex("0a030081"))

# The USB driver's transfers, and when it stops. This writes a lot to stderr, too.
TRACE = ("debug = trace", "", "[trace]", "error-level = info", "trace-mask = 0x402")
RETRY = ("filters = retry", "", "[retry]", "may-fail = true", "max-retries = 0")


async def assert_works(port: int, interface: Interface) -> None:
    """Telegrams pass in both directions."""
    before = len(interface.requests)
    async with await anyio.connect_tcp(LOOPBACK, port) as client:
        replies = BufferedByteReceiveStream(client)
        await client.send(open_group_socket(0))
        with anyio.fail_after(WAIT):
            opened = message(EIB_OPEN_GROUPCON)
            assert await replies.receive_exactly(len(opened)) == opened
            await interface.telegram()
            assert await replies.receive_exactly(len(RECEIVED)) == RECEIVED
        # The HID gadget sends an empty packet after each report. knxd must not handle the report again.
        with anyio.move_on_after(0.2):
            pytest.fail(f"another message: {(await replies.receive()).hex()}")
        await client.send(SEND)
        await interface.wait_for(before + 1)
    (request,) = interface.requests[before:]
    assert request[0] == 0x11
    assert interface.group_message(request) == (bytes.fromhex("0a03"), bytes.fromhex("0081"))


async def wait_for_message(procs: Processes, text: str) -> None:
    with anyio.fail_after(GIVE_UP_WAIT):
        while text not in procs.stderr_tail("knxd"):  # noqa: ASYNC110
            await anyio.sleep(0.02)


async def wait_until_stuck(procs: Processes) -> None:
    """The interface is paused, but the USB device buffers some requests. Wait until one is stuck.

    knxd reports this after a second. It gives up half a second later.
    """
    await wait_for_message(procs, "SendError timeout")


async def wait_for_exit(procs: Processes) -> int:
    with anyio.fail_after(GIVE_UP_WAIT):
        return await procs.process("knxd").wait()


def assert_no_receive_after_stop(tmp_path: Path) -> None:
    """knxd doesn't wait for more data when it has decided to stop.

    Real interfaces may never send anything again, and knxd would hang. The HID gadget hides
    this because it sends an empty packet after each report.
    """
    trace = (tmp_path / "knxd.out").read_text(errors="replace")
    _, stopping, rest = trace.partition("Close G")
    assert stopping
    assert "StartRecv" in trace
    assert "StartRecv" not in rest
