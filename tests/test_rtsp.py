"""The start of a camera connection (rtsp.py), against a server that says what each test wants."""

import asyncio

import pytest

from vviewport import rtsp

pytestmark = pytest.mark.asyncio

SDP = ("v=0\r\nm=audio 0 RTP/AVP 97\r\na=rtpmap:97 mpeg4-generic/16000\r\na=control:sound\r\n"
       "m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=fmtp:96 packetization-mode=1;sprop-parameter-sets=Z00AHw==,aO48gA==;x=1\r\n"
       "a=control:{control}\r\nm=video 0 RTP/AVP 98\r\na=rtpmap:98 H264/90000\r\na=control:second\r\n")


class Server:
    def __init__(self, control="trackID=2", sdp=SDP, refuse=None, base="", session="abc;timeout=20", silent=None, transport="interleaved=4-5"):
        self.__dict__.update(locals(), asked=[], ended=asyncio.Event())

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.client, "127.0.0.1", 0)
        self.url = f"rtsp://127.0.0.1:{self.server.sockets[0].getsockname()[1]}/yard?x=1"
        return self

    async def __aexit__(self, *_):
        self.server.close()

    async def client(self, reader, writer):
        try:
            while True:
                top, *head = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
                self.asked.append((top, {k.lower(): v for k, _, v in (h.partition(": ") for h in head if h)}))
                method, body, more = top.split()[0], "", ""
                if method == self.silent:
                    continue
                if method == "OPTIONS":
                    more = "Public: OPTIONS, DESCRIBE, SETUP, TEARDOWN, PLAY, GET_PARAMETER\r\n"
                if method == "DESCRIBE":
                    body = self.sdp.format(control=self.control.format(url=self.url))
                    more = f"Content-Type: application/sdp\r\nContent-Length: {len(body)}\r\n" + (f"Content-Base: {self.base}\r\n" if self.base else "")
                if method == "SETUP":
                    more = f"Transport: RTP/AVP/TCP;unicast;{self.transport}\r\nSession: {self.session}\r\n"
                first = "454 Session Not Found" if method == self.refuse else "200 OK"
                for part in (f"RTSP/1.0 {first}\r\nCSeq: {self.asked[-1][1]['cseq']}\r\n{more}", f"\r\n{body[:50]}", body[50:]):
                    writer.write(part.encode())
                    await asyncio.sleep(0.01)  # a long answer comes in pieces
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()
            self.ended.set()


async def test_connect_asks_for_the_video():
    async with Server() as server:
        stream = await rtsp.connect(server.url)
        assert await asyncio.get_running_loop().sock_recv(stream.sock, 100) == b"RTSP/1.0 200 OK\r\nCSeq: 4\r\n"  # of PLAY, for vvplay
        assert (stream.channel, stream.timeout, stream.session) == (4, 20, "abc")
        assert stream.sets == b"\0\0\0\1\x67\x4d\0\x1f\0\0\0\1\x68\xee\x3c\x80"
        tops = [top for top, _ in server.asked]
        assert tops == [f"OPTIONS {server.url} RTSP/1.0", f"DESCRIBE {server.url} RTSP/1.0", f"SETUP {server.url}/trackID=2 RTSP/1.0",
                        f"PLAY {server.url} RTSP/1.0"]
        assert server.asked[2][1]["transport"] == "RTP/AVP/TCP;unicast;interleaved=0-1"
        assert server.asked[3][1]["session"] == "abc"
        stream.close()
        await server.ended.wait()
        assert server.asked[-1][0].startswith("TEARDOWN")


@pytest.mark.parametrize("control,base,want", [
    ("{url}/video", "", "{url}/video"), ("video", "rtsp://other/yard/", "rtsp://other/yard/video"), ("*", "", "{url}")])
async def test_the_address_of_the_video(control, base, want):
    async with Server(control=control, base=base) as server:
        (await rtsp.connect(server.url)).close()
        assert server.asked[2][0] == f"SETUP {want.format(url=server.url)} RTSP/1.0"


async def test_the_server_hears_that_we_still_watch(monkeypatch):
    """Otherwise it ends the stream after its timeout."""
    monkeypatch.setattr(rtsp, "max", lambda _a, _b: 0.05, raising=False)
    async with Server() as server:
        stream = await rtsp.connect(server.url)
        await asyncio.sleep(0.3)
        assert [top.split()[0] for top, _ in server.asked[4:7]] == ["GET_PARAMETER"] * 3
        stream.close()
        count = len(server.asked)
        await asyncio.sleep(0.2)
        assert len(server.asked) <= count + 1


@pytest.mark.parametrize("options,error", [
    ({"refuse": "DESCRIBE"}, "the server refused DESCRIBE: RTSP/1.0 454"), ({"refuse": "SETUP"}, "the server refused SETUP"),
    ({"sdp": "v=0\r\nm=video 0 RTP/AVP 96\r\na=rtpmap:96 H265/90000\r\n"}, "the stream has no H.264 video")])
async def test_an_address_without_video(options, error):
    async with Server(**options) as server:
        with pytest.raises((ConnectionError, ValueError), match=error):
            await rtsp.connect(server.url)
        await asyncio.wait_for(server.ended.wait(), 2)  # the connection does not stay open


async def test_no_answer_and_no_server():
    async with Server(silent="SETUP") as server:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.3):
                await rtsp.connect(server.url)
        await asyncio.wait_for(server.ended.wait(), 2)
    with pytest.raises(OSError):
        await rtsp.connect(server.url)
    with pytest.raises(ValueError, match="rtsps = false"):
        await rtsp.connect("rtsps://127.0.0.1/yard")
