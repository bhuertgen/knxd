"""Connection-oriented transport (EIB_OPEN_T_CONNECTION) from an eibd client to a device.

An eibd client opens a transport connection to an individual address. A tunnel
client on the TCP tunnelling server plays the device: it sees what knxd puts on
the bus and answers in the device's name.
"""

from __future__ import annotations

import struct
from typing import TYPE_CHECKING

import anyio

from eibd_wire import EIB_APDU_PACKET, EIB_OPEN_T_CONNECTION, message, open_socket
from knxnet_transport import DEFAULT_WAIT, LOOPBACK, TcpEndpoint  # ty: ignore[import-not-found]
from knxnet_wire import L_DATA_IND, L_DATA_REQ, individual_address  # ty: ignore[import-not-found]
from tunnel_session import Session  # ty: ignore[import-not-found]

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from anyio.abc import SocketStream

    from ..conftest import Processes

DEVICE = individual_address(1, 1, 50)

# TPCI/APCI, as they appear in the cEMI frame after the length byte
T_CONNECT = bytes([0x80])
T_ACK_0 = bytes([0xC2])
DESCRIPTOR_READ = bytes([0x03, 0x00])  # A_DeviceDescriptor_Read, type 0
DESCRIPTOR_RESPONSE = bytes([0x03, 0x40, 0x10, 0x13])  # A_DeviceDescriptor_Response, mask 0x1013

CONFIG = """\
[main]
name = tconn-test
addr = 1.1.1
client-addrs = 1.1.200:4
connections = server,tcp,dummy
debug = debug

[debug]
error-level = info

[dummy]
driver = dummy

[server]
server = knxd_tcp
port = 0

[tcp]
server = tcptunsrv
port = 0
tunnel = tunnel

[tunnel]
"""


async def read_message(stream: SocketStream) -> bytes:
    """The next eibd message from knxd, framed like the result of `message()`."""
    data = b""
    with anyio.fail_after(DEFAULT_WAIT):
        while len(data) < 2 or len(data) < 2 + struct.unpack(">H", data[:2])[0]:
            data += await stream.receive()
    return data


def device_says(destination: int, tpdu: bytes) -> bytes:
    """cEMI L_Data.req from the device to an individual address (hop count 6)."""
    return bytes([L_DATA_REQ, 0, 0xB0, 0x60]) + struct.pack(">HH", DEVICE, destination) + bytes([len(tpdu) - 1]) + tpdu


async def on_bus(tunnel: Session) -> tuple[int, int, bytes]:
    """Next L_Data.ind on the tunnel: (source, destination, TPDU). L_Data.con frames are skipped."""
    while (cemi := await tunnel.next_cemi()) is not None:
        if cemi[0] == L_DATA_IND:
            assert cemi[1] == 0, "additional info is not expected"
            source, destination = struct.unpack(">HH", cemi[4:8])
            return source, destination, cemi[9:]
    raise AssertionError("nothing reached the tunnel")


async def test_t_connection_reads_a_device_descriptor(
    procs: Processes, tmp_path: Path, tool: Callable[[str], str]
) -> None:
    config = tmp_path / "knxd.ini"
    config.write_text(CONFIG)
    await procs.spawn("knxd", [tool("knxd"), str(config)])
    ports = await procs.wait_for_ports("knxd", ["server", "tcp"])

    bus = await TcpEndpoint.open(ports["tcp"])
    try:
        tunnel = await Session.connect(bus)
        async with await anyio.connect_tcp(LOOPBACK, ports["server"]) as client:
            await client.send(open_socket(EIB_OPEN_T_CONNECTION, DEVICE))
            assert (await read_message(client))[2:4] == struct.pack(">H", EIB_OPEN_T_CONNECTION)

            # Opening the connection puts a T_Connect on the bus.
            own, destination, tpdu = await on_bus(tunnel)
            assert (destination, tpdu) == (DEVICE, T_CONNECT)
            assert own not in {0, DEVICE}

            await client.send(message(EIB_APDU_PACKET, DESCRIPTOR_READ))
            assert await on_bus(tunnel) == (own, DEVICE, bytes([0x43, 0x00])), "T_Data_Connected seq 0"

            await tunnel.send_cemi(device_says(own, T_ACK_0))
            await tunnel.send_cemi(device_says(own, bytes([0x43, 0x40, 0x10, 0x13])))
            assert await read_message(client) == message(EIB_APDU_PACKET, DESCRIPTOR_RESPONSE)
            assert await on_bus(tunnel) == (own, DEVICE, T_ACK_0), "knxd acknowledges the response"
    finally:
        await bus.aclose()
