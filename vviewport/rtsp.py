"""The start of an RTSP connection: everything until the video comes. Then the connection goes to vvplay."""

from __future__ import annotations

import asyncio
import base64
import re
import socket
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlsplit

ANNEX_B = b"\0\0\0\1"


@dataclass
class Stream:
    """A camera connection. The answer to PLAY, and the video after it, are still in the socket."""

    sock: socket.socket
    url: str
    sets: bytes = b""  # the parameter sets of H.264 from the description, each with a start code
    channel: int = 0  # of the video in the connection
    session: str = ""
    timeout: int = 60  # seconds until the server forgets a client that says nothing
    can: set = field(default_factory=set)
    seq: int = 0
    _alive: Optional[asyncio.TimerHandle] = None

    def request(self, method: str, url: str = "", head: str = "") -> bytes:
        self.seq += 1
        session = f"Session: {self.session}\r\n" if self.session else ""
        return (f"{method} {url or self.url} RTSP/1.0\r\nCSeq: {self.seq}\r\nUser-Agent: vviewport\r\n"
                f"{session}{head}\r\n").encode()

    def keep_alive(self) -> None:
        self._alive = asyncio.get_running_loop().call_later(max(5, self.timeout / 2), self._say_hello)

    def _say_hello(self) -> None:
        self._send("GET_PARAMETER" if "GET_PARAMETER" in self.can else "OPTIONS")
        self.keep_alive()

    def _send(self, method: str) -> None:
        try:
            self.sock.send(self.request(method))
        except OSError:
            pass  # vvplay reads the other direction, and says when the connection is gone

    def close(self) -> None:
        if self._alive:
            self._alive.cancel()
        if self.session:
            self._send("TEARDOWN")
        self.sock.close()


async def connect(url: str) -> Stream:
    """Ask for the H.264 video of this address, over TCP. Raises OSError or ValueError when that does not work."""
    parts = urlsplit(url)
    if parts.scheme != "rtsp":
        raise ValueError(f"{parts.scheme}:// is not possible on this screen. In api mode, set rtsps = false")
    loop = asyncio.get_running_loop()
    kind, *_, address = (await loop.getaddrinfo(parts.hostname, parts.port or 554, type=socket.SOCK_STREAM))[0]
    stream = Stream(socket.socket(kind, socket.SOCK_STREAM), url)
    try:
        stream.sock.setblocking(False)
        await loop.sock_connect(stream.sock, address)
        head, _ = await _ask(stream, "OPTIONS")
        stream.can = {m.strip().upper() for m in head.get("public", "").split(",")}
        head, body = await _ask(stream, "DESCRIBE", head="Accept: application/sdp\r\n")
        stream.url = head.get("content-base") or head.get("content-location") or url
        control, stream.sets = _video(body)
        track = control if control.startswith("rtsp://") else f"{stream.url.rstrip('/')}/{control}" if control else stream.url
        head, _ = await _ask(stream, "SETUP", track, "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n")
        channel = re.search(r"interleaved=(\d+)", head.get("transport", ""))
        stream.channel = int(channel[1]) if channel else 0
        session, _, rest = head.get("session", "").partition(";")
        stream.session = session.strip()
        timeout = re.search(r"timeout=(\d+)", rest)
        stream.timeout = int(timeout[1]) if timeout else 60
        await loop.sock_sendall(stream.sock, stream.request("PLAY", head="Range: npt=0.000-\r\n"))
        stream.keep_alive()
        return stream
    except BaseException:
        stream.sock.close()
        raise


async def _ask(stream: Stream, method: str, url: str = "", head: str = "") -> tuple[dict, str]:
    loop, got = asyncio.get_running_loop(), b""
    await loop.sock_sendall(stream.sock, stream.request(method, url, head))

    async def more() -> bytes:
        data = await loop.sock_recv(stream.sock, 4096)
        if not data or len(got) > 65536:
            raise ConnectionError(f"the server ended the connection at {method}")
        return data

    while b"\r\n\r\n" not in got:
        got += await more()
    top, _, body = got.partition(b"\r\n\r\n")
    first, *lines = top.decode("utf-8", "replace").split("\r\n")
    answer = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in lines)}
    if first.split()[1:2] != ["200"]:
        raise ConnectionError(f"the server refused {method}: {first}")
    while len(body) < int(answer.get("content-length") or 0):
        got = body
        body += await more()
    return answer, body.decode("utf-8", "replace")


def _video(sdp: str) -> tuple[str, bytes]:
    """The address and the parameter sets of the first H.264 video in the description."""
    for media in re.split(r"^m=", sdp, flags=re.M)[1:]:
        if media.startswith("video") and re.search(r"^a=rtpmap:\d+ H264/", media, re.M | re.I):
            control = re.search(r"^a=control:(\S+)", media, re.M)
            sets = re.search(r"sprop-parameter-sets=([^;\s]+)", media)
            return (control[1] if control and control[1] != "*" else "",
                    b"".join(ANNEX_B + base64.b64decode(s) for s in sets[1].split(",") if s) if sets else b"")
    raise ValueError("the stream has no H.264 video")
