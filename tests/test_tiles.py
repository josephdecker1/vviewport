"""Tile playback rules found on the first real console test (UDM Pro, 2026-12-09)."""

import asyncio
from types import SimpleNamespace

import pytest

from vviewport.config import DisplayConfig
from vviewport.display import TilePlan, TileRunner
from vviewport.layouts import Tile
from vviewport.player import MpvPlayer

TILE = Tile(0, 0, 0, 640, 360)


class OneShotPlayer:
    """Every load plays forever; the runner moves on when the cycle timer fires."""

    def __init__(self, _tile):
        self.loads = []

    async def open(self): ...
    async def close(self): ...

    async def load(self, url, **_kw):
        self.loads.append(url)

    async def ended(self):
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_every_load_asks_protect_for_a_new_address():
    # Protect refused addresses that were a few hours old. A cycling tile that kept them went blank.
    asked = []

    async def resolver(cam, channel):
        asked.append(cam)
        return f"rtsp://x/{cam}-{len(asked)}"

    cams = {c: {"id": c, "name": c} for c in ("a", "b")}
    wall = SimpleNamespace(player_factory=OneShotPlayer, resolver=resolver, cameras=cams, cfg=DisplayConfig(),
                           volume=100)
    runner = TileRunner(TilePlan(TILE, ["a", "b"], cycle_interval=0.01, channel=1), wall)
    runner.start()
    while len(runner.player.loads) < 5:
        await asyncio.sleep(0.01)
    await runner.stop()
    assert runner.player.loads[:5] == ["rtsp://x/a-1", "rtsp://x/b-2", "rtsp://x/a-3", "rtsp://x/b-4", "rtsp://x/a-5"]


@pytest.mark.asyncio
@pytest.mark.parametrize("audio,aid", [(False, "no"), (True, "auto")])
async def test_silent_tiles_do_not_play_the_audio_track(audio, aid):
    # mpv follows the audio clock even when muted. One camera's video and audio clocks differ by 2x,
    # so its muted tile ran at half speed and fell hours behind.
    p = MpvPlayer(TILE, DisplayConfig())
    p.proc = SimpleNamespace(returncode=None)
    sent = []

    async def record(*command):
        sent.append(command)

    p._cmd = record
    await p.load("rtsp://x/a", name="A", audio=audio, software=False, volume=50)
    assert ("set_property", "aid", aid) in sent
    assert sent.index(("set_property", "aid", aid)) < sent.index(("loadfile", "rtsp://x/a", "replace"))
