"""The whole screen of a Raspberry Pi without a desktop. The counterpart of macwindow.py.

The program vvplay (player/vvplay.c) has the screen and plays the videos. This file tells it what to play, and where.
It starts the connection to each camera, gives it to vvplay, and has no work with the pictures.
"""

from __future__ import annotations

import asyncio
import gzip
import itertools
import logging
import os
import shutil
import socket
import struct
import subprocess
import sys
from pathlib import Path
from typing import Optional

from . import rtsp
from .app import App
from .config import Config
from .layouts import Tile

LOG = logging.getLogger(__name__)

FONTS = "/usr/share/consolefonts/Lat15-TerminusBold{}.psf.gz"
CONNECT = 10  # seconds for the start of a stream
STALL = 15  # seconds without a new picture count as a dead stream, at the start too
LINE = 6144  # pixels in one line of all pictures together: the line memory of the display chip in a Pi 0 to 3, 48 K words
MEMBUS = (1 << 30) + (1 << 29)  # bytes a second that the display chip may read. vc4_load_tracker_atomic_check() refuses more
NAME_ROWS = 32  # a name is at most 24 rows of 2 bytes, as wide as its tile


def limits(display, tiles: int, hz: int) -> None:
    """What the display chip of a Pi 0 to 3 can show, for the screen that vvplay found. The names keep their share of
    MEMBUS. The room that is left goes to sharper pictures."""
    display.max_tiles, display.max_line, display.refresh = tiles, LINE, hz
    display.max_membus = MEMBUS - tiles * display.width * NAME_ROWS * 2 * hz
    display.sharpen = True


class Font:
    """A console font (PSF version 2). It needs no font library."""

    def __init__(self, size: str) -> None:
        data = gzip.open(FONTS.format(size)).read()
        magic, _, start, _, count, step, self.height, self.width = struct.unpack("<8I", data[:32])
        if magic != 0x864AB572:
            raise ValueError("not a PSF2 font")
        self.glyphs = [data[start + i * step:start + (i + 1) * step] for i in range(count)]
        self.index = {}
        for i, chars in enumerate(data[start + count * step:].split(b"\xff")[:count]):
            for ch in chars.split(b"\xfe")[0].decode("utf-8", "ignore"):
                self.index.setdefault(ch, i)

    def draw(self, text: str) -> tuple[int, bytes]:
        """The width, and one bit for each pixel. Each row starts with a new byte. Half a letter of space on both sides."""
        step, space = (self.width + 7) // 8, self.width // 2
        glyphs = [self.glyphs[self.index.get(ch, self.index.get("?", 0))] for ch in text]
        width, out = self.width * len(text) + 2 * space, b""
        row = (width + 7) // 8
        for y in range(self.height):
            line = 0
            for g in glyphs:
                line = line << self.width | int.from_bytes(g[y * step:(y + 1) * step], "big") >> (step * 8 - self.width)
            out += (line << (row * 8 - width + space)).to_bytes(row, "big")
        return width, out


