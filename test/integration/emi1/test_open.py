"""Opening an EMI1 interface: knxd must notice when it doesn't enter link layer mode.

An interface may lose messages for some time after knxd has closed or opened it, among
them the settings that knxd writes. It then accepts everything but never delivers a telegram.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream

from eibd_wire import EIB_GROUP_PACKET, EIB_OPEN_GROUPCON, message, open_group_socket  # ty: ignore[import-not-found]

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from ..conftest import Processes
    from .conftest import Interface

    Start = Callable[..., Awaitable[int]]

LOOPBACK = "127.0.0.1"
WAIT = 5.0
GIVE_UP_WAIT = 15.0
MIN_TRIES = 4

STATUS = 0x0060
ADDRESS_TABLE = 0x0116

# EMI1 messages
SET_ADDRESS_TABLE = bytes.fromhex("4601011600")
SET_LINK_LAYER = bytes.fromhex("4601006012")
SET_RESET = bytes.fromhex("46010060c0")
GET_STATUS = bytes.fromhex("4c010060")
GET_ADDRESS_TABLE = bytes.fromhex("4c010116")
# Clear the address table and check that. knxd only does this if it isn't clear already.
CLEAR = [GET_ADDRESS_TABLE, SET_ADDRESS_TABLE, GET_ADDRESS_TABLE]
SET_MODE = [SET_LINK_LAYER, GET_STATUS]
# One attempt to open the interface when the address table is clear
OPEN = [GET_ADDRESS_TABLE, *SET_MODE]
# The table is in the EEPROM
MAX_TABLE_WRITES = 3

# A_GroupValue_Write of 1 to group 1/2/3: from 1.1.50 on the bus, and as seen by a client
TELEGRAM = bytes.fromhex("bc11320a03e10081")
RECEIVED = message(EIB_GROUP_PACKET, bytes.fromhex("11320a030081"))


async def assert_works(port: int, interface: Interface) -> None:
    """Telegrams pass in both directions."""
    before = len(interface.requests)
    async with await anyio.connect_tcp(LOOPBACK, port) as client:
        replies = BufferedByteReceiveStream(client)
        await client.send(open_group_socket(0))
        with anyio.fail_after(WAIT):
            opened = message(EIB_OPEN_GROUPCON)
            assert await replies.receive_exactly(len(opened)) == opened
            await interface.telegram(TELEGRAM)
            # The HID gadget sends an empty packet after each report. knxd then handles the
            # report again, so the telegram may arrive twice.
            assert await replies.receive_exactly(len(RECEIVED)) == RECEIVED
        await client.send(message(EIB_GROUP_PACKET, bytes.fromhex("0a030081")))
        await interface.wait_for(before + 1)
    assert [r[0] for r in interface.requests[before:]] == [0x11]


async def wait_for_message(procs: Processes, text: str) -> None:
    with anyio.fail_after(GIVE_UP_WAIT):
        while text not in procs.stderr_tail("knxd"):  # noqa: ASYNC110
            await anyio.sleep(0.02)


async def wait_until_stuck(procs: Processes) -> None:
    """The interface is paused, but the USB device buffers some requests. Wait until one is stuck.

    knxd reports this after a second. It gives up half a second later.
    """
    await wait_for_message(procs, "SendError timeout")


# The USB driver's transfers, and when it stops. This writes a lot to stderr, too.
TRACE = ("debug = trace", "", "[trace]", "error-level = info", "trace-mask = 0x402")
RETRY = ("filters = retry", "", "[retry]", "may-fail = true", "max-retries = 0")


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


# Programming mode and parity; user program and download mode
@pytest.mark.parametrize("status_flags", [0x00, 0x81, 0x60])
async def test_settings_are_read_back(interface: Interface, start: Start, status_flags: int) -> None:
    interface.status_flags = status_flags
    port = await start()
    await interface.wait_for(5)
    assert interface.requests == CLEAR + SET_MODE
    await assert_works(port, interface)


async def test_address_table_is_already_clear(interface: Interface, start: Start) -> None:
    interface.memory[ADDRESS_TABLE] = 0
    port = await start()
    await interface.wait_for(3)
    assert interface.requests == OPEN
    await assert_works(port, interface)


async def test_lost_mode_is_set_again(interface: Interface, start: Start) -> None:
    interface.lose = {STATUS: 2}
    port = await start()
    await interface.wait_for(11)
    assert interface.requests == CLEAR + SET_MODE + OPEN * 2
    await assert_works(port, interface)


async def test_lost_address_table_is_cleared_again(interface: Interface, start: Start) -> None:
    interface.lose = {ADDRESS_TABLE: 2}
    port = await start()
    await interface.wait_for(11)
    assert interface.requests == CLEAR * 3 + SET_MODE
    await assert_works(port, interface)


async def test_address_table_that_stays_is_a_warning(interface: Interface, start: Start, procs: Processes) -> None:
    interface.lose = {ADDRESS_TABLE: 100}
    await start()
    await wait_for_message(procs, "address table is clear")
    assert interface.requests == CLEAR * MAX_TABLE_WRITES + SET_MODE


async def test_replies_for_another_address(interface: Interface, start: Start) -> None:
    interface.noise = True
    interface.lose = {STATUS: 1}
    port = await start()
    await interface.wait_for(8)
    assert interface.requests == CLEAR + SET_MODE + OPEN
    await assert_works(port, interface)


async def test_slow_replies(interface: Interface, start: Start) -> None:
    """The first reply of a Busch-Jaeger interface takes this long."""
    interface.reply_delay = 1.25
    port = await start()
    await interface.wait_for(5)
    await anyio.sleep(interface.reply_delay)
    assert interface.requests == CLEAR + SET_MODE
    await assert_works(port, interface)


async def test_very_slow_replies(interface: Interface, start: Start) -> None:
    """Replies are used even if they arrive after knxd has asked again."""
    interface.memory[ADDRESS_TABLE] = 0
    interface.reply_delay = 2.0
    port = await start()
    with anyio.fail_after(GIVE_UP_WAIT):
        while not interface.link_layer:  # noqa: ASYNC110
            await anyio.sleep(0.05)
    await anyio.sleep(5)
    await assert_works(port, interface)


@pytest.mark.parametrize("deaf_time", [0.5, 1.5, 4.0])
async def test_messages_lost_after_opening(interface: Interface, start: Start, deaf_time: float) -> None:
    """The interface loses everything for some time after knxd has selected EMI1."""
    interface.deaf_time = deaf_time
    port = await start()
    with anyio.fail_after(GIVE_UP_WAIT):
        while not interface.link_layer:  # noqa: ASYNC110
            await anyio.sleep(0.05)
    await anyio.sleep(0.5)
    await assert_works(port, interface)


async def test_restart_while_the_interface_restarts(interface: Interface, start: Start, procs: Processes) -> None:
    """knxd is restarted; the interface needs longer to restart than knxd does."""
    interface.restart_time = 2.5
    await start()
    await interface.wait_for(2)
    await procs.stop_all()
    assert interface.requests[-1] == SET_RESET
    port = await start()
    with anyio.move_on_after(GIVE_UP_WAIT):
        while not interface.link_layer:  # noqa: ASYNC110
            await anyio.sleep(0.05)
    await anyio.sleep(1)
    await assert_works(port, interface)


async def test_wrong_mode_is_an_error(interface: Interface, start: Start, procs: Processes, tmp_path: Path) -> None:
    interface.lose = {STATUS: 100}
    await start(*TRACE)
    assert await wait_for_exit(procs) != 0
    tries = interface.requests.count(SET_LINK_LAYER)
    assert tries >= MIN_TRIES
    # When the time is up, the last attempt doesn't read the address table again
    before_last = CLEAR + SET_MODE + OPEN * (tries - 2)
    assert interface.requests in (before_last + OPEN, before_last + SET_MODE)
    errors = (tmp_path / "knxd.err").read_text(errors="replace")
    assert "does not enter link layer mode: status 2e instead of 12" in errors
    assert_no_receive_after_stop(tmp_path)


async def test_wrong_mode_is_an_error_without_address_table(
    interface: Interface, start: Start, procs: Processes
) -> None:
    """The mode is checked even if the interface doesn't let knxd read its address table."""
    interface.lose = {STATUS: 100}
    interface.no_reply_for = ADDRESS_TABLE
    await start()
    assert await wait_for_exit(procs) != 0
    assert interface.requests.count(SET_ADDRESS_TABLE) == 1
    assert "does not enter link layer mode" in procs.stderr_tail("knxd")


