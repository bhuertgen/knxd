"""USB interfaces: opening and closing them, and what happens when they fail.

This applies to all protocols. test_emi1.py checks the details of opening an EMI1 interface.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
import pytest

from eibd_wire import open_group_socket  # ty: ignore[import-not-found]
from usb_checks import (
    GIVE_UP_WAIT,
    LOOPBACK,
    RETRY,
    SEND,
    TRACE,
    WAIT,
    assert_no_receive_after_stop,
    assert_works,
    wait_for_exit,
    wait_for_message,
)
from usb_interface import (
    BUFFERS,
    EMI2_BUSMONITOR,
    CemiInterface,
    Emi1Interface,
    Emi2Interface,
    Interface,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from ..conftest import Processes

    Start = Callable[..., Awaitable[int]]

KINDS = {"EMI1": Emi1Interface, "EMI2": Emi2Interface, "CEMI": CemiInterface}


@pytest.fixture(params=list(KINDS.values()), ids=list(KINDS))
def kind(request: pytest.FixtureRequest) -> type[Interface]:
    return request.param


async def stop(procs: Processes) -> None:
    """knxd terminates in time, and without an error."""
    process = procs.process("knxd")
    process.terminate()
    with anyio.fail_after(WAIT):
        assert await process.wait() == 0


async def start_and_get_stuck(interface: Interface, start: Start, *options: str) -> int:
    """Start knxd. The first request to open the interface is stuck in the USB device."""
    interface.paused = True
    port = await start(*options)
    # knxd asks for the type every second, which fills the buffers
    await anyio.sleep(BUFFERS - 0.5)
    await interface.report_type()
    # The message that selects the type is stuck now. Make room for it.
    await anyio.sleep(0.2)
    await interface.read_one()
    await anyio.sleep(0.2)
    assert interface.requests == []
    interface.tells_type = False  # nobody would read the replies to the old requests
    return port


async def test_open_and_close(interface: Interface, start: Start, procs: Processes) -> None:
    port = await start()
    await interface.wait_for(len(interface.OPEN))
    assert interface.requests == interface.OPEN
    await assert_works(port, interface)
    interface.requests.clear()
    await stop(procs)
    await interface.wait_for(0)
    assert interface.requests == interface.CLOSE
    assert "transfer was still being processed" not in procs.stderr_tail("knxd")  # from libusb


@pytest.mark.parametrize("name", [False, True])
async def test_version_option(interface: Interface, start: Start, name: bool) -> None:
    """knxd doesn't ask for the type if the configuration tells."""
    interface.tells_type = False
    version = next(k for k, v in KINDS.items() if isinstance(interface, v)) if name else interface.EMI
    port = await start(f"version = {version}")
    await interface.wait_for(len(interface.OPEN))
    assert interface.requests == interface.OPEN
    await assert_works(port, interface)


async def test_send_retries_option(interface: Interface, start: Start, procs: Processes) -> None:
    interface.confirms = False
    port = await start("send-retries = 1", "send-timeout = 200")
    await interface.wait_for(len(interface.OPEN))
    interface.requests.clear()
    async with await anyio.connect_tcp(LOOPBACK, port) as client:
        await client.send(open_group_socket(0) + SEND)
        await wait_for_message(procs, "No confirm, packet discarded")
    assert [r[0] for r in interface.requests] == [0x11, 0x11]


async def test_monitor_option(interface: Interface, start: Start, procs: Processes) -> None:
    await start("monitor = true")
    if isinstance(interface, CemiInterface):  # not supported
        assert await wait_for_exit(procs) != 0
        return
    await interface.wait_for(1)
    if isinstance(interface, Emi2Interface):
        assert interface.mode == EMI2_BUSMONITOR
    else:
        assert interface.requests == [bytes.fromhex("4601006090")]
    await stop(procs)
    await interface.wait_for(0)
    assert interface.requests[-1:] == interface.CLOSE


@pytest.mark.parametrize("opened", [False, True])
@pytest.mark.parametrize("action", ["unplug", "usb_reset"])
async def test_lost_interface_is_an_error(
    interface: Interface, start: Start, procs: Processes, action: str, opened: bool
) -> None:
    """knxd terminates, so that systemd can start it again."""
    if opened:
        port = await start()
        await interface.wait_for(len(interface.OPEN))
        await assert_works(port, interface)
    else:
        await start_and_get_stuck(interface, start)
    getattr(interface, action)()
    assert await wait_for_exit(procs) != 0
    assert "timed out" not in procs.stderr_tail("knxd")  # that would be the stuck request


async def test_reset_report_is_an_error(interface: Interface, start: Start, procs: Processes, tmp_path: Path) -> None:
    await start(*TRACE)
    await interface.wait_for(len(interface.OPEN))
    await interface.report_reset()
    assert await wait_for_exit(procs) != 0
    assert_no_receive_after_stop(tmp_path)
    assert "interface has been reset" in (tmp_path / "knxd.err").read_text(errors="replace")


