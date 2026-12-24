"""Opening an EMI1 interface: knxd must notice when it doesn't enter link layer mode.

An interface may lose messages for some time after knxd has closed or opened it, among
them the settings that knxd writes. It then accepts everything but never delivers a telegram.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
import pytest

from eibd_wire import EIB_GROUP_PACKET, message, open_group_socket  # ty: ignore[import-not-found]
from usb_checks import (
    GIVE_UP_WAIT,
    LOOPBACK,
    RETRY,
    TRACE,
    WAIT,
    assert_no_receive_after_stop,
    assert_works,
    wait_for_exit,
    wait_for_message,
    wait_until_stuck,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from usb_interface import Emi1Interface

    from ..conftest import Processes

    Start = Callable[..., Awaitable[int]]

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


# Programming mode and parity; user program and download mode
@pytest.mark.parametrize("status_flags", [0x00, 0x81, 0x60])
async def test_settings_are_read_back(interface: Emi1Interface, start: Start, status_flags: int) -> None:
    interface.status_flags = status_flags
    port = await start()
    await interface.wait_for(5)
    assert interface.requests == CLEAR + SET_MODE
    await assert_works(port, interface)


async def test_address_table_is_already_clear(interface: Emi1Interface, start: Start) -> None:
    interface.memory[ADDRESS_TABLE] = 0
    port = await start()
    await interface.wait_for(3)
    assert interface.requests == OPEN
    await assert_works(port, interface)


async def test_lost_mode_is_set_again(interface: Emi1Interface, start: Start) -> None:
    interface.lose = {STATUS: 2}
    port = await start()
    await interface.wait_for(11)
    assert interface.requests == CLEAR + SET_MODE + OPEN * 2
    await assert_works(port, interface)


async def test_lost_address_table_is_cleared_again(interface: Emi1Interface, start: Start) -> None:
    interface.lose = {ADDRESS_TABLE: 2}
    port = await start()
    await interface.wait_for(11)
    assert interface.requests == CLEAR * 3 + SET_MODE
    await assert_works(port, interface)


async def test_address_table_that_stays_is_a_warning(interface: Emi1Interface, start: Start, procs: Processes) -> None:
    interface.lose = {ADDRESS_TABLE: 100}
    await start()
    await wait_for_message(procs, "address table is clear")
    assert interface.requests == CLEAR * MAX_TABLE_WRITES + SET_MODE


async def test_replies_for_another_address(interface: Emi1Interface, start: Start) -> None:
    interface.noise = True
    interface.lose = {STATUS: 1}
    port = await start()
    await interface.wait_for(8)
    assert interface.requests == CLEAR + SET_MODE + OPEN
    await assert_works(port, interface)


async def test_slow_replies(interface: Emi1Interface, start: Start) -> None:
    """The first reply of a Busch-Jaeger interface takes this long."""
    interface.reply_delay = 1.25
    port = await start()
    await interface.wait_for(5)
    await anyio.sleep(interface.reply_delay)
    assert interface.requests == CLEAR + SET_MODE
    await assert_works(port, interface)


async def test_very_slow_replies(interface: Emi1Interface, start: Start) -> None:
    """Replies are used even if they arrive after knxd has asked again."""
    interface.memory[ADDRESS_TABLE] = 0
    interface.reply_delay = 2.0
    port = await start()
    await interface.wait_for_link_layer()
    await anyio.sleep(5)
    await assert_works(port, interface)


@pytest.mark.parametrize("deaf_time", [0.5, 1.5, 4.0])
async def test_messages_lost_after_opening(interface: Emi1Interface, start: Start, deaf_time: float) -> None:
    """The interface loses everything for some time after knxd has selected EMI1."""
    interface.deaf_time = deaf_time
    port = await start()
    await interface.wait_for_link_layer()
    await anyio.sleep(0.5)
    await assert_works(port, interface)


async def test_restart_while_the_interface_restarts(interface: Emi1Interface, start: Start, procs: Processes) -> None:
    """knxd is restarted; the interface needs longer to restart than knxd does."""
    interface.restart_time = 2.5
    await start()
    await interface.wait_for(2)
    await procs.stop_all()
    assert interface.requests[-1] == SET_RESET
    port = await start()
    await interface.wait_for_link_layer()
    await anyio.sleep(1)
    await assert_works(port, interface)


async def test_wrong_mode_is_an_error(interface: Emi1Interface, start: Start, procs: Processes, tmp_path: Path) -> None:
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
    interface: Emi1Interface, start: Start, procs: Processes
) -> None:
    """The mode is checked even if the interface doesn't let knxd read its address table."""
    interface.lose = {STATUS: 100}
    interface.no_reply_for = ADDRESS_TABLE
    await start()
    assert await wait_for_exit(procs) != 0
    assert interface.requests.count(SET_ADDRESS_TABLE) == 1
    assert "does not enter link layer mode" in procs.stderr_tail("knxd")