async def test_no_reply_is_a_warning(interface: Interface, start: Start, procs: Processes) -> None:
    interface.replies = False
    port = await start()
    await wait_for_message(procs, "does not reply")
    assert interface.requests.count(SET_ADDRESS_TABLE) == 1
    await assert_works(port, interface)


async def test_status_cannot_be_read(interface: Interface, start: Start, procs: Processes) -> None:
    interface.no_reply_for = STATUS
    port = await start()
    await wait_for_message(procs, "does not reply")
    assert interface.requests.count(SET_ADDRESS_TABLE) == 1
    await assert_works(port, interface)


async def test_no_reply_any_more_is_an_error(interface: Interface, start: Start, procs: Processes) -> None:
    """The interface has told its status before, so it isn't one that never does."""
    await start()
    await interface.wait_for(5)
    interface.replies = False
    await interface.report_connected()
    assert await wait_for_exit(procs) != 0
    assert "does not reply any more" in procs.stderr_tail("knxd")


async def test_no_reply_is_in_time_for_the_retry_filter(interface: Interface, start: Start, procs: Processes) -> None:
    """Opening the interface again takes less than the filter's default start-timeout."""
    interface.replies = False
    port = await start(*RETRY, "retry-delay = 1")
    await wait_for_message(procs, "does not reply")
    before = len(interface.requests)
    interface.usb_reset()
    await wait_for_message(procs, "RecvError")
    with anyio.fail_after(GIVE_UP_WAIT):
        while procs.stderr_tail("knxd").count("does not reply") < 2:  # noqa: ASYNC110
            await anyio.sleep(0.05)
    assert interface.requests[before:].count(SET_LINK_LAYER) == 1
    await assert_works(port, interface)