@pytest.mark.parametrize("version", ["", "version = {}"])
async def test_reopened_after_usb_reset(interface: Interface, start: Start, procs: Processes, version: str) -> None:
    """The interface has forgotten the EMI type, so knxd must select it again."""
    port = await start(version.format(interface.EMI), *RETRY, "retry-delay = 1")
    await interface.wait_for(len(interface.OPEN))
    interface.requests.clear()
    interface.usb_reset()
    await wait_for_message(procs, "retrying")
    await interface.wait_for(1)
    await interface.wait_for_link_layer()
    await anyio.sleep(0.5)
    assert interface.selected == interface.EMI
    await assert_works(port, interface)


async def test_connected_report(interface: Interface, start: Start) -> None:
    """The interface is connected to the bus again. Its settings may be lost, so knxd opens it again."""
    port = await start()
    await interface.wait_for(len(interface.OPEN))
    interface.requests.clear()
    await interface.report_connected()
    await interface.wait_for(1)
    assert interface.requests[-1] == interface.OPEN[-1]
    await assert_works(port, interface)


async def test_connected_report_while_waiting_for_a_confirmation(
    interface: Interface, start: Start, procs: Processes
) -> None:
    """The telegram may be lost, so knxd repeats it when it has opened the interface again."""
    interface.confirms = False
    port = await start("send-timeout = 1500")
    await interface.wait_for(len(interface.OPEN))
    interface.requests.clear()
    async with await anyio.connect_tcp(LOOPBACK, port) as client:
        await client.send(open_group_socket(0) + SEND)
        await interface.wait_for(1)
        interface.confirms = True
        await interface.report_connected()
        await interface.wait_for(3)
    first, *opening, last = interface.requests
    assert first[0] == 0x11
    assert last == first
    assert [r for r in opening if r[0] == 0x11] == []
    assert opening[-1] == interface.OPEN[-1]
    await anyio.sleep(1.5)
    assert interface.requests[-1] is last
    assert "spurious" not in procs.stderr_tail("knxd")
    await assert_works(port, interface)


async def test_late_confirmation_after_connected_report(interface: Interface, start: Start) -> None:
    """The interface hasn't lost the telegram, so knxd must not repeat it."""
    interface.confirms = False
    port = await start("send-timeout = 1500")
    await interface.wait_for(len(interface.OPEN))
    interface.requests.clear()
    interface.reply_delay = 0.3
    async with await anyio.connect_tcp(LOOPBACK, port) as client:
        await client.send(open_group_socket(0) + SEND)
        await interface.wait_for(1)
        interface.paused = True  # so that opening takes some time
        await interface.report_connected()
        await interface.reply(bytes([interface.L_DATA_CON]) + interface.requests[0][1:])
        await anyio.sleep(0.2)
        interface.reply_delay = 0
        interface.confirms = True
        interface.resume()
        await interface.wait_for_link_layer()
        await anyio.sleep(2)
    count = [r[0] for r in interface.requests].count(0x11)
    if isinstance(interface, Emi2Interface):  # no replies, so it is open before the confirmation arrives
        assert count <= 2
    else:
        assert count == 1
    await assert_works(port, interface)


async def test_connected_report_while_a_telegram_is_stuck(interface: Interface, start: Start, procs: Processes) -> None:
    """knxd opens the interface again when the telegram has been sent, not before."""
    port = await start("send-timeout = 800")
    await interface.wait_for(len(interface.OPEN))
    interface.paused = True
    async with await anyio.connect_tcp(LOOPBACK, port) as client:
        await client.send(open_group_socket(0) + SEND * 2)
        await wait_for_message(procs, "No confirm, packet discarded")
        await anyio.sleep(0.1)
        await interface.report_connected()
        await anyio.sleep(0.1)
        interface.requests.clear()
        interface.resume()
        await interface.wait_for(BUFFERS + 2)
        await anyio.sleep(1)
    # The four attempts for the first telegram, and the second one. That's only
    # repeated if the interface is open before the confirmation arrives.
    assert [r[0] for r in interface.requests[: BUFFERS + 1]] == [0x11] * (BUFFERS + 1)
    opening = interface.requests[BUFFERS + 1 :]
    if opening[-1][0] == 0x11:
        opening.pop()
    assert opening[-1] == interface.OPEN[-1]
    assert 0x11 not in [r[0] for r in opening]
    await assert_works(port, interface)


async def test_telegram_after_connected_report(interface: Interface, start: Start, procs: Processes) -> None:
    """A telegram must wait until the interface is open again."""
    port = await start()
    await interface.wait_for(len(interface.OPEN))
    interface.requests.clear()
    interface.reply_delay = 0.3
    async with await anyio.connect_tcp(LOOPBACK, port) as client:
        await client.send(open_group_socket(0))
        await anyio.sleep(0.2)
        await interface.report_connected()
        await anyio.sleep(0.1)
        await client.send(SEND * 2)
        with anyio.fail_after(WAIT):
            while [r[0] for r in interface.requests].count(0x11) < 2:  # noqa: ASYNC110
                await anyio.sleep(0.02)
        await interface.wait_for(0)
    assert [r[0] for r in interface.requests[-2:]] == [0x11, 0x11]
    assert interface.requests[-3] == interface.OPEN[-1]
    assert "spurious" not in procs.stderr_tail("knxd")
    interface.reply_delay = 0
    await assert_works(port, interface)


