"""GstPlayer against a real RTSP server on this machine. Skipped where GStreamer is not installed."""

import asyncio
import subprocess
import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("gi")
from vviewport.gstplayer import Gst, GstPlayer, gi  # noqa: E402

try:
    gi.require_version("GstRtspServer", "1.0")
    from gi.repository import GLib, GstRtspServer
except (ValueError, ImportError):
    pytest.skip("no GstRtspServer", allow_module_level=True)

from vviewport.config import DisplayConfig  # noqa: E402
from vviewport.layouts import Tile  # noqa: E402

Gst.init(None)


def first(*names):
    return next((n for n in names if Gst.ElementFactory.find(n)), None)


ENC, DEC = first("x264enc", "vtenc_h264", "openh264enc"), first("vtdec", "avdec_h264", "openh264dec")
AAC = first("avenc_aac", "atenc", "fdkaacenc", "voaacenc")
if not (ENC and DEC and AAC):
    pytest.skip("no H.264 or AAC encoder", allow_module_level=True)


class Surface:
    def __init__(self):
        self.label, self.frames, self.closed = None, 0, False

    def attach(self, sink):
        sink.set_property("signal-handoffs", True)
        sink.connect("handoff", self._frame)

    def _frame(self, *_):
        self.frames += 1

    def set_label(self, text):
        self.label = text

    def close(self):
        self.closed = True


class Screen:
    decoder, sink, audio_sink = DEC, "fakesink", "fakesink"

    async def add(self, _tile):
        self.surface = Surface()
        return self.surface


@pytest.fixture(scope="module")
def rtsp():
    """Serves /cam with video and sound. Counts how many streams clients set up."""
    loop = GLib.MainLoop()
    server = GstRtspServer.RTSPServer.new()
    server.set_address("127.0.0.1")
    server.set_service("0")
    factory = GstRtspServer.RTSPMediaFactory.new()
    factory.set_launch(
        f"( videotestsrc is-live=true ! video/x-raw,width=320,height=240,framerate=15/1 ! videoconvert ! {ENC} ! "
        f"h264parse ! rtph264pay name=pay0 pt=96 config-interval=1 "
        f"audiotestsrc is-live=true ! audioconvert ! {AAC} ! aacparse ! rtpmp4gpay name=pay1 pt=97 )")
    server.get_mount_points().add_factory("/cam", factory)
    setups = []
    server.connect("client-connected", lambda _s, client: client.connect(
        "setup-request", lambda _c, ctx: setups.append(ctx.uri.abspath)))
    server.attach(None)
    thread = threading.Thread(target=loop.run, daemon=True)
    thread.start()
    yield f"rtsp://127.0.0.1:{server.get_bound_port()}", setups
    loop.quit()
    thread.join(5)


async def until(cond):
    async with asyncio.timeout(15):
        while not cond():
            await asyncio.sleep(0.05)


def make():
    screen = Screen()
    return GstPlayer(Tile(0, 0, 0, 640, 360), DisplayConfig(), screen), screen


@pytest.mark.asyncio
@pytest.mark.parametrize("audio,streams", [(False, 1), (True, 2)])
async def test_plays_video_and_only_asks_for_sound_when_needed(rtsp, audio, streams):
    url, setups = rtsp
    setups.clear()
    p, screen = make()
    await p.open()
    await p.load(f"{url}/cam", name="Yard", audio=audio, software=False, volume=0)
    await until(lambda: screen.surface.frames > 10)
    assert len(setups) == streams
    if audio:
        heard = []
        asink = p.pipe.get_by_name("asink")
        asink.set_property("signal-handoffs", True)
        asink.connect("handoff", lambda *_: heard.append(1))
        await until(lambda: len(heard) > 10)
    assert screen.surface.label == "Yard"
    before = screen.surface.frames
    await p.load(f"{url}/cam", name="Gate", audio=audio, software=False, volume=0)  # the next camera in a cycle
    await until(lambda: screen.surface.frames > before + 10)
    assert screen.surface.label == "Gate"
    await p.close()
    assert screen.surface.closed and p.pipe is None


@pytest.mark.asyncio
async def test_a_stream_that_is_not_there_ends_and_says_so(rtsp):
    p, screen = make()
    await p.load(f"{rtsp[0]}/nothing", name="C2", audio=False, software=False, volume=0)
    async with asyncio.timeout(15):
        await p.ended()
    assert screen.surface.label == "C2 - no video" and screen.surface.frames == 0
    await p.close()


@pytest.mark.skipif(sys.platform != "darwin", reason="the window is macOS only")
def test_dragging_the_window_edge_does_not_crash(rtsp):
    """macOS aborted the app here: glimagesink used AppKit from a video thread. See repair_glimagesink."""
    pytest.importorskip("AppKit")
    run = subprocess.run([sys.executable, Path(__file__).with_name("drag_window.py"), f"{rtsp[0]}/cam"],
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, f"exit {run.returncode}\n{run.stdout}\n{run.stderr[-3000:]}"
