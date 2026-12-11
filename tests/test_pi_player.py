"""What piscreen.py tells vvplay, and what it does with the answers. No screen and no C program."""

import asyncio
import gzip
import os
import socket
import struct
import sys
from types import SimpleNamespace

import pytest

from vviewport import piscreen
from vviewport.config import Config
from vviewport.layouts import Tile
from vviewport.rtsp import Stream


@pytest.fixture
def font(monkeypatch, tmp_path):
    """Two letters of 12x2 pixels, I and O."""
    glyphs = bytes([0b10000001, 0b00010000, 0b01111110, 0b11100000]) + bytes([0xFF, 0xF0, 0, 0])
    data = struct.pack("<8I", 0x864AB572, 0, 32, 1, 2, 4, 2, 12) + glyphs + b"I\xffO\xc3\x96\xff"
    (tmp_path / "x.gz").write_bytes(gzip.compress(data))
    monkeypatch.setattr(piscreen, "FONTS", str(tmp_path / "{}.gz"))
    return piscreen.Font("x")


def test_a_name_becomes_one_bit_for_each_pixel(font):
    width, bits = font.draw("IÖ")
    assert width == 6 + 12 + 12 + 6
    rows = [f"{int.from_bytes(bits[i:i + 5], 'big'):040b}" for i in (0, 5)]
    assert rows == ["000000" + "100000010001" + "111111111111" + "000000" + "0000",
                    "000000" + "011111101110" + "000000000000" + "000000" + "0000"]


class Screen:
    def __init__(self):
        self.players, self.sent = {}, []
        self.font = SimpleNamespace(width=10, height=20, draw=lambda text: (10 * len(text) + 10, text.encode()))

    def send(self, line, data=b"", fd=None):
        self.sent.append((line, data) if fd is None else (line, data, os.fstat(fd).st_ino))

    def take(self):
        sent, self.sent = self.sent, []
        return sent


@pytest.fixture
def cameras(monkeypatch):
    """Connections that rtsp.connect() gives. An exception in the list gets raised."""
    made = []

    async def connect(url):
        if isinstance(made[0], Exception):
            raise made.pop(0)
        ours, theirs = socket.socketpair()
        stream = Stream(ours, url, sets=b"sets", channel=2, session="1")
        stream.other = theirs
        made.append(stream)
        return stream
    monkeypatch.setattr(piscreen.rtsp, "connect", connect)
    made.append(None)
    return made


def load(player, name="Yard"):
    return player.load("rtsp://x/y", name=name, audio=False, software=False, volume=0)


@pytest.mark.asyncio
async def test_the_life_of_a_tile(cameras):
    screen = Screen()
    player = piscreen.PiPlayer(Tile(3, 100, 50, 640, 480), screen)
    await load(player)
    n, stream = player.number, cameras[-1]
    assert screen.take() == [("stop 3", b""), ("label 3 108 502 50 20", b"Yard"), (f"play 3 {n} 100 50 640 480 2", b"sets", os.fstat(stream.sock.fileno()).st_ino)]
    player.heard("shown", n, "")
    assert screen.take() == []  # the name is there already
    player.heard("refused", n, "too much")
    assert screen.take() == [("label 3 108 502 230 20", b"Yard - cannot be shown")]
    player.heard("shown", n, "")
    assert screen.take() == [("label 3 108 502 50 20", b"Yard")]
    player.heard("ended", n, "no picture")
    assert screen.take() == [("label 3 108 502 160 20", b"Yard - no video")]
    await asyncio.wait_for(player.ended(), 1)
    assert stream.sock.fileno() == -1 and stream.other.recv(100).startswith(b"TEARDOWN")

    await load(player)
    screen.take()
    player.heard("ended", n, "late news about the stream before this one")
    assert screen.take() == [] and not player._ended.is_set()
    await player.close()
    assert screen.take() == [("close 3", b"")] and screen.players == {} and cameras[-1].sock.fileno() == -1
    player.heard("ended", player.number + 1, "")
    assert screen.take() == []


@pytest.mark.asyncio
async def test_a_camera_that_does_not_answer(cameras, monkeypatch):
    screen = Screen()
    player = piscreen.PiPlayer(Tile(0, 0, 0, 640, 480), screen)
    cameras[:] = [OSError("no route")]
    with pytest.raises(ConnectionError, match="no route"):
        await load(player)
    assert [line for line, *_ in screen.take()] == ["stop 0", "label 0 8 452 50 20", "label 0 8 452 160 20"]

    async def never(_url):
        await asyncio.sleep(60)
    monkeypatch.setattr(piscreen.rtsp, "connect", never)
    monkeypatch.setattr(piscreen, "CONNECT", 0.05)
    with pytest.raises(ConnectionError, match="no answer"):
        await load(player)


@pytest.mark.asyncio
async def test_without_names(cameras):
    """show_names = false. Only a refusal says something."""
    screen = Screen()
    player = piscreen.PiPlayer(Tile(0, 0, 0, 640, 480), screen)
    await load(player, name="")
    assert [line.split()[0] for line, *_ in screen.take()] == ["stop", "play"]
    player.heard("refused", player.number, "too much")
    player.heard("shown", player.number, "")
    player.heard("ended", player.number, "")
    assert screen.take() == [("label 0 8 452 160 20", b"cannot be shown"), ("label 0 8 452 0 0", b"")]


def test_a_long_name_stays_in_its_tile(cameras):
    screen = Screen()
    player = piscreen.PiPlayer(Tile(0, 0, 0, 200, 100), screen)
    player._say("A camera with a very long name")
    (line, text), = screen.take()
    assert text == b"A camera with a v" and int(line.split()[4]) <= 200 - 16


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS does not have this kind of socket")
@pytest.mark.parametrize("program,result", [(None, 1), ("exit 1", 1), ("printf 'screen 1920 1080 9' >&0; sleep 0.3", 1)])
def test_without_vvplay_the_app_ends(monkeypatch, tmp_path, font, program, result):
    """Not there, no screen, or it dies later. systemd starts the app again."""
    if program:
        (tmp_path / "vvplay").write_text(f"#!/bin/sh\n{program}\n")
        (tmp_path / "vvplay").chmod(0o755)
    monkeypatch.setattr(piscreen.shutil, "which", lambda _name, path: str(tmp_path / "vvplay") if program else None)
    monkeypatch.setattr(piscreen, "Font", lambda _size: font)
    monkeypatch.setattr(piscreen.os, "nice", lambda _n: None)
    cfg = Config()
    screen = piscreen.PiScreen(cfg)
    stop = asyncio.Event()

    async def run():
        await asyncio.wait_for(stop.wait(), 5)
        return 0
    screen.agent = SimpleNamespace(run=run, stop_event=stop)
    assert screen.run() == result
    if program and "screen" in program:
        assert (cfg.display.width, cfg.display.height, cfg.display.max_tiles, cfg.display.max_line) == (1920, 1080, 9, 6144)
        assert cfg.display.h265 == "skip"
