"""Tile playback rules found on the first real console test (UDM Pro, 2026-12-09)."""

import asyncio
from types import SimpleNamespace

import pytest

from vviewport.config import DisplayConfig
from vviewport.display import TilePlan, TileRunner
from vviewport.layouts import Tile
from vviewport.player import MpvPlayer

TILE = Tile(0, 0, 0, 640, 360)


class FakePlayer:
    """Plays every address until the runner moves on, except the cameras in `dead`, which end at once."""

    dead: tuple = ()
    open_fails = False

    def __init__(self, _tile):
        self.loads = []

    async def open(self):
        if self.open_fails:
            raise RuntimeError("no window")

    async def close(self): ...

    async def load(self, url, **_kw):
        self.loads.append(url)

    async def ended(self):
        if not any(cam in self.loads[-1] for cam in self.dead):
            await asyncio.Event().wait()


class Protect:
    """Hands out numbered addresses. `down` makes every request fail."""

    def __init__(self, delay=0.0):
        self.count, self.delay, self.down = 0, delay, False

    async def resolver(self, cam, _channel):
        await asyncio.sleep(self.delay)
        if self.down:
            raise RuntimeError("not connected")
        self.count += 1
        return f"rtsp://x/{cam}-{self.count}"


def make_runner(cams, protect, player=FakePlayer, **plan):
    wall = SimpleNamespace(player_factory=player, resolver=protect.resolver, cfg=DisplayConfig(), volume=100,
                           cameras={c: {"id": c, "name": c} for c in cams})
    return TileRunner(TilePlan(TILE, list(cams), channel=1, **plan), wall)


async def until(cond):
    async with asyncio.timeout(8):
        while not cond():
            await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_every_load_asks_protect_for_a_new_address():
    r = make_runner("ab", Protect(), cycle_interval=0.01)
    r.start()
    await until(lambda: len(r.player.loads) >= 4)
    await r.stop()
    assert r.player.loads[:4] == ["rtsp://x/a-1", "rtsp://x/b-2", "rtsp://x/a-3", "rtsp://x/b-4"]


@pytest.mark.asyncio
async def test_cycling_goes_on_with_the_last_address_when_protect_does_not_answer():
    protect = Protect()
    r = make_runner("ab", protect, cycle_interval=0.01)
    r.start()
    await until(lambda: len(r.player.loads) >= 2)
    protect.down = True
    n = len(r.player.loads)
    await until(lambda: len(r.player.loads) >= n + 3)
    await r.stop()


@pytest.mark.asyncio
async def test_motion_during_the_address_request_is_not_lost():
    r = make_runner("ab", Protect(delay=0.05), cycle_mode="motion")
    r.start()
    await asyncio.sleep(0.01)  # the runner picked a and waits for its address
    r.on_motion("b")
    await until(lambda: r.player.loads and "/b-" in r.player.loads[-1])
    await r.stop()


@pytest.mark.asyncio
async def test_a_cycling_tile_moves_past_an_offline_camera():
    r = make_runner("ab", Protect(), player=type("P", (FakePlayer,), {"dead": ("/a-",)}), cycle_interval=60)
    r.start()
    await until(lambda: r.player.loads and "/b-" in r.player.loads[-1])
    await r.stop()


@pytest.mark.asyncio
async def test_a_tile_survives_a_player_that_does_not_open():
    r = make_runner("a", Protect(), player=type("P", (FakePlayer,), {"open_fails": True}))
    r.start()
    await until(lambda: r.player.loads)
    await r.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("audio,aid", [(False, "no"), (True, "auto")])
async def test_silent_tiles_do_not_play_the_audio_track(audio, aid):
    # mpv follows the audio clock even when muted. One camera's video and audio clocks differ by 2x,
    # so its muted tile ran at half speed. This checks the command; a real mpv obeyed it on 2026-12-09.
    p = MpvPlayer(TILE, DisplayConfig())
    p.proc = SimpleNamespace(returncode=None)
    sent = []

    async def record(*command):
        sent.append(command)

    p._cmd = record
    await p.load("rtsp://x/a", name="A", audio=audio, software=False, volume=50)
    p.proc = None
    open(p.sock_path, "w").close()
    await p.close()  # removes the temp folder
    assert sent.index(("set_property", "aid", aid)) < sent.index(("loadfile", "rtsp://x/a", "replace"))


@pytest.mark.asyncio
async def test_a_motion_tile_stays_with_its_camera_after_one_drop():
    class DropsOnce(FakePlayer):
        async def ended(self):
            if len(self.loads) > 1:
                await asyncio.Event().wait()

    r = make_runner("abc", Protect(), player=DropsOnce, cycle_mode="motion")
    r.pos = 1
    r.start()
    await until(lambda: len(r.player.loads) >= 2)
    await r.stop()
    assert ["/b-" in url for url in r.player.loads] == [True, True]


@pytest.mark.asyncio
async def test_a_player_without_a_socket_is_stopped_so_the_next_load_starts_one(tmp_path, monkeypatch):
    fake = tmp_path / "mpv"
    fake.write_text("#!/bin/sh\nexec sleep 30\n")
    fake.chmod(0o755)
    p = MpvPlayer(TILE, DisplayConfig(mpv_path=str(fake)))
    real_sleep = asyncio.sleep
    monkeypatch.setattr("vviewport.player.asyncio.sleep", lambda _s: real_sleep(0))
    with pytest.raises(RuntimeError, match="socket"):
        await p.open()
    assert p.proc is None
    open(p.sock_path, "w").close()
    await p.close()
