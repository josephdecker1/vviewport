"""The whole screen of a computer without a desktop, such as a Raspberry Pi 3. The counterpart of macwindow.py."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Optional

from .app import App
from .config import Config
from .gstplayer import Gst, GstPlayer, gi
from .kms import Display, Framebuffer, Memory, fourcc
from .layouts import Tile

for name in ("GstVideo", "GstAllocators", "GstApp"):
    gi.require_version(name, "1.0")
from gi.repository import GstAllocators, GstVideo  # noqa: E402
from gi.repository import GstApp  # noqa: E402

GstApp.AppSink  # gives appsink its methods. Here for the reason in gstplayer.py
LOG = logging.getLogger(__name__)

HARDWARE = "v4l2h264dec"
RETRY = 10  # seconds. After a refusal the chip gets the tiles one by one, which slows down all of them
FORMATS = {GstVideo.VideoFormat.I420: "YU12", GstVideo.VideoFormat.NV12: "NV12",
           GstVideo.VideoFormat.BGRX: "XR24"}


def fit(tile: Tile, w: int, h: int) -> tuple[int, int, int, int]:
    """The largest place for a w x h picture in the middle of the tile."""
    scale = min(tile.w / w, tile.h / h)
    pw, ph = round(w * scale), round(h * scale)
    return tile.x + (tile.w - pw) // 2, tile.y + (tile.h - ph) // 2, pw, ph


class Surface:
    """One tile: a video layer, and text on the paper above it."""

    def __init__(self, screen: "PiScreen", tile: Tile) -> None:
        self.screen, self.tile, self.display = screen, tile, screen.display
        self.plane = self.display.take()
        self.lock = threading.RLock()  # a GStreamer thread shows pictures, the event loop clears and writes
        self.name, self.text = "", ("", 0)  # what the tile should say, and what it says with its width in pixels
        self.pictures: dict = {}  # the decoder uses the same few memory blocks again and again
        self.turn, self.stream, self.size, self.color = 0, None, (0, 0), {}
        self.camera = None
        self.complained, self.retry = False, 0.0
        if self.plane:
            self.plane.refused = self._refused

    def attach(self, sink) -> None:
        """Runs on a GStreamer thread."""
        self.complained, self.retry = False, 0.0
        self.camera = sink.get_parent().get_by_name("camera")
        sink.connect("propose-allocation", self._accept)
        sink.connect("new-sample", self._frame)

    @staticmethod
    def _accept(_sink, query) -> bool:
        """Any memory layout is fine. Without this answer the decoder copies every picture into the standard layout."""
        query.add_allocation_meta(GstVideo.video_meta_api_get_type(), None)
        return True

    def _frame(self, sink) -> Gst.FlowReturn:
        """Runs on a GStreamer thread for every picture."""
        sample = sink.pull_sample()
        with self.lock:
            if sample and self.plane and time.monotonic() >= self.retry:
                try:
                    self._show(sample)
                except Exception as exc:  # noqa: BLE001  (GStreamer would only print it)
                    self._refused(repr(exc))
        return Gst.FlowReturn.OK

    def _show(self, sample) -> None:
        buf = sample.get_buffer()
        memory, meta = buf.peek_memory(0), GstVideo.buffer_get_video_meta(buf)
        stream = meta.width, meta.height, buf.pool
        if stream != self.stream:  # also when a camera starts again with the same size: new memory blocks
            self.stream, self.size, self.pictures = stream, stream[:2], {}
            self.color = self._color(sample.get_caps())
        if GstAllocators.is_dmabuf_memory(memory):
            key = GstAllocators.dmabuf_memory_get_fd(memory)
            if key not in self.pictures:
                self.pictures[key] = self._picture(key, meta)
            picture = self.pictures[key]
        else:
            picture, sample = self._copy(buf, meta), None
        self.plane.show(picture, self.size, fit(self.tile, *self.size), sample, self.color)
        if self.text[0] != self.name and self.plane.on_screen:
            self._write(self.name)  # the display takes the pictures again after a refusal

    def _color(self, caps) -> dict:
        """How the display chip must read the colors. The chip starts with limited BT.709."""
        if self.camera:  # see PiScreen.decoder
            said = self.camera.get_static_pad("sink").get_current_caps().get_structure(0).get_string("colorimetry")
            caps = Gst.Caps.from_string(f"video/x-raw,format=NV12,width={self.size[0]},height={self.size[1]},"
                                        f"framerate=1/1{',colorimetry=' + said if said else ''}")
        c = GstVideo.VideoInfo.new_from_caps(caps).colorimetry
        old, full = c.matrix == GstVideo.VideoColorMatrix.BT601, c.range == GstVideo.VideoColorRange(1)
        return {**self.plane.choice("COLOR_ENCODING", "ITU-R BT.601 YCbCr" if old else "ITU-R BT.709 YCbCr"),
                **self.plane.choice("COLOR_RANGE", "YCbCr full range" if full else "YCbCr limited range")}

    def _picture(self, dmabuf: int, meta) -> Framebuffer:
        """The decoder wrote it, the display chip reads it. Nothing is copied."""
        handle = self.display.import_memory(dmabuf)
        try:
            return Framebuffer(self.display, handle, meta.width, meta.height, fourcc(FORMATS[meta.format]),
                               meta.stride[:meta.n_planes], meta.offset[:meta.n_planes])
        finally:
            self.display.forget_memory(handle)  # the picture has its own hold on it

    def _copy(self, buf, meta) -> Framebuffer:
        """A software decoder writes to normal memory. Four pictures: shown, on its way, waiting, and being written."""
        self.turn = (self.turn + 1) % 4
        if self.turn not in self.pictures:
            nv12 = meta.n_planes == 2
            memory = Memory(self.display, meta.width, meta.height * 3 // 2 if nv12 else meta.height, 8 if nv12 else 32)
            fb = Framebuffer(self.display, memory.handle, meta.width, meta.height, fourcc(FORMATS[meta.format]),
                             [memory.pitch] * meta.n_planes, [0, memory.pitch * meta.height][:meta.n_planes])
            self.pictures[self.turn] = fb, memory
        fb, memory = self.pictures[self.turn]
        data, pitch, out = buf.extract_dup(0, buf.get_size()), memory.pitch, 0
        for plane in range(meta.n_planes):
            stride, at, rows = meta.stride[plane], meta.offset[plane], meta.height >> plane
            if stride == pitch:
                memory.map[out:out + rows * pitch] = data[at:at + rows * pitch]
            else:
                n = min(stride, pitch)
                for r in range(rows):
                    memory.map[out + r * pitch:out + r * pitch + n] = data[at + r * stride:at + r * stride + n]
            out += rows * pitch
        return fb

    def set_label(self, text: str) -> None:
        self.name = text
        self._write(text)

    def _write(self, text: str) -> None:
        paper, t = self.display.paper, self.tile
        x, y = t.x + 8, t.y + t.h - paper.font.height - 8
        with self.lock:
            paper.wipe(x, y, self.text[1])
            self.text = (text, paper.write(x, y, t.w - 16, text))

    def clear(self) -> None:
        """Black until the next stream. The old one may still send pictures."""
        with self.lock:
            self.retry, self.stream, self.pictures = float("inf"), None, {}
            if self.plane:
                self.plane.hide()
            if self.text[0] != self.name:
                self._write(self.name)

    def _refused(self, why: str) -> None:
        """For example when all tiles together are too much for the display chip."""
        with self.lock:
            if not self.plane or self.retry == float("inf"):
                return  # the stream ended in the meantime
            self.plane.hide()  # an old picture must not look like live video. It also holds memory of the chip.
            self._write(f"{self.name} - cannot be shown".lstrip(" -"))
            self.retry = time.monotonic() + RETRY
            if not self.complained:
                self.complained = True
                LOG.warning("Tile %d cannot be shown, the display refused a picture of %dx%d: %s",
                            self.tile.index + 1, *self.size, why)

    def close(self) -> None:
        with self.lock:
            self.set_label("")
            if self.plane:
                self.display.give(self.plane)
                self.plane = None


class PiScreen:
    """The screen for GstPlayer."""

    sink = "appsink emit-signals=true max-buffers=1 drop=true"
    audio_sink = "alsasink"

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.agent = App(cfg, make_player=lambda tile: GstPlayer(tile, self))

    def decoder(self, software: Optional[str]) -> str:
        if not software and Gst.ElementFactory.find(HARDWARE):
            # The decoder cannot say "full range", which is what UniFi cameras send, and takes no stream with colors or
            # a profile that it does not list. So it always hears the same, and Surface._color reads what the camera
            # says. The driver starts with I420, and GStreamer before 1.26.4 can give no picture when it must change that.
            return (f'capssetter name=camera caps="video/x-h264,colorimetry=bt709,profile=high" ! '
                    f"{HARDWARE} capture-io-mode=dmabuf ! video/x-raw,format={{I420,NV12}}")
        return f"{software or 'avdec_h264'} ! videoconvert ! video/x-raw,format={self.software_format}"

    async def add(self, tile: Tile) -> Surface:
        return Surface(self, tile)

    def run(self) -> int:
        Gst.init(None)
        try:
            self.display = Display()
        except (OSError, RuntimeError) as exc:
            LOG.error("%s", exc)
            return 1  # systemd tries again, so the wall starts when the screen is switched on
        self.software_format = "NV12" if fourcc("NV12") in self.display.free[0].formats else "BGRx"
        self.cfg.display.width, self.cfg.display.height = self.display.width, self.display.height
        if not Gst.ElementFactory.find(HARDWARE):
            LOG.warning("No hardware decoder for H.264 found. The processor decodes, which is too much for a small board.")
        try:
            return asyncio.run(self.agent.run())
        finally:
            self.display.close()