async def test_no_reply_is_a_warning(interface: Emi1Interface, start: Start, procs: Processes) -> None:
    interface.replies = False
    port = await start()
    await wait_for_message(procs, "does not reply")
    assert interface.requests.count(SET_ADDRESS_TABLE) == 1
    await assert_works(port, interface)


async def test_status_cannot_be_read(interface: Emi1Interface, start: Start, procs: Processes) -> None:
    interface.no_reply_for = STATUS
    port = await start()
    await wait_for_message(procs, "does not reply")
    assert interface.requests.count(SET_ADDRESS_TABLE) == 1
    await assert_works(port, interface)


async def test_no_reply_any_more_is_an_error(interface: Emi1Interface, start: Start, procs: Processes) -> None:
    """The interface has told its status before, so it isn't one that never does."""
    await start()
    await interface.wait_for(5)
    interface.replies = False
    await interface.report_connected()
    assert await wait_for_exit(procs) != 0
    assert "does not reply any more" in procs.stderr_tail("knxd")


async def test_no_reply_is_in_time_for_the_retry_filter(
    interface: Emi1Interface, start: Start, procs: Processes
) -> None:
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


async def test_verify_can_be_switched_off(interface: Emi1Interface, start: Start) -> None:
    interface.replies = False
    port = await start("verify-open = false")
    await interface.wait_for(2)
    assert interface.requests == [SET_ADDRESS_TABLE, SET_LINK_LAYER]
    await assert_works(port, interface)


async def test_connected_report_opens_again(interface: Emi1Interface, start: Start) -> None:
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


async def test_stop_while_waiting(interface: Emi1Interface, start: Start, procs: Processes) -> None:
    interface.replies = False
    await start()
    await interface.wait_for(1)
    process = procs.process("knxd")
    process.terminate()
    with anyio.fail_after(WAIT):
        assert await process.wait() == 0
    assert interface.requests == [GET_ADDRESS_TABLE, SET_RESET]


async def test_stop_while_sending(interface: Emi1Interface, start: Start, procs: Processes) -> None:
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
    interface: Emi1Interface, start: Start, procs: Processes, reset: bool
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


@pytest.mark.parametrize("action", ["unplug", "usb_reset"])
async def test_interface_lost_while_waiting(
    interface: Emi1Interface, start: Start, procs: Processes, action: str
) -> None:
    interface.replies = False
    await start()
    await interface.wait_for(1)
    getattr(interface, action)()
    assert await wait_for_exit(procs) != 0


async def test_interface_lost_while_detecting_its_type(interface: Emi1Interface, start: Start) -> None:
    interface.tells_type = False
    port = await start(*RETRY, "retry-delay = 1")
    await anyio.sleep(0.5)
    interface.usb_reset()
    interface.tells_type = True
    await interface.wait_for_link_layer()
    await anyio.sleep(0.5)
    await assert_works(port, interface)


async def test_interface_lost_while_sending(interface: Emi1Interface, start: Start, procs: Processes) -> None:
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
    await interface.wait_for_link_layer()
    await anyio.sleep(0.5)
    await assert_works(port, interface)


@pytest.mark.parametrize("reset", [False, True])
async def test_retry_after_a_stuck_request(
    interface: Emi1Interface, start: Start, procs: Processes, reset: bool
) -> None:
    """The interface gets stuck, thus the link goes down. It works again when knxd retries."""
    interface.pause_after = 1
    port = await start(*RETRY, "retry-delay = 1")
    await wait_until_stuck(procs)
    if reset:
        # The link goes down at once, before the timeout of the stuck request
        await interface.report_reset()
    await anyio.sleep(1)
    interface.resume()
    await interface.wait_for_link_layer()
    await anyio.sleep(3)
    await assert_works(port, interface)
