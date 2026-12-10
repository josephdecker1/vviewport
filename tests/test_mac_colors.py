"""Which colors macOS makes from the pictures of the Mac window. No window opens.

The clips have a dark gray (10), a light gray (250) and a red part. UniFi cameras send "bt709-full". Made with ffmpeg:
three `color` sources, hstack, scale=out_color_matrix=…:out_range=…, libx264 with the same -colorspace and -color_range.
"""

import ctypes
import sys
from pathlib import Path

import pytest

if sys.platform != "darwin":
    pytest.skip("the window is macOS only", allow_module_level=True)
pytest.importorskip("gi")
objc = pytest.importorskip("objc")

from vviewport import macwindow  # noqa: E402
from vviewport.gstplayer import Gst  # noqa: E402

Gst.init(None)
runtime = ctypes.CDLL("/usr/lib/libobjc.dylib")
runtime.objc_getClass.restype = runtime.sel_registerName.restype = runtime.objc_msgSend.restype = ctypes.c_void_p
runtime.objc_msgSend.argtypes = [ctypes.c_void_p] * 3


def colors(memory) -> list[tuple]:
    """Red, green and blue in the middle of each part, from macOS itself."""
    image = objc.objc_object(c_void_p=runtime.objc_msgSend(
        runtime.objc_getClass(b"CIImage"), runtime.sel_registerName(b"imageWithIOSurface:"), objc.pyobjc_id(memory)))
    bitmap = objc.lookUpClass("NSBitmapImageRep").alloc().initWithCIImage_(image)
    out = [bitmap.colorAtX_y_(x, 32) for x in (32, 96, 160)]
    return [tuple(round(255 * v) for v in (c.redComponent(), c.greenComponent(), c.blueComponent())) for c in out]


@pytest.mark.parametrize("software", [None, "avdec_h264"])
@pytest.mark.parametrize("clip", ["bt709-full", "bt601-limited"])
def test_colors(clip, software):
    surface = macwindow.Surface(None, None)
    pipe = Gst.parse_launch(f"filesrc location={Path(__file__).parent}/clips/{clip}.h264 ! h264parse ! "
                            f"{macwindow.MacWindow.decoder(software)} ! {macwindow.MacWindow.sink} name=vsink sync=false")
    surface.attach(pipe.get_by_name("vsink"))
    pipe.set_state(Gst.State.PLAYING)
    end = pipe.get_bus().timed_pop_filtered(10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
    pipe.set_state(Gst.State.NULL)
    assert end and end.type == Gst.MessageType.EOS
    got = colors(surface.pictures[surface.turn].memory)
    want = [(10, 10, 10), (250, 250, 250), (255, 0, 0)]
    assert all(abs(g - w) <= 3 for a, b in zip(got, want) for g, w in zip(a, b)), got
