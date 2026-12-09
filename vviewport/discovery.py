"""Ubiquiti discovery on UDP 10001, answering as a UP Viewport.

Protect (and the UniFi gateway) send a 4-byte query 01 00 00 00 to 255.255.255.255:10001 and
to the multicast group 233.89.188.1:10001 about every 10 seconds. Each device answers by unicast
with a TLV list. Field order and values follow a real Viewport's frames
(Silvenga/unifi-viewport-sdk spec/discovery.md).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import struct
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

from .config import is_private_ipv4

LOG = logging.getLogger(__name__)

PORT = 10001
MCAST_GROUP = "233.89.188.1"
QUERY = b"\x01\x00\x00\x00"
SIGNAL_CONST = 0x00011F90  # constant on the real device, purpose unknown
DEFAULT_CRED_BITS = 0x03  # bit 0 = ubnt/ubnt, bit 1 = ui/ui


@dataclass
class Identity:
    mac: str  # 12 hex chars
    ip: str
    firmware_string: str
    hostname: str
    platform: str
    sysid: int
    anonymous_id: str
    guid: str
    started: float  # time.monotonic() at start
    adopted: Callable[[], bool]
    controller_id_hex: Callable[[], Optional[str]]


def _tlv(kind: int, value: bytes) -> bytes:
    return struct.pack(">BH", kind, len(value)) + value


def build_response(ident: Identity, *, uptime: Optional[int] = None) -> bytes:
    mac = bytes.fromhex(ident.mac)
    ip = ipaddress.IPv4Address(ident.ip).packed
    up = int(time.monotonic() - ident.started) if uptime is None else uptime
    adopted = ident.adopted()
    parts = [
        _tlv(0x01, mac),
        _tlv(0x02, mac + ip),
        _tlv(0x03, ident.firmware_string.encode()),
        _tlv(0x0A, struct.pack(">I", max(0, min(up, 0xFFFFFFFF)))),
        _tlv(0x0B, ident.hostname.encode()[:63]),
        _tlv(0x0C, ident.platform.encode()[:63]),
        _tlv(0x17, struct.pack(">I", 0 if adopted else 1)),
        _tlv(0x2C, bytes([DEFAULT_CRED_BITS])),
        # The real frame carries 0x80E9 for sysid 0xE980: the two bytes are swapped.
        _tlv(0x10, struct.pack("<H", ident.sysid)),
        _tlv(0x0F, struct.pack(">I", SIGNAL_CONST)),
        _tlv(0x20, ident.anonymous_id.encode()),
        _tlv(0x2B, uuid.UUID(ident.guid).bytes),
    ]
    cid = ident.controller_id_hex()
    if adopted and cid:
        parts.append(_tlv(0x26, bytes.fromhex(cid)))
    payload = b"".join(parts)
    return struct.pack(">BBH", 1, 0, len(payload)) + payload


def parse_tlvs(frame: bytes) -> list[tuple[int, bytes]]:
    """Decode a discovery frame into (type, value) pairs. Used by tests and the 'probe' command."""
    ver, cmd, length = struct.unpack_from(">BBH", frame)
    if ver != 1 or len(frame) != 4 + length:
        raise ValueError("not a v1 discovery frame")
    out, off = [], 4
    while off < len(frame):
        kind, ln = struct.unpack_from(">BH", frame, off)
        off += 3
        out.append((kind, frame[off : off + ln]))
        off += ln
    return out


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self, ident: Identity) -> None:
        self.ident = ident
        self.transport: Optional[asyncio.DatagramTransport] = None
        self.queries = 0
        self.replies = 0

    def connection_made(self, transport):  # type: ignore[override]
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:  # type: ignore[override]
        if data != QUERY or self.transport is None:
            return  # the real device ignores anything but an empty CMD_INFO query
        if not (is_private_ipv4(addr[0]) or addr[0].startswith("127.")):  # loopback: for "vviewport probe"
            return
        self.queries += 1
        try:
            self.transport.sendto(build_response(self.ident), addr)
            self.replies += 1
            LOG.debug("Discovery reply to %s:%d", addr[0], addr[1])
        except OSError as exc:
            LOG.warning("Discovery reply to %s failed: %s", addr[0], exc)


class DiscoveryService:
    def __init__(self, ident: Identity, port: int = PORT, announce_to: Optional[tuple[str, int]] = None) -> None:
        self.ident = ident
        self.port = port
        self.announce_to = announce_to
        self._proto: Optional[_Protocol] = None
        self._announce_task: Optional[asyncio.Task] = None

    async def start(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", self.port))
        for iface in (self.ident.ip, "0.0.0.0"):
            try:
                mreq = socket.inet_aton(MCAST_GROUP) + socket.inet_aton(iface)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                break
            except OSError:
                continue
        sock.setblocking(False)
        loop = asyncio.get_running_loop()
        _, proto = await loop.create_datagram_endpoint(lambda: _Protocol(self.ident), sock=sock)
        self._proto = proto  # type: ignore[assignment]
        LOG.info("Discovery listening on UDP %d as %s %s (%s)", self.port, self.ident.platform,
                 self.ident.ip, self.ident.mac)
        if self.announce_to:
            self._announce_task = asyncio.create_task(self._announce_loop())

    async def _announce_loop(self) -> None:
        """Keystone's trick for a Protect on another VLAN: push our reply straight to its socket."""
        assert self.announce_to is not None
        while True:
            if not self.ident.adopted() and self._proto and self._proto.transport:
                try:
                    host = socket.gethostbyname(self.announce_to[0])
                    self._proto.transport.sendto(build_response(self.ident), (host, self.announce_to[1]))
                except OSError as exc:
                    LOG.warning("Announce to %s failed: %s", self.announce_to, exc)
            await asyncio.sleep(30)

    def stats(self) -> dict:
        p = self._proto
        return {"queries": p.queries if p else 0, "replies": p.replies if p else 0}

    async def stop(self) -> None:
        if self._announce_task:
            self._announce_task.cancel()
        if self._proto and self._proto.transport:
            self._proto.transport.close()