async def test_verify_can_be_switched_off(interface: Interface, start: Start) -> None:
    interface.replies = False
    port = await start("verify-open = false")
    await interface.wait_for(2)
    assert interface.requests == [SET_ADDRESS_TABLE, SET_LINK_LAYER]
    await assert_works(port, interface)


async def test_connected_report_opens_again(interface: Interface, start: Start) -> None:
    """The interface reports a (new) connection to the bus while knxd is waiting for a reply."""
    interface.replies = False
    port = await start()
    await interface.wait_for(1)
    interface.replies = True
    await interface.report_connected()
    # Without the report, knxd would still wait
    await interface.wait_for(6)
    assert interface.requests == [GET_ADDRESS_TABLE, *CLEAR, *SET_MODE]
    await assert_works(port, interface)


async def test_stop_while_waiting(interface: Interface, start: Start, procs: Processes) -> None:
    interface.replies = False
    await start()
    await interface.wait_for(1)
    process = procs.process("knxd")
    process.terminate()
    with anyio.fail_after(WAIT):
        assert await process.wait() == 0
    assert interface.requests == [GET_ADDRESS_TABLE, SET_RESET]


async def test_stop_while_sending(interface: Interface, start: Start, procs: Processes) -> None:
    """The interface doesn't accept a request when knxd is stopped, only later."""
    interface.replies = False  # nobody would read them
    interface.pause_after = 1
    await start()
    await wait_until_stuck(procs)
    process = procs.process("knxd")
    process.terminate()
    await anyio.sleep(0.1)
    interface.resume()
    with anyio.fail_after(WAIT):
        assert await process.wait() == 0
    await interface.wait_for(0)  # the interface may still have to read the last request
    assert interface.requests[-1] == SET_RESET


