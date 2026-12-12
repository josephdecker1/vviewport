"""GstPlayer: one GStreamer pipeline per tile, all in this process. It draws on a surface the screen gives it.

Compared with MpvPlayer there is no process per tile, and the picture never waits for a clock: the video sink
shows each frame when it arrives, so a camera with a wrong video clock still stays live, with sound or without.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional

os.environ.setdefault("GIO_USE_PROXY_RESOLVER", "dummy")  # the console is on the LAN, never behind a proxy

import gi  # noqa: E402

for name in ("Gst", "GstVideo"):
    gi.require_version(name, "1.0")
from gi.repository import Gst, GstVideo  # noqa: E402

from .layouts import Tile  # noqa: E402

# PyGObject makes a type when it is first used. When two tiles start at the same moment, it makes the type twice, and
# one of them fails. So make the types that the GStreamer threads use here, before there are threads.
for name in ("Bin", "Buffer", "BufferPool", "Caps", "Element", "GhostPad", "MapInfo", "Memory", "Pad", "Query", "Sample",
             "Structure"):
    getattr(Gst, name)
for name in ("VideoColorimetry", "VideoInfo", "VideoMeta"):
    getattr(GstVideo, name)

LOG = logging.getLogger(__name__)

STALL = 15.0  # seconds without a new picture count as a dead stream, at the start too
CODECS = {"H264": ("rtph264depay", "h264parse", "avdec_h264"), "H265": ("rtph265depay", "h265parse", "avdec_h265")}
AUDIO = "rtpmp4gdepay ! aacparse ! avdec_aac ! audioconvert ! audioresample ! volume name=vol"


class GstPlayer:
    """`screen` chooses the decoder and the sinks, and makes the surface: .attach(sink), .set_label(text), .clear(), .close().

    The caller runs Gst.init() first. After an install that can take minutes on a Mac, too long for the event loop.
    """

    def __init__(self, tile: Tile, screen) -> None:
        self.tile = tile
        self.screen = screen
        self.surface = None
        self.pipe: Optional[Gst.Pipeline] = None
        self.name = ""
        self.volume = 100
        self.sound_works = True
        self._ended = asyncio.Event()
        self._bus_fd = -1
        self._check: Optional[asyncio.TimerHandle] = None
        self._stopping: Optional[asyncio.Future] = None

    async def open(self) -> None:
        self.surface = await self.screen.add(self.tile)

    async def load(self, url: str, *, name: str, audio: bool, software: bool, volume: int) -> None:
        if self.surface is None:
            await self.open()
        await self._stop()
        self.surface.clear()  # the picture of one camera must not stand under the name of the next one
        if name != self.name:
            self.name = name
            self.surface.set_label(name)
        self.volume = volume
        self._ended = asyncio.Event()
        loop = asyncio.get_running_loop()
        pipe = Gst.Pipeline.new(f"tile-{self.tile.index + 1}")
        src = Gst.ElementFactory.make("rtspsrc")
        src.set_property("location", url)
        src.set_property("protocols", "tcp")
        src.set_property("latency", 100)
        src.set_property("tcp-timeout", 10_000_000)  # microseconds
        src.connect("select-stream", self._want_stream, audio and self.sound_works)
        src.connect("pad-added", self._pad_added, software, loop)  # passing `pipe` here would keep it alive forever
        pipe.add(src)
        self.pipe = pipe
        self._bus_fd = pipe.get_bus().get_pollfd().fd
        loop.add_reader(self._bus_fd, self._read_bus)
        self._check = loop.call_later(STALL / 5, self._check_alive, 0, loop.time())
        pipe.set_state(Gst.State.PLAYING)

    @staticmethod
    def _want_stream(_src, _num, caps, audio: bool) -> bool:
        """Only ask the console for what this tile uses. A silent tile never receives the sound."""
        s = caps.get_structure(0)
        media, codec = s.get_string("media"), s.get_string("encoding-name")
        return codec in CODECS if media == "video" else media == "audio" and audio and codec == "MPEG4-GENERIC"

    def _pad_added(self, src, pad, software: bool, loop) -> None:
        """Runs on a GStreamer thread, where an exception would only be printed."""
        try:
            self._connect(pad, src.get_parent(), software)
        except Exception as exc:  # noqa: BLE001
            loop.call_soon_threadsafe(self._end, f"could not play the stream: {exc!r}")

    def _connect(self, pad, pipe, software: bool) -> None:
        caps = pad.get_current_caps()
        if not caps:
            return  # the pipeline stops already
        s = caps.get_structure(0)
        if s.get_string("media") == "audio":
            desc = f"queue ! {AUDIO} ! {self.screen.audio_sink} name=asink sync=false"
        else:
            depay, parse, soft = CODECS[s.get_string("encoding-name")]
            decoder = self.screen.decoder(soft if software else None)
            # "pictures" counts what comes out of the decoder, so that a decoder that gives nothing is noticed too.
            desc = (f"{depay} ! {parse} ! {decoder} ! identity name=pictures silent=true ! "
                    f"queue max-size-buffers=1 leaky=downstream ! {self.screen.sink} name=vsink sync=false")
        part = Gst.parse_bin_from_description(desc, True)
        part.set_name(s.get_string("media"))
        pipe.add(part)  # first, so that stopping the pipeline also stops the parts
        sink, vol = part.get_by_name("vsink"), part.get_by_name("vol")
        if sink:
            self.surface.set_label(self.name)
            self.surface.attach(sink)
        if vol:
            vol.set_property("volume", self.volume / 100)
        pad.link(part.get_static_pad("sink"))
        part.sync_state_with_parent()

    def _read_bus(self) -> None:
        """Runs on the event loop. (A bus sync handler would leak: Python cannot drop a message correctly.)"""
        bus = self.pipe.get_bus()
        while msg := bus.pop():
            if msg.type == Gst.MessageType.ERROR:
                sound = self.pipe.get_by_name("audio")
                if sound and msg.src.has_as_ancestor(sound):  # for example a screen without speakers
                    LOG.warning("Tile %d plays without sound from now on", self.tile.index + 1)
                    self.sound_works = False
                self._end(msg.parse_error()[0].message)
            elif msg.type == Gst.MessageType.EOS:
                self._end("end of stream")

    def _check_alive(self, before: int, since: float) -> None:
        """(GStreamer's own watchdog element only starts to count after the first picture.)"""
        loop, counter = asyncio.get_running_loop(), self.pipe.get_by_name("pictures")
        pictures = counter.get_property("stats").get_value("num-buffers") if counter else 0
        if pictures != before:
            before, since = pictures, loop.time()
        if loop.time() - since < STALL:
            self._check = loop.call_later(STALL / 5, self._check_alive, before, since)
        else:
            self._end(f"no picture for {STALL:.0f} seconds, {before} before that" if counter else
                      "the stream opened, but no video came")

    def _end(self, why: str) -> None:
        if not self._ended.is_set():
            LOG.info("Tile %d: %s", self.tile.index + 1, why)
            self.surface.clear()  # an old picture must not look like live video
            if self.name:
                self.surface.set_label(f"{self.name} - no video")
            self._ended.set()

    async def ended(self) -> None:
        await self._ended.wait()

    async def set_volume(self, volume: int) -> None:
        self.volume = volume
        vol = self.pipe.get_by_name("vol") if self.pipe else None
        if vol:
            vol.set_property("volume", volume / 100)

    async def _stop(self) -> None:
        pipe, self.pipe = self.pipe, None
        if pipe:
            loop = asyncio.get_running_loop()
            loop.remove_reader(self._bus_fd)
            self._check.cancel()
            # Can wait on the network and on the main thread, so it must not block the event loop.
            self._stopping = loop.run_in_executor(None, pipe.set_state, Gst.State.NULL)
        if self._stopping:  # also when the caller before us was cancelled: the surface must outlive the pipeline
            await asyncio.shield(self._stopping)

    async def close(self) -> None:
        await self._stop()
        if self.surface:
            self.surface.close()
            self.surface = None
