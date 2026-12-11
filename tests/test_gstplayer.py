"""GstPlayer and the macOS window against real RTSP servers on this machine. Skipped where GStreamer is not installed."""

import asyncio
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

import pytest

pytest.importorskip("gi")
from vviewport import gstplayer  # noqa: E402
from vviewport.gstplayer import Gst, GstPlayer, gi  # noqa: E402

try:
    gi.require_version("GstRtspServer", "1.0")
    from gi.repository import GLib, GstRtspServer
except (ValueError, ImportError):
    pytest.skip("no GstRtspServer", allow_module_level=True)

from vviewport.layouts import Tile  # noqa: E402

Gst.init(None)


def first(*names):
    return next((n for n in names if Gst.ElementFactory.find(n)), None)


ENC, DEC = first("x264enc", "vtenc_h264", "openh264enc"), first("vtdec", "avdec_h264", "openh264dec")
AAC = first("avenc_aac", "atenc", "fdkaacenc", "voaacenc")
if not (ENC and DEC and AAC):
    pytest.skip("no H.264 or AAC encoder", allow_module_level=True)
if ENC == "x264enc":
    ENC += " tune=zerolatency speed-preset=ultrafast key-int-max=10"  # or it holds back 3 seconds of video


class Surface:
    def __init__(self):
        self.label, self.frames, self.closed = None, [], False  # frames: one count per stream

    def attach(self, sink):
        n = len(self.frames)
        self.frames.append(0)
        sink.set_property("signal-handoffs", True)
        sink.connect("handoff", self._frame, n)

    def _frame(self, _sink, _buf, _pad, n):
        self.frames[n] += 1

    def set_label(self, text):
        self.label = text

    def clear(self):
        pass

    def close(self):
        self.closed = True


class Screen:
    sink, audio_sink = "fakesink", "fakesink"

    @staticmethod
    def decoder(software):
        return software or DEC

    async def add(self, _tile):
        self.surface = Surface()
        return self.surface


COLORS = {  # range, matrix, curve and primaries, as numbers of GStreamer. UniFi cameras send the first one
    "full709": "width=960,height=720,colorimetry=1:3:5:1", "bt709": "width=640,height=360,colorimetry=bt709",
    "bt601": "width=640,height=360,colorimetry=bt601", "full601": "width=640,height=360,colorimetry=1:4:16:4",
    "nothing720": "width=1280,height=720", "nothing360": "width=640,height=360", "large": "width=1920,height=1080"}


class Server:
    """Serves /yard, /gate, the cameras of COLORS, and /cam0 to /cam8 for the window and the Pi. Each one has video and sound.

    Each cam has a width of its own (320, 352, 384 ...), so that a picture shows from which camera it comes.
    /clock sends 30 pictures a second. Each is grey, and the grey says when it was made, see ages() in pi_app.py.
    """

    def __init__(self):
        self.setups, self.media = [], deque(maxlen=9)  # a longer list would keep all old streams in memory
        server = GstRtspServer.RTSPServer.new()
        server.set_address("127.0.0.1")
        server.set_service("0")
        sizes = {"yard": "width=320,height=240", "gate": "width=320,height=240",
                 **{f"cam{i}": f"width={320 + 32 * i},height=240" for i in range(9)}, **COLORS}
        for path, size in sizes.items():
            factory = GstRtspServer.RTSPMediaFactory.new()
            factory.set_launch(
                f"( videotestsrc is-live=true ! video/x-raw,format=I420,{size},framerate=15/1 ! valve name=valve ! "
                f"videoconvert ! {ENC} ! h264parse ! rtph264pay name=pay0 pt=96 config-interval=1 "
                f"audiotestsrc is-live=true ! audioconvert ! {AAC} ! aacparse ! rtpmp4gpay name=pay1 pt=97 )")
            factory.connect("media-configure", lambda _f, media: self.media.append(media))
            server.get_mount_points().add_factory(f"/{path}", factory)
        clock = GstRtspServer.RTSPMediaFactory.new()
        clock.set_launch(f"( videotestsrc name=clock pattern=solid-color is-live=true ! video/x-raw,format=I420,width=320,height=240,framerate=30/1 ! "
                         f"{ENC} ! h264parse ! rtph264pay name=pay0 pt=96 config-interval=1 )")
        clocks = deque(maxlen=2)
        clock.connect("media-configure", lambda _f, media: clocks.append(media.get_element().get_by_name("clock")))
        server.get_mount_points().add_factory("/clock", clock)

        def tick():
            grey = 20 + 3 * (int(time.time() * 2) % 64)
            for c in clocks:
                c.set_property("foreground-color", 0xFF000000 | grey * 0x010101)
            return True
        GLib.timeout_add(20, tick)
        server.connect("client-connected", lambda _s, client: client.connect(
            "setup-request", lambda _c, ctx: self.setups.append(ctx.uri.abspath)))
        threads = GstRtspServer.RTSPThreadPool.new()
        threads.set_max_threads(-1)  # one per client. A client that hangs up at a bad moment can block its thread for good
        server.set_thread_pool(threads)
        server.attach(None)
        self.server, self.url = server, f"rtsp://127.0.0.1:{server.get_bound_port()}"


