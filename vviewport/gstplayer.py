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

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

from .config import DisplayConfig  # noqa: E402
from .layouts import Tile  # noqa: E402

LOG = logging.getLogger(__name__)

STALL_MS = 15000  # no video for this long counts as a dead stream
CODECS = {"H264": ("rtph264depay", "h264parse", "avdec_h264"), "H265": ("rtph265depay", "h265parse", "avdec_h265")}
AUDIO = "rtpmp4gdepay ! aacparse ! avdec_aac ! audioconvert ! audioresample ! volume name=vol"


class GstPlayer:
    """`screen` names the decoder and the sinks, and makes the surface: .attach(sink), .set_label(text), .close()."""

    def __init__(self, tile: Tile, cfg: DisplayConfig, screen) -> None:
        if not Gst.is_initialized():
            Gst.init(None)
        self.tile = tile
        self.cfg = cfg
        self.screen = screen
        self.surface = None
        self.pipe: Optional[Gst.Pipeline] = None
        self.name = ""
        self.volume = 100
        self._ended = asyncio.Event()

    async def open(self) -> None:
        self.surface = await self.screen.add(self.tile)

    async def load(self, url: str, *, name: str, audio: bool, software: bool, volume: int) -> None:
        if self.surface is None:
            await self.open()
        await self._stop()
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
        src.connect("select-stream", self._want_stream, audio)
        src.connect("pad-added", self._pad_added, pipe, software, loop, self._ended)
        pipe.add(src)
        pipe.get_bus().set_sync_handler(self._on_message, loop, self._ended)
        self.pipe = pipe
        pipe.set_state(Gst.State.PLAYING)

    @staticmethod
    def _want_stream(_src, _num, caps, audio: bool) -> bool:
        """Only ask the console for what this tile uses. A silent tile never receives the sound."""
        s = caps.get_structure(0)
        media, codec = s.get_string("media"), s.get_string("encoding-name")
        return codec in CODECS if media == "video" else media == "audio" and audio and codec == "MPEG4-GENERIC"

    def _pad_added(self, _src, pad, pipe, software: bool, loop, ended: asyncio.Event) -> None:
        """Runs on a GStreamer thread, where an exception would only be printed."""
        try:
            self._connect(pad, pipe, software)
        except Exception:  # noqa: BLE001
            LOG.exception("Tile %d: could not play the stream", self.tile.index + 1)
            loop.call_soon_threadsafe(ended.set)

    def _connect(self, pad, pipe, software: bool) -> None:
        s = pad.get_current_caps().get_structure(0)
        if s.get_string("media") == "audio":
            desc = f"queue ! {AUDIO} ! {self.screen.audio_sink} name=asink sync=false"
        else:
            depay, parse, soft = CODECS[s.get_string("encoding-name")]
            decoder = soft if software else self.screen.decoder
            desc = (f"{depay} ! {parse} ! watchdog timeout={STALL_MS} ! {decoder} ! "
                    f"queue max-size-buffers=1 leaky=downstream ! {self.screen.sink} name=vsink sync=false")
        part = Gst.parse_bin_from_description(desc, True)
        pipe.add(part)  # first, so that stopping the pipeline also stops the parts
        sink, vol = part.get_by_name("vsink"), part.get_by_name("vol")
        if sink:
            self.surface.set_label(self.name)
            self.surface.attach(sink)
        if vol:
            vol.set_property("volume", self.volume / 100)
        pad.link(part.get_static_pad("sink"))
        part.sync_state_with_parent()

    def _on_message(self, _bus, msg, loop, ended: asyncio.Event):
        """Runs on a GStreamer thread."""
        if msg.type in (Gst.MessageType.ERROR, Gst.MessageType.EOS):
            why = msg.parse_error()[0].message if msg.type == Gst.MessageType.ERROR else "end of stream"
            if not ended.is_set():
                LOG.info("Tile %d: %s", self.tile.index + 1, why)
                if self.surface and self.name:
                    self.surface.set_label(f"{self.name} - no video")
            loop.call_soon_threadsafe(ended.set)
        return Gst.BusSyncReply.DROP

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
            # Can wait on the network and on the main thread, so it must not block the event loop.
            await asyncio.get_running_loop().run_in_executor(None, pipe.set_state, Gst.State.NULL)

    async def close(self) -> None:
        await self._stop()
        if self.surface:
            self.surface.close()
            self.surface = None
