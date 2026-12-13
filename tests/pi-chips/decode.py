# SPDX-License-Identifier: Apache-2.0
"""The decoder behind fakefw.c: takes the H.264 that the Pi's driver sent to the "firmware", decodes it, gives NV12 back."""
import os
import struct
import sys

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstApp", "1.0")
from gi.repository import Gst, GstApp  # noqa: E402

Gst.init(None)
GstApp.AppSrc, GstApp.AppSink, Gst.Buffer, Gst.Sample, Gst.Caps, Gst.Structure, Gst.Memory, Gst.MapInfo
fd = os.open("/dev/fakefw", os.O_RDWR)
pipes: dict = {}
save = open(sys.argv[1], "wb") if len(sys.argv) > 1 else None  # all H.264 of all decoders, to look at


def picture(sink, n):
    sample = sink.pull_sample()
    s, buf = sample.get_caps().get_structure(0), sample.get_buffer()
    w, h = s.get_value("width"), s.get_value("height")
    stride = (w + 3) & ~3
    data, rows = buf.extract_dup(0, buf.get_size()), h + (h + 1) // 2
    if stride != w:
        data = b"".join(data[y * stride:y * stride + w] for y in range(rows))
    os.write(fd, struct.pack("4I", n, w, h, 0) + data[:w * h * 3 // 2])
    return Gst.FlowReturn.OK


print("ready", flush=True)
while True:
    got = os.read(fd, 2 << 20)
    n, gone, size, _ = struct.unpack("4I", got[:16])
    if gone:
        if n in pipes:
            pipes.pop(n)[0].set_state(Gst.State.NULL)
        continue
    if save:
        save.write(got[16:])
        save.flush()
    if n not in pipes:
        p = Gst.parse_launch("appsrc name=in format=time caps=video/x-h264,stream-format=byte-stream,alignment=au ! avdec_h264 max-threads=1 ! "
                             "videoconvert ! video/x-raw,format=NV12 ! appsink name=out emit-signals=true sync=false")
        p.get_by_name("out").connect("new-sample", picture, n)
        p.set_state(Gst.State.PLAYING)
        pipes[n] = p, p.get_by_name("in")
    pipes[n][1].emit("push-buffer", Gst.Buffer.new_wrapped(got[16:]))