@pytest.fixture(scope="module")
def running_server():
    loop, server = GLib.MainLoop(), Server()
    thread = threading.Thread(target=loop.run, daemon=True)
    thread.start()
    yield server
    loop.quit()
    thread.join(5)


@pytest.fixture
def rtsp(running_server):
    running_server.setups.clear()
    running_server.media.clear()
    return running_server


async def until(cond):
    async with asyncio.timeout(15):
        while not cond():
            await asyncio.sleep(0.05)


async def opened():
    screen = Screen()
    p = GstPlayer(Tile(0, 0, 0, 640, 360), screen)
    await p.open()
    return p, screen.surface


async def play(p, url, name="Yard", audio=False):
    await p.load(url, name=name, audio=audio, software=False, volume=0)


def test_the_first_picture_makes_no_new_types():
    """PyGObject makes a type when it is first used, and breaks it when two threads do that at the same moment.

    Then a tile stays black for 10 seconds. It came in one of three starts on a slow processor.
    """
    code = """
import gi, vviewport.gstplayer
gi.require_version("GstVideo", "1.0")
from gi.repository import Gst, GstVideo
def types():  # numbers and choices have a lock
    real = [vars(getattr(m, "_introspection_module", m)) for m in (Gst, GstVideo)]
    return {k for m in real for k, v in m.items() if isinstance(v, type) and not issubclass(v, int)}
Gst.init(None)
Gst.AllocationParams, Gst.Allocator, Gst.Segment  # only this test uses them
before = types()
caps = Gst.Caps.from_string("video/x-raw,format=NV12,width=64,height=32,framerate=30/1,colorimetry=bt709")
buf = Gst.Buffer.new_allocate(None, 64 * 32 * 3 // 2, None)
GstVideo.buffer_add_video_meta(buf, 0, GstVideo.VideoFormat.NV12, 64, 32)
sample = Gst.Sample.new(buf, caps, None, None)
meta, info = GstVideo.buffer_get_video_meta(sample.get_buffer()), GstVideo.VideoInfo.new_from_caps(sample.get_caps())
print(meta.stride[0], info.colorimetry.range.value_nick, buf.peek_memory(0).size, caps.get_structure(0).get_name())
print(sorted(types() - before))
"""
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                         cwd=Path(__file__).parents[1])
    assert run.stdout.splitlines() == ["64 16-235 3072 video/x-raw", "[]"], run.stdout + run.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("audio,streams", [(False, 1), (True, 2)])
async def test_plays_video_and_only_asks_for_sound_when_needed(rtsp, audio, streams):
    p, surface = await opened()
    await play(p, f"{rtsp.url}/yard", audio=audio)
    await until(lambda: surface.frames and surface.frames[0] > 10)
    assert len(rtsp.setups) == streams
    if audio:
        heard = []
        asink = p.pipe.get_by_name("asink")
        asink.set_property("signal-handoffs", True)
        asink.connect("handoff", lambda *_: heard.append(1))
        await until(lambda: len(heard) > 10)
    assert surface.label == "Yard"
    await p.close()
    assert surface.closed and p.pipe is None


@pytest.mark.asyncio
async def test_broken_sound_does_not_stop_the_video(rtsp):
    """A screen without speakers, for example. The player starts again without sound."""
    p, surface = await opened()
    p.screen.audio_sink = "identity error-after=3 ! fakesink"
    await play(p, f"{rtsp.url}/yard", audio=True)
    async with asyncio.timeout(15):
        await p.ended()
    rtsp.setups.clear()
    await play(p, f"{rtsp.url}/yard", audio=True)
    await until(lambda: len(surface.frames) == 2 and surface.frames[1] > 20)
    assert len(rtsp.setups) == 1 and surface.label == "Yard" and not p._ended.is_set()
    await p.close()


@pytest.mark.asyncio
async def test_the_next_camera_replaces_the_one_before(rtsp):
    p, surface = await opened()
    await play(p, f"{rtsp.url}/yard")
    await until(lambda: surface.frames and surface.frames[0] > 10)
    await play(p, f"{rtsp.url}/gate", name="Gate")
    old = surface.frames[0]
    await until(lambda: len(surface.frames) == 2 and surface.frames[1] > 10)
    assert surface.label == "Gate" and rtsp.setups[-1].startswith("/gate")
    assert surface.frames[0] == old, "the first camera still plays"
    await p.close()


@pytest.mark.asyncio
async def test_a_stopped_stream_leaves_nothing_behind(rtsp):
    """Every stream that stays in memory keeps its sockets open. After about 500 no camera can connect."""
    p, surface = await opened()
    alive, good = set(), 0
    for i, path in enumerate(("yard", "nothing", "gate", "nothing", "yard")):
        await play(p, f"{rtsp.url}/{path}")
        alive.add(i)
        p.pipe.weak_ref(alive.discard, i)
        if path == "nothing":
            await p.ended()
        else:
            good += 1
            await until(lambda: len(surface.frames) == good and surface.frames[-1] > 3)
    await p.close()
    await until(lambda: not alive)


