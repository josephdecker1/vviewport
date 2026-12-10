"""What the Pi's display chip is told, checked by numbers. The virtual display has no I420 or NV12, no colors and no 16-bit text."""

import gzip
import struct
from types import SimpleNamespace

import pytest

pytest.importorskip("gi")
try:
    from vviewport import kms, piscreen
except (ValueError, ImportError):
    pytest.skip("no GstAllocators or GstApp", allow_module_level=True)
from vviewport.layouts import Tile  # noqa: E402
from vviewport.piscreen import Gst, GstVideo  # noqa: E402

Gst.init(None)
COLORS = {"COLOR_ENCODING": (7, 0, 0, {"ITU-R BT.601 YCbCr": 10, "ITU-R BT.709 YCbCr": 11}),
          "COLOR_RANGE": (8, 0, 0, {"YCbCr limited range": 20, "YCbCr full range": 21})}


class Lib:
    def drmModeAddFB2(self, _fd, w, h, code, handles, pitches, offsets, _out, _flags):
        self.picture = w, h, code, list(handles), list(pitches), list(offsets)
        return 0


def surface(tile=Tile(0, 100, 50, 640, 480)):
    plane = kms.Plane.__new__(kms.Plane)
    plane.props = COLORS
    display = SimpleNamespace(lib=Lib(), fd=3, check=lambda result, _what: result, import_memory=lambda fd: fd + 40,
                              forget_memory=lambda _h: None, take=lambda: plane)
    return piscreen.Surface(SimpleNamespace(display=display), tile)


@pytest.mark.parametrize("w,h,place", [
    (640, 360, (100, 110, 640, 360)), (1280, 720, (100, 110, 640, 360)),  # wide: black above and below
    (480, 640, (240, 50, 360, 480)), (320, 240, (100, 50, 640, 480))])
def test_a_picture_is_as_large_as_possible_in_the_middle_of_its_tile(w, h, place):
    assert piscreen.fit(Tile(0, 100, 50, 640, 480), w, h) == place


def test_the_three_parts_of_a_picture_of_the_decoder():
    """640x360 as the decoder of the Pi makes it: 368 lines high, the two colors behind them."""
    s = surface()
    meta = SimpleNamespace(width=640, height=360, format=GstVideo.VideoFormat.I420, n_planes=3,
                           stride=[640, 320, 320, 0], offset=[0, 235520, 294400, 0])
    s._picture(5, meta)
    assert s.display.lib.picture == (640, 360, 0x32315559, [45, 45, 45, 0], [640, 320, 320, 0], [0, 235520, 294400, 0])


def test_both_parts_of_an_nv12_picture():
    s = surface()
    meta = SimpleNamespace(width=640, height=360, format=GstVideo.VideoFormat.NV12, n_planes=2,
                           stride=[640, 640, 0, 0], offset=[0, 235520, 0, 0])
    s._picture(5, meta)
    assert s.display.lib.picture == (640, 360, 0x3231564E, [45, 45, 0, 0], [640, 640, 0, 0], [0, 235520, 0, 0])


