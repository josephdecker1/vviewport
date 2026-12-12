"""Plays the sound of one camera in a process of its own, so that its memory is only used while there is sound.

Standard input: the address, then a volume (0 to 100) on each line. It ends when standard input is closed.
"""

from __future__ import annotations

import os
import select
import sys

os.environ.setdefault("GIO_USE_PROXY_RESOLVER", "dummy")  # the console is on the LAN, never behind a proxy

import gi  # noqa: E402

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

SINK = "alsasink"


def _only_sound(_src, _num, caps) -> bool:
    s = caps.get_structure(0)
    return s.get_string("media") == "audio" and s.get_string("encoding-name") == "MPEG4-GENERIC"


def main(sink: str = SINK) -> int:
    Gst.init(None)
    # avdec_aac_fixed needs no floating point. On a Pi Zero that counts.
    decoder = next(d for d in ("avdec_aac_fixed", "avdec_aac") if Gst.ElementFactory.find(d))
    # 300 ms, as long as vvplay holds each picture (HOLD), so that sound and picture stay together.
    pipe = Gst.parse_launch(f"rtspsrc name=src protocols=tcp latency=300 ! rtpmp4gdepay ! aacparse ! {decoder} ! audioconvert ! "
                            f"audioresample ! volume name=vol ! {sink} sync=false")
    src, vol, bus = pipe.get_by_name("src"), pipe.get_by_name("vol"), pipe.get_bus()
    src.connect("select-stream", _only_sound)
    src.set_property("location", sys.stdin.buffer.raw.readline().decode().strip())
    pipe.set_state(Gst.State.PLAYING)
    try:
        while True:
            for fd in select.select([0, bus.get_pollfd().fd], [], [])[0]:
                if fd == 0:
                    line = sys.stdin.buffer.raw.readline()
                    if not line:
                        return 0
                    vol.set_property("volume", int(line) / 100)
                while fd and (msg := bus.pop()):
                    if msg.type in (Gst.MessageType.ERROR, Gst.MessageType.EOS):
                        print(f"vviewport.sound: {msg.parse_error()[0].message if msg.type == Gst.MessageType.ERROR else 'end'}",
                              file=sys.stderr)
                        return 1
    finally:
        pipe.set_state(Gst.State.NULL)


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