@pytest.mark.asyncio
async def test_a_stream_that_is_not_there_says_so_until_video_comes(rtsp):
    p, surface = await opened()
    await play(p, f"{rtsp.url}/nothing")
    async with asyncio.timeout(15):
        await p.ended()
    assert surface.label == "Yard - no video" and not surface.frames
    await play(p, f"{rtsp.url}/yard")
    await until(lambda: surface.frames and surface.frames[0] > 3)
    assert surface.label == "Yard"
    await p.close()


@pytest.mark.asyncio
async def test_a_stream_that_stalls_ends(rtsp, monkeypatch):
    monkeypatch.setattr(gstplayer, "STALL", 1.5)
    p, surface = await opened()
    await play(p, f"{rtsp.url}/yard")
    await until(lambda: surface.frames and surface.frames[0] > 10)
    await asyncio.sleep(2)
    assert not p._ended.is_set(), "ended while video came in"
    rtsp.media[0].get_element().get_by_name("valve").set_property("drop", True)
    async with asyncio.timeout(10):
        await p.ended()
    assert surface.label == "Yard - no video"
    await p.close()


@pytest.mark.asyncio
async def test_a_decoder_that_gives_no_pictures_ends(rtsp, monkeypatch):
    monkeypatch.setattr(gstplayer, "STALL", 1.5)
    p, surface = await opened()
    p.screen.decoder = lambda _software: "identity drop-probability=1"
    await play(p, f"{rtsp.url}/yard")
    async with asyncio.timeout(10):
        await p.ended()
    assert surface.label == "Yard - no video" and surface.frames == [0]
    await p.close()


SDP = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=x\r\nc=IN IP4 0.0.0.0\r\nt=0 0\r\na=control:*\r\nm=video 0 RTP/AVP 96\r\n"
       "a=rtpmap:96 H264/90000\r\na=fmtp:96 packetization-mode=1;profile-level-id=42c01e;"
       "sprop-parameter-sets=Z0LAHtkDxWhAAAADAEAAAAwDxYuS,aMuMsg==\r\na=control:track1\r\n")


@pytest.mark.asyncio
@pytest.mark.parametrize("hang_up", [False, True])
async def test_a_server_that_says_play_but_sends_nothing_ends(monkeypatch, hang_up):
    async def serve(reader, writer):
        while head := (await reader.readuntil(b"\r\n\r\n")).decode():
            method = head.split()[0]
            cseq = next(line.split(":")[1].strip() for line in head.split("\r\n") if line.lower().startswith("cseq"))
            extra, body = {"OPTIONS": "Public: DESCRIBE, SETUP, PLAY, TEARDOWN\r\n",
                           "SETUP": "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\nSession: 1\r\n"}.get(method, ""), ""
            if method == "DESCRIBE":
                extra, body = f"Content-Type: application/sdp\r\nContent-Length: {len(SDP)}\r\n", SDP
            writer.write(f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\n{extra}\r\n{body}".encode())
            if method == "PLAY":
                played.set()
                if hang_up:
                    writer.close()
                    return

    monkeypatch.setattr(gstplayer, "STALL", 1.5)
    played = asyncio.Event()
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    p, surface = await opened()
    await play(p, f"rtsp://127.0.0.1:{server.sockets[0].getsockname()[1]}/x")
    async with asyncio.timeout(10):
        await played.wait()
        await p.ended()
    assert surface.label == "Yard - no video" and not surface.frames
    await p.close()
    server.close()


def free_port(kind) -> str:
    with socket.socket(socket.AF_INET, kind) as s:
        s.bind(("127.0.0.1", 0))
        return str(s.getsockname()[1])


@pytest.fixture(scope="module")
def other_server():
    """An RTSP server in a process of its own, so that it does not wait for this one."""
    server = subprocess.Popen([sys.executable, __file__], stdout=subprocess.PIPE, text=True)
    yield server.stdout.readline().strip()
    server.terminate()
    server.wait(10)


@pytest.mark.skipif(sys.platform != "darwin", reason="the window is macOS only")
@pytest.mark.parametrize("story", ["drag", "views", "app"])
def test_the_window(other_server, story):
    """The stories are in window_app.py."""
    pytest.importorskip("AppKit")
    run = subprocess.run([sys.executable, Path(__file__).with_name("window_app.py"), story, other_server,
                          free_port(socket.SOCK_STREAM), free_port(socket.SOCK_DGRAM)],
                         capture_output=True, text=True, timeout=180)
    assert run.returncode == 0 and "PASSED" in run.stdout, \
        f"exit {run.returncode}\n{run.stdout[-3000:]}\n{run.stderr[-3000:]}"


if __name__ == "__main__":
    print(Server().url, flush=True)
    GLib.MainLoop().run()