class PiPlayer:
    """Plays one tile."""

    streams = itertools.count(1)  # a late message about an old stream must not end the new one

    def __init__(self, tile: Tile, screen: "PiScreen") -> None:
        self.tile, self.screen = tile, screen
        self.name, self.text = "", ""  # what the tile should say, and what it says
        self.number = 0
        self.stream: Optional[rtsp.Stream] = None
        self.sound: Optional[subprocess.Popen] = None
        self._ended = asyncio.Event()

    async def open(self) -> None:
        self.screen.players[self.tile.index] = self

    async def load(self, url: str, *, name: str, audio: bool, software: bool, volume: int) -> None:
        await self.open()
        self._hang_up()
        self.screen.send(f"stop {self.tile.index}")  # the picture of one camera must not stand under the name of the next one
        self.name = name
        self._say(name)
        self.number, self._ended = next(self.streams), asyncio.Event()
        try:
            async with asyncio.timeout(CONNECT):
                self.stream = await rtsp.connect(url)
        except Exception as exc:
            self._no_video()
            raise ConnectionError(str(exc) or f"no answer in {CONNECT} seconds") from None
        t = self.tile
        self.screen.send(f"play {t.index} {self.number} {t.x} {t.y} {t.w} {t.h} {self.stream.channel}", self.stream.sets,
                         self.stream.sock.fileno())
        if audio:
            # The address goes through standard input, because everybody can read a command line.
            # No buffer: it would keep a line for a program that is dead, and then stdin.close() fails.
            self.sound = subprocess.Popen([sys.executable, "-m", "vviewport.sound"], stdin=subprocess.PIPE, bufsize=0)
            self._tell_sound(url)
            self._tell_sound(volume)

    def heard(self, what: str, number: int, why: str) -> None:
        """A message of vvplay about this tile."""
        if number != self.number:
            return
        if what == "shown":
            self._say(self.name)
        elif what == "refused":  # for example when all tiles together are too much for the display chip
            LOG.warning("Tile %d cannot be shown, the display refused %s", self.tile.index + 1, why)
            self._say(f"{self.name} - cannot be shown".lstrip(" -"))
        elif what == "slow":
            LOG.warning("Tile %d stays live only with gaps: the decoder is slower than its camera. A lower decode_budget helps", self.tile.index + 1)
        elif what == "ended":
            LOG.info("Tile %d: %s", self.tile.index + 1, why)
            self._hang_up()
            self._no_video()
            self._ended.set()

    def _no_video(self) -> None:
        if self.name:
            self._say(f"{self.name} - no video")

    def _say(self, text: str) -> None:
        if text == self.text:
            return
        font, t = self.screen.font, self.tile
        self.text = text
        width, bits = font.draw(text[:(t.w - 16) // font.width - 1]) if text else (0, b"")
        self.screen.send(f"label {t.index} {t.x + 8} {t.y + t.h - font.height - 8} {width} {font.height if width else 0}", bits)

    def _tell_sound(self, what) -> None:
        try:
            self.sound.stdin.write(f"{what}\n".encode())
        except OSError:
            pass  # no sound, for example a screen without speakers. The video plays on

    def _hang_up(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None
        if self.sound:
            self.sound.kill()
            self.sound.wait()
            self.sound.stdin.close()
            self.sound = None

    async def ended(self) -> None:
        await self._ended.wait()

    async def set_volume(self, volume: int) -> None:
        if self.sound:
            self._tell_sound(volume)

    async def close(self) -> None:
        self._hang_up()
        self.number = 0
        self.screen.send(f"close {self.tile.index}")
        self.screen.players.pop(self.tile.index, None)


class PiScreen:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.players: dict[int, PiPlayer] = {}
        self.agent = App(cfg, make_player=lambda tile: PiPlayer(tile, self))
        self.failed = False

    def send(self, line: str, data: bytes = b"", fd: Optional[int] = None) -> None:
        try:
            socket.send_fds(self.link, [line.encode() + b"\n" + data], [] if fd is None else [fd])
        except OSError as exc:
            LOG.error("vvplay does not answer: %s", exc)
            self._gone()

    def _read(self) -> None:
        line = self.link.recv(4096).decode("utf-8", "replace")
        if not line:
            self._gone()
            return
        what, tile, number, *why = line.split(" ", 3)
        if player := self.players.get(int(tile)):
            player.heard(what, int(number), *(why or [""]))

    def _gone(self) -> None:
        """Without vvplay there is no screen. The service starts again."""
        if not self.failed:
            self.failed = True
            LOG.error("vvplay ended")
            asyncio.get_running_loop().remove_reader(self.link)
            self.agent.stop_event.set()

    async def _run(self) -> int:
        self.link.setblocking(False)
        asyncio.get_running_loop().add_reader(self.link, self._read)
        return await self.agent.run()

    def run(self) -> int:
        self.link, other = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        program = shutil.which("vvplay", path=f"{Path(__file__).parents[1] / 'player'}:{os.environ.get('PATH', '')}")
        if not program:
            LOG.error("The program vvplay is not there. deploy/install.sh makes it")
            return 1
        process = subprocess.Popen([program, str(STALL)], stdin=other)
        other.close()
        try:
            hello = self.link.recv(4096).split()
            if not hello:
                return 1  # it said why. systemd tries again, so the wall starts when the screen is switched on
            width, height, tiles, *hz = map(int, hello[1:])
            self.cfg.display.width, self.cfg.display.height = width, height
            limits(self.cfg.display, tiles, hz[0] if hz else 60)
            os.nice(5)  # when there is only one processor, the pictures come first
            self.font = Font("24x12" if height >= 900 else "20x10")
            LOG.info("Screen %dx%d", width, height)
            if self.cfg.display.h265 != "skip":
                LOG.warning("Cameras with H.265 stay black: this board has no decoder chip for them")
                self.cfg.display.h265 = "skip"
            return asyncio.run(self._run()) or int(self.failed)
        finally:
            self.link.close()  # this ends vvplay
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
