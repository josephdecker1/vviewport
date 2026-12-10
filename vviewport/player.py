"""Players. MpvPlayer runs one mpv window per tile and drives it over mpv's JSON IPC socket.

mpv's DRM output cannot share the screen between processes, so tiles run as separate X11 windows
placed with --geometry on a bare X server (no window manager). See deploy/xsession.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from typing import Optional

from .config import DisplayConfig
from .layouts import Tile

LOG = logging.getLogger(__name__)


def screen_size(cfg: DisplayConfig) -> tuple[int, int]:
    if cfg.width and cfg.height:
        return cfg.width, cfg.height
    for cmd, pattern in ((["xrandr", "--current"], r"current (\d+) x (\d+)"),
                         (["xdpyinfo"], r"dimensions:\s+(\d+)x(\d+)")):
        if not shutil.which(cmd[0]):
            continue
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        m = re.search(pattern, out)
        if m:
            return int(m.group(1)), int(m.group(2))
    LOG.warning("Could not read the screen size; using 1920x1080")
    return 1920, 1080


class LogPlayer:
    """No video. Records and logs what would play. Used for headless tests and dry runs."""

    history: list = []  # shared across instances, for tests

    def __init__(self, tile: Tile) -> None:
        self.tile = tile
        self._stop = asyncio.Event()

    async def open(self) -> None:
        pass

    async def load(self, url: str, *, name: str, audio: bool, software: bool, volume: int) -> None:
        LogPlayer.history.append((self.tile.index, url, name))
        LOG.info("[tile %d %dx%d+%d+%d] play %s (%s)%s", self.tile.index + 1, self.tile.w, self.tile.h,
                 self.tile.x, self.tile.y, name or "-", url, " with audio" if audio else "")

    async def ended(self) -> None:
        await self._stop.wait()

    async def set_volume(self, volume: int) -> None:
        pass

    async def close(self) -> None:
        self._stop.set()


class MpvPlayer:
    def __init__(self, tile: Tile, cfg: DisplayConfig) -> None:
        self.tile = tile
        self.cfg = cfg
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.sock_dir = tempfile.mkdtemp(prefix="vviewport-")
        self.sock_path = os.path.join(self.sock_dir, f"tile{tile.index + 1}.sock")
        self.reader: Optional[asyncio.StreamReader] = None
        self.writer: Optional[asyncio.StreamWriter] = None
        self.events: asyncio.Queue = asyncio.Queue()
        self._read_task: Optional[asyncio.Task] = None
        self._req = 0

    def _args(self) -> list[str]:
        t = self.tile
        args = [
            self.cfg.mpv_path,
            "--no-terminal",
            "--idle=yes", "--force-window=yes",
            f"--input-ipc-server={self.sock_path}",
            f"--geometry={t.w}x{t.h}+{t.x}+{t.y}", "--no-border", "--no-keepaspect-window",
            "--ontop=no", "--no-osc", "--no-input-default-bindings", "--input-vo-keyboard=no",
            "--cursor-autohide=always",
            f"--title=vviewport-tile-{t.index + 1}",
            # Live view: as little buffering as mpv allows.
            "--profile=low-latency", "--untimed", "--cache=no", "--demuxer-lavf-o=rtsp_transport=tcp",
            "--network-timeout=10", "--framedrop=decoder+vo",
            f"--hwdec={self.cfg.hwdec}",
            "--osd-level=1", "--osd-font-size=22", "--osd-align-x=left", "--osd-align-y=bottom",
            "--osd-margin-x=8", "--osd-margin-y=6", "--osd-border-size=2",
            "--mute=yes",
        ]
        return args + list(self.cfg.mpv_args)

    async def open(self) -> None:
        await self._spawn()

    async def _spawn(self) -> None:
        await self._kill()
        try:
            os.unlink(self.sock_path)
        except FileNotFoundError:
            pass
        self.proc = await asyncio.create_subprocess_exec(
            *self._args(), stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        for _ in range(100):
            if os.path.exists(self.sock_path):
                try:
                    self.reader, self.writer = await asyncio.open_unix_connection(self.sock_path)
                    break
                except OSError:
                    pass
            if self.proc.returncode is not None:
                raise RuntimeError(f"mpv exited with code {self.proc.returncode}")
            await asyncio.sleep(0.1)
        else:
            await self._kill()  # so the next load() starts a new one
            raise RuntimeError("mpv IPC socket did not appear")
        self.events = asyncio.Queue()
        self._read_task = asyncio.create_task(self._read())

    async def _read(self) -> None:
        assert self.reader is not None
        while True:
            line = await self.reader.readline()
            if not line:
                await self.events.put({"event": "mpv-exit"})
                return
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("event") == "end-file":
                await self.events.put(msg)

    async def _cmd(self, *command) -> None:
        if self.writer is None:
            return
        self._req += 1
        self.writer.write((json.dumps({"command": list(command), "request_id": self._req}) + "\n").encode())
        await self.writer.drain()

    async def load(self, url: str, *, name: str, audio: bool, software: bool, volume: int) -> None:
        if self.proc is None or self.proc.returncode is not None:
            await self._spawn()
        while not self.events.empty():
            self.events.get_nowait()
        await self._cmd("set_property", "hwdec", "no" if software else self.cfg.hwdec)
        # A muted tile must not play the audio track at all. mpv follows the audio clock even when muted, and
        # some cameras' video clock runs faster than their audio clock, so the picture falls behind for good.
        await self._cmd("set_property", "aid", "auto" if audio else "no")
        await self._cmd("set_property", "mute", not audio)
        await self._cmd("set_property", "volume", volume)
        await self._cmd("set_property", "osd-msg1", name.replace("$", "$$"))
        await self._cmd("loadfile", url, "replace")

    async def ended(self) -> None:
        while True:
            ev = await self.events.get()
            if ev.get("event") == "mpv-exit":
                LOG.warning("mpv for tile %d exited", self.tile.index + 1)
                self.proc = None
                return
            if ev.get("reason") in ("eof", "error"):
                if ev.get("reason") == "error":
                    LOG.info("mpv tile %d: %s", self.tile.index + 1, ev.get("file_error", "error"))
                return

    async def set_volume(self, volume: int) -> None:
        await self._cmd("set_property", "volume", volume)

    async def _kill(self) -> None:
        if self._read_task:
            self._read_task.cancel()
            self._read_task = None
        if self.writer:
            self.writer.close()
            self.writer = None
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 3)
            except asyncio.TimeoutError:
                self.proc.kill()
                await self.proc.wait()
        self.proc = None

    async def close(self) -> None:
        await self._kill()
        try:
            os.unlink(self.sock_path)
            os.rmdir(self.sock_dir)
        except OSError:
            pass


def factory(cfg: DisplayConfig):
    if cfg.backend == "log":
        return LogPlayer
    if cfg.backend == "mpv":
        if not shutil.which(cfg.mpv_path):
            raise RuntimeError(f"mpv not found ({cfg.mpv_path}). Install it or set display.backend = \"log\"")
        return lambda tile: MpvPlayer(tile, cfg)
    raise ValueError(f"unknown display.backend {cfg.backend!r}")