async def test_stop_while_sending_a_telegram(interface: Interface, start: Start, procs: Processes) -> None:
    """knxd closes the interface when the telegram has been sent."""
    port = await start("send-timeout = 800")
    await interface.wait_for(len(interface.OPEN))
    interface.paused = True
    async with await anyio.connect_tcp(LOOPBACK, port) as client:
        await client.send(open_group_socket(0) + SEND * 2)
        await wait_for_message(procs, "No confirm, packet discarded")
        await anyio.sleep(0.1)
        process = procs.process("knxd")
        process.terminate()
        await anyio.sleep(0.1)
        interface.requests.clear()
        # The USB device forgets what it has buffered when knxd closes it, so read that quickly
        interface.confirms = False
        interface.resume()
        with anyio.fail_after(WAIT):
            assert await process.wait() == 0
    await interface.wait_for(0)
    if interface.CLOSE:  # otherwise knxd just cancels the telegram
        assert interface.requests[BUFFERS + 1 :] == interface.CLOSE


async def test_connected_report_while_detecting_the_type(interface: Interface, start: Start) -> None:
    """The link isn't up yet; telegrams must wait."""
    interface.tells_type = False
    port = await start()
    await anyio.sleep(0.2)
    await interface.report_connected()
    async with await anyio.connect_tcp(LOOPBACK, port) as client:
        await client.send(open_group_socket(0) + SEND)
        await anyio.sleep(0.2)
        await interface.report_type()
        await interface.wait_for(len(interface.OPEN) + 1)
    assert [r[0] for r in interface.requests] == [r[0] for r in interface.OPEN] + [0x11]


async def test_connected_report_while_opening(interface: Interface, start: Start, procs: Processes) -> None:
    port = await start_and_get_stuck(interface, start)
    await interface.report_connected()
    await anyio.sleep(0.1)
    assert procs.process("knxd").returncode is None
    interface.resume()
    await interface.wait_for(len(interface.OPEN))
    assert interface.type_requests == BUFFERS
    await assert_works(port, interface)


@pytest.mark.parametrize("resume", [False, True])
async def test_stop_while_opening(interface: Interface, start: Start, procs: Processes, resume: bool) -> None:
    await start_and_get_stuck(interface, start)
    process = procs.process("knxd")
    process.terminate()
    await anyio.sleep(0.1)
    if resume:
        interface.resume()
    with anyio.fail_after(WAIT):
        assert await process.wait() == 0
    if resume and interface.CLOSE:  # otherwise knxd just cancels the request
        await interface.wait_for(0)
        assert interface.type_requests == BUFFERS
        assert interface.requests == [interface.OPEN[0], *interface.CLOSE]


async def test_stop_while_closing_is_stuck(interface: Interface, start: Start, procs: Processes) -> None:
    port = await start("send-timeout = 500")
    await interface.wait_for(len(interface.OPEN))
    interface.paused = True
    async with await anyio.connect_tcp(LOOPBACK, port) as client:
        # knxd repeats this three times, which fills the buffers
        await client.send(open_group_socket(0) + SEND)
        await wait_for_message(procs, "No confirm, packet discarded")
        await stop(procs)
    if interface.CLOSE:
        assert "SendError timeout" in procs.stderr_tail("knxd")


@pytest.mark.parametrize("reset", [False, True])
async def test_stop_while_a_telegram_is_stuck(
    interface: Interface, start: Start, procs: Processes, reset: bool
) -> None:
    port = await start("send-timeout = 500")
    await interface.wait_for(len(interface.OPEN))
    interface.paused = True
    async with await anyio.connect_tcp(LOOPBACK, port) as client:
        await client.send(open_group_socket(0) + SEND * 2)
        await wait_for_message(procs, "No confirm, packet discarded")
        await anyio.sleep(0.1)
        process = procs.process("knxd")
        process.terminate()
        if reset:
            await interface.report_reset()
        with anyio.fail_after(WAIT):
            assert await process.wait() == 0


async def test_interface_lost_while_opening(interface: Interface, start: Start, procs: Processes) -> None:
    """Timeouts of the first attempt must not count as errors while knxd waits for the next one."""
    port = await start_and_get_stuck(interface, start, *RETRY, "retry-delay = 4")
    interface.usb_reset()
    interface.resume()
    await wait_for_message(procs, "RecvError")
    await anyio.sleep(3.5)
    assert "timed out" not in procs.stderr_tail("knxd")
    with anyio.fail_after(GIVE_UP_WAIT):
        await interface.wait_for_link_layer()
    await interface.wait_for(len(interface.OPEN))
    await assert_works(port, interface)


async def test_missing_interface_is_an_error(interface: Interface, start: Start, procs: Processes) -> None:
    interface.unplug()
    await start(wait=False)
    assert await wait_for_exit(procs) != 0