@pytest.mark.parametrize("reset", [False, True])
async def test_stop_while_the_interface_is_stuck(
    interface: Interface, start: Start, procs: Processes, reset: bool
) -> None:
    """The interface never accepts the request, and may even report a reset."""
    interface.pause_after = 1
    await start()
    await wait_until_stuck(procs)
    process = procs.process("knxd")
    process.terminate()
    if reset:
        await anyio.sleep(0.1)
        await interface.report_reset()
    with anyio.fail_after(WAIT):
        assert await process.wait() == 0


@pytest.mark.parametrize("opened", [False, True])
@pytest.mark.parametrize("action", ["unplug", "usb_reset"])
async def test_lost_interface_is_an_error(
    interface: Interface, start: Start, procs: Processes, action: str, opened: bool
) -> None:
    """knxd terminates, so that systemd can start it again."""
    interface.replies = opened
    port = await start()
    await interface.wait_for(5 if opened else 1)
    if opened:
        await assert_works(port, interface)
    getattr(interface, action)()
    assert await wait_for_exit(procs) != 0


async def test_reset_report_is_an_error(interface: Interface, start: Start, procs: Processes, tmp_path: Path) -> None:
    await start(*TRACE)
    await interface.wait_for(5)
    await interface.report_reset()
    assert await wait_for_exit(procs) != 0
    assert_no_receive_after_stop(tmp_path)


async def test_missing_interface_is_an_error(interface: Interface, start: Start, procs: Processes) -> None:
    interface.unplug()
    await start(wait=False)
    assert await wait_for_exit(procs) != 0


async def test_interface_lost_while_detecting_its_type(interface: Interface, start: Start) -> None:
    interface.tells_type = False
    port = await start(*RETRY, "retry-delay = 1")
    await anyio.sleep(0.5)
    interface.usb_reset()
    interface.tells_type = True
    with anyio.fail_after(GIVE_UP_WAIT):
        while not interface.link_layer:  # noqa: ASYNC110
            await anyio.sleep(0.05)
    await anyio.sleep(0.5)
    await assert_works(port, interface)


async def test_interface_lost_while_sending(interface: Interface, start: Start, procs: Processes) -> None:
    """The timeout for the telegram must not count as another error while knxd waits for the next attempt."""
    port = await start(*RETRY, "retry-delay = 4")
    await interface.wait_for(5)
    interface.memory[STATUS] = 0  # telegrams are not confirmed
    async with await anyio.connect_tcp(LOOPBACK, port) as client:
        await client.send(open_group_socket(0) + message(EIB_GROUP_PACKET, bytes.fromhex("0a030081")))
        await interface.wait_for(6)
    interface.usb_reset()
    await anyio.sleep(3)
    assert procs.process("knxd").returncode is None
    with anyio.fail_after(GIVE_UP_WAIT):
        while not interface.link_layer:  # noqa: ASYNC110
            await anyio.sleep(0.05)
    await anyio.sleep(0.5)
    await assert_works(port, interface)


@pytest.mark.parametrize("reset", [False, True])
async def test_retry_after_a_stuck_request(interface: Interface, start: Start, procs: Processes, reset: bool) -> None:
    """The interface gets stuck, thus the link goes down. It works again when knxd retries."""
    interface.pause_after = 1
    port = await start(*RETRY, "retry-delay = 1")
    await wait_until_stuck(procs)
    if reset:
        # The link goes down at once, before the timeout of the stuck request
        await interface.report_reset()
    await anyio.sleep(1)
    interface.resume()
    with anyio.fail_after(GIVE_UP_WAIT):
        while not interface.link_layer:  # noqa: ASYNC110
            await anyio.sleep(0.05)
    await anyio.sleep(3)
    await assert_works(port, interface)