@pytest.mark.skipif(not Gst.ElementFactory.find("x264enc"), reason="no encoder that writes the colors")
def test_the_display_hears_the_colors_of_the_camera(monkeypatch):
    """The decoder of the Pi answers "limited BT.709" for each of them. Here avdec_h264 and a capssetter play it.
    One tile shows all five cameras, one after the other."""
    monkeypatch.setattr(piscreen.Gst.ElementFactory, "find", lambda _name: True)
    before, after = piscreen.PiScreen.decoder(None, None).split(piscreen.HARDWARE + " capture-io-mode=dmabuf")
    shown = []
    plane = SimpleNamespace(show=lambda *a: shown.append(a[-1]), on_screen=True, props=COLORS)
    plane.choice = lambda prop, name: kms.Plane.choice(plane, prop, name)
    s = surface()
    plane.hide = lambda: None
    s.plane, s._copy, s._write = plane, lambda _buf, _meta: "picture", lambda _text: None
    for camera, encoding, color_range in (("1:3:5:1", 11, 21),  # UniFi: BT.709, full range
                                          ("bt709", 11, 20), ("bt601", 10, 20), ("1:4:16:4", 10, 21), ("2:4:5:1", 10, 20)):
        pipe = Gst.parse_launch(
            f"videotestsrc num-buffers=5 ! video/x-raw,format=I420,width=640,height=360,colorimetry={camera} ! "
            f"x264enc tune=zerolatency ! h264parse ! {before} avdec_h264 ! videoconvert {after} ! "
            f'capssetter caps="video/x-raw,colorimetry=bt709" ! {piscreen.PiScreen.sink} name=vsink sync=false')
        s.clear()
        s.attach(pipe.get_by_name("vsink"))
        pipe.set_state(Gst.State.PLAYING)
        end = pipe.get_bus().timed_pop_filtered(10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        pipe.set_state(Gst.State.NULL)
        assert end and end.type == Gst.MessageType.EOS
        assert shown and all(c == {"COLOR_ENCODING": encoding, "COLOR_RANGE": color_range} for c in shown), camera
        shown.clear()


def test_a_software_picture_in_two_parts(monkeypatch):
    """8x4 pixels in rows of 10 bytes go into display memory with rows of 16, the colors right behind the 4 rows."""
    s = surface()
    monkeypatch.setattr(piscreen, "Memory", lambda _d, w, h, bits: made.append((w, h, bits)) or SimpleNamespace(
        handle=9, pitch=16, map=bytearray(16 * h)))
    made = []
    data = bytes(range(60))
    buf = SimpleNamespace(get_size=lambda: 60, extract_dup=lambda _at, _size: data)
    s._copy(buf, SimpleNamespace(width=8, height=4, format=GstVideo.VideoFormat.NV12, n_planes=2,
                                 stride=[10, 10, 0, 0], offset=[0, 40, 0, 0]))
    assert made == [(8, 6, 8)] and s.display.lib.picture == (8, 4, 0x3231564E, [9, 9, 0, 0], [16, 16, 0, 0], [0, 64, 0, 0])
    rows = s.pictures[1][1].map
    assert [bytes(rows[16 * y:16 * y + 8]) for y in range(6)] == [data[10 * y:10 * y + 8] for y in range(6)]


def test_a_refusal_after_the_end_changes_nothing():
    s, written = surface(), []
    s._write = lambda text: written.append(text)
    s.plane.hide = lambda: None
    s.set_label("Yard")
    s._refused("too much")
    s.clear()
    s.set_label("Yard - no video")
    s._refused("too much")
    assert written == ["Yard", "Yard - cannot be shown", "Yard", "Yard - no video"]


def test_a_dead_screen_thread_ends_the_app(monkeypatch):
    """Otherwise the last pictures would stay on the screen and look live. systemd starts the app again."""
    display, ended = kms.Display.__new__(kms.Display), []
    display._run = lambda: 1 / 0
    monkeypatch.setattr(kms.os, "_exit", ended.append)
    display._work()
    assert ended == [1]


def test_the_decoder_of_the_pi(monkeypatch):
    monkeypatch.setattr(piscreen.Gst.ElementFactory, "find", lambda _name: True)
    screen = piscreen.PiScreen.__new__(piscreen.PiScreen)
    screen.software_format = "NV12"
    assert screen.decoder(None) == ('capssetter name=camera caps="video/x-h264,colorimetry=bt709,profile=high" ! '
                                    "v4l2h264dec capture-io-mode=dmabuf ! video/x-raw,format={I420,NV12}")
    assert screen.decoder("avdec_h265") == "avdec_h265 ! videoconvert ! video/x-raw,format=NV12"


def test_text_in_16_bit(monkeypatch, tmp_path):
    """One letter of 8x2 pixels. A pixel is ARGB1555: white 0xFFFF, black 0x8000, clear 0."""
    font = struct.pack("<8I", 0x864AB572, 0, 32, 1, 1, 2, 2, 8) + bytes([0b10000001, 0b01111110]) + b"I\xff"
    (tmp_path / "x.gz").write_bytes(gzip.compress(font))
    monkeypatch.setattr(kms, "FONTS", str(tmp_path / "x.gz"))
    made = []

    class Memory:
        handle, pitch = 9, 80

        def __init__(self, _display, w, h, bits):
            made.append((w, h, bits))
            self.map = bytearray(self.pitch * h)

    monkeypatch.setattr(kms, "Memory", Memory)
    display = SimpleNamespace(width=40, height=10, lib=Lib(), fd=3, check=lambda result, _what: result)
    shown = []
    plane = SimpleNamespace(formats={kms.fourcc("AR15"), kms.fourcc("AR24")}, show=lambda *a: shown.append(a[1:]))
    paper = kms.Paper(display, plane)
    assert made == [(40, 10, 16)] and display.lib.picture[2] == 0x35315241 and shown == [((40, 10), (0, 0, 40, 10))]
    assert paper.write(2, 3, 40, "I") == 16  # 4 pixels of space, 8 of the letter, 4 of space
    white, black = b"\xff\xff", b"\x00\x80"
    assert paper.map[3 * 80 + 4:3 * 80 + 36] == black * 4 + white + black * 6 + white + black * 4
    assert paper.map[4 * 80 + 4:4 * 80 + 36] == black * 5 + white * 6 + black * 5
    paper.wipe(2, 3, 16)
    assert not any(paper.map)
