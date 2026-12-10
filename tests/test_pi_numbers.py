"""What the Pi's display chip is told, checked by numbers. The virtual display has no NV12, no colors and no 16-bit text."""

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


def test_both_parts_of_an_nv12_picture():
    """640x360 as the decoder of the Pi makes it: 368 lines high, the colors behind them."""
    s = surface()
    meta = SimpleNamespace(width=640, height=360, format=GstVideo.VideoFormat.NV12, n_planes=2,
                           stride=[640, 640, 0, 0], offset=[0, 235520, 0, 0])
    s._picture(5, meta)
    assert s.display.lib.picture == (640, 360, 0x3231564E, [45, 45, 0, 0], [640, 640, 0, 0], [0, 235520, 0, 0])


@pytest.mark.parametrize("caps,encoding,full", [
    ("width=640,height=360,colorimetry=bt601", 10, 20), ("width=1920,height=1080,colorimetry=bt709", 11, 20),
    ("width=1920,height=1080,colorimetry=1:3:5:1", 11, 21)])
def test_colors(caps, encoding, full):
    info = GstVideo.VideoInfo.new_from_caps(Gst.Caps.from_string(f"video/x-raw,format=NV12,framerate=15/1,{caps}"))
    assert surface()._color(info.colorimetry) == {"COLOR_ENCODING": encoding, "COLOR_RANGE": full}


def test_the_decoder_of_the_pi(monkeypatch):
    monkeypatch.setattr(piscreen.Gst.ElementFactory, "find", lambda _name: True)
    screen = piscreen.PiScreen.__new__(piscreen.PiScreen)
    screen.software_format = "NV12"
    assert screen.decoder(None) == "v4l2h264dec capture-io-mode=dmabuf ! video/x-raw,format=NV12"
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
