"""Turn a Protect live view into tiles on the screen, and keep them playing.

plan() is a pure function: configure body + screen size + settings -> one TilePlan per tile.
Wall runs the plan: one TileRunner per tile, slot cycling by time or motion, restarts on failure.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from .config import DisplayConfig
from .layouts import PREFER_HQ, Tile, tiles

LOG = logging.getLogger(__name__)

QUALITY_CHANNEL = {"high": 0, "medium": 1, "low": 2}
SOFTWARE_COST = 4  # software decode of a frame costs about this many hardware frames on a Pi
# Sharper pictures fill the decoder up to this share of decode_budget. A Pi Zero W kept every camera at full rate
# at 89 % by this count (2026-12-11, decoder delay 13 to 17 ms). Its real load was 83 %: a Wyze camera sends
# 15 pictures a second where Protect lists 30. Nobody measured more, so a view only reaches 100 % by its own streams.
SHARPEN_SHARE = 0.9
MOTION_DWELL = 3.0  # seconds before a motion slot may switch again (spec: 3 s timeout)

Resolver = Callable[[str, int], Awaitable[str]]


@dataclass
class TilePlan:
    tile: Tile
    cameras: list[str]
    cycle_mode: str = "time"
    cycle_interval: int = 10
    prefer_hq: bool = False
    channel: Optional[int] = None  # None = leave the tile blank
    software: bool = False  # decode in software (H.265 on a Pi 3)
    audio: bool = False
    reason: str = ""

    def key(self) -> tuple:
        t = self.tile
        return (t.x, t.y, t.w, t.h, tuple(self.cameras), self.cycle_mode, self.cycle_interval,
                self.channel, self.software, self.audio)


def _channels(cam: dict) -> dict[int, dict]:
    out = {}
    for ch in cam.get("channels") or []:
        if isinstance(ch, dict) and ch.get("enabled", True) and isinstance(ch.get("id"), int) and ch["id"] >= 0:
            out[ch["id"]] = ch
    return out


def _cost(ch: dict) -> float:
    fps = ch.get("fps") or 30
    if fps <= 0:
        fps = 30
    return float(ch.get("width") or 1280) * float(ch.get("height") or 720) * float(fps)


def channel_for(cam: dict, want: int) -> Optional[int]:
    """Nearest enabled channel at or below the wanted quality (higher id = lower quality)."""
    chans = _channels(cam)
    if not chans:
        return want  # Protect sent no channel list; ask for what we want and let it decide
    for cid in sorted(chans):
        if cid >= want:
            return cid
    return max(chans)


def _online(cam: dict) -> bool:
    """Protect says isConnected false for an offline camera. Its tile waits for it and takes no room from the others."""
    return cam.get("isConnected") is not False


def _stream(cam: dict, want: int) -> dict:
    cid = channel_for(cam, want)
    return (_channels(cam).get(cid) if cid is not None else None) or {}


def _is_h265(cam: dict) -> bool:
    return str(cam.get("videoCodec") or "").lower() in ("h265", "hevc")


def plan(configure: dict, width: int, height: int, cfg: DisplayConfig) -> list[TilePlan]:
    liveview = configure.get("liveview") or {}
    layout = int(liveview.get("layout") or 1)
    slots = [s for s in (liveview.get("slots") or []) if isinstance(s, dict)]
    cams = {c["id"]: c for c in (configure.get("cameras") or []) if isinstance(c, dict) and c.get("id")}
    out: list[TilePlan] = []
    for tile in tiles(layout, width, height, cfg.gap):
        slot = slots[tile.index] if tile.index < len(slots) else {}
        ids = [c for c in (slot.get("cameras") or []) if isinstance(c, str)]
        known = [c for c in ids if c in cams]
        p = TilePlan(
            tile=tile, cameras=known, cycle_mode=str(slot.get("cycleMode") or "time"),
            cycle_interval=max(1, int(slot.get("cycleInterval") or 10)),
            prefer_hq=(layout, tile.index) in PREFER_HQ,
        )
        if not known:
            p.reason = "empty slot" if not ids else "camera not in configure"
            out.append(p)
            continue
        if cfg.h265 == "skip" and all(_is_h265(cams[c]) for c in known):
            p.reason = "H.265 skipped"
            out.append(p)
            continue
        if cfg.h265 == "skip":
            p.cameras = [c for c in known if not _is_h265(cams[c])]
        p.software = cfg.h265 == "software" and any(_is_h265(cams[c]) for c in p.cameras)
        p.audio = layout == 1 and any(cams[c].get("isMicEnabled") for c in p.cameras)
        p.channel = _first_channel(p, cams, cfg)
        out.append(p)
    _fit_budget(out, cams, cfg)
    if cfg.sharpen and cfg.max_membus and cfg.quality.lower() == "auto":  # only kms knows the display chip's limit
        _sharpen(out, cams, cfg)
    return out


def _first_channel(p: TilePlan, cams: dict, cfg: DisplayConfig) -> Optional[int]:
    q = cfg.quality.lower()
    if q in QUALITY_CHANNEL:
        want = QUALITY_CHANNEL[q]
    elif p.prefer_hq:
        want = 0
    else:
        # Smallest stream that is at least 3/4 as wide as the tile.
        want = 2
        for cid in (2, 1, 0):
            widths = [_channels(cams[c]).get(cid, {}).get("width") for c in p.cameras]
            widths = [w for w in widths if w]
            if widths and min(widths) >= p.tile.w * 0.75:
                want = cid
                break
            want = cid
    # Respect the decoder's size limit.
    while want <= 2 and cfg.max_stream_pixels and any(_too_big(cams[c], want, cfg) for c in p.cameras):
        want += 1
    if want > 2:
        p.reason = "every stream is larger than max_stream_pixels"
        return None
    return want


def _too_big(cam: dict, want: int, cfg: DisplayConfig) -> bool:
    cid = channel_for(cam, want)
    ch = _channels(cam).get(cid) if cid is not None else None
    if not ch:
        return False
    return (ch.get("width") or 0) * (ch.get("height") or 0) > cfg.max_stream_pixels


def tile_cost(p: TilePlan, cams: dict) -> float:
    if p.channel is None:
        return 0.0
    worst = 0.0
    for c in p.cameras:
        if not _online(cams[c]):
            continue
        cid = channel_for(cams[c], p.channel)
        ch = _channels(cams[c]).get(cid) if cid is not None else None
        cost = _cost(ch) if ch else 1280 * 720 * 30
        if p.software and _is_h265(cams[c]):
            cost *= SOFTWARE_COST
        worst = max(worst, cost)
    return worst


def line_cost(p: TilePlan, cams: dict) -> int:
    """Pixels that the display chip of a Pi 0 to 3 keeps for each line of this tile (__vc4_lbm_size() in the kernel)."""
    if p.channel is None:
        return 0
    chans = [_channels(cams[c]).get(channel_for(cams[c], p.channel), {}) for c in p.cameras if _online(cams[c])]
    widths = [ch.get("width") or 1280 for ch in chans]
    return max((w if 3 * p.tile.w >= 2 * w else p.tile.w for w in widths), default=0)


def membus_cost(p: TilePlan, cams: dict, refresh: int) -> int:
    """Bytes a second that the display chip reads for this tile, counted as vc4_plane_calc_load() counts them for NV12:
    each plane of the picture once for every started step of shrinking (720 lines into 358 are 3), at each refresh."""
    if p.channel is None:
        return 0
    worst = 0
    for c in p.cameras:
        if not _online(cams[c]):
            continue
        ch = _stream(cams[c], p.channel)
        w, h = ch.get("width") or 1280, ch.get("height") or 720
        shown = (p.tile.w * h + w // 2) // w  # as vvplay's put() places it: as large as possible in the tile
        shown = max(1, min(shown, p.tile.h))
        brightness = w * h * -(-h // shown)
        color = (w // 2) * (h // 2) * -(-(h // 2) // shown) * 2
        worst = max(worst, (brightness + color) * refresh)
    return worst


def _limits(cfg: DisplayConfig) -> tuple:
    return ((cfg.decode_budget, tile_cost, "over decode budget"),
            (cfg.max_line, line_cost, "all pictures together are too wide for the display chip"),
            (cfg.max_membus, lambda p, cams: membus_cost(p, cams, cfg.refresh),
             "the display chip cannot read all pictures in time"))


def _sharpen(plans: list[TilePlan], cams: dict, cfg: DisplayConfig) -> None:
    """Room that is left goes to sharper pictures, the cheapest step first: a tile gets its next larger stream while
    every limit still holds. The small streams of UniFi cameras carry little data (0.2 and 0.3 Mbit/s on the Doorbell
    and the C1 of 2026-12-11), so a larger stream shrunk into the tile looks sharper. The decoder fills only to
    SHARPEN_SHARE of its budget."""
    (budget, cost, reason), *others = _limits(cfg)
    limits = ((budget * SHARPEN_SHARE, cost, reason), *others)
    while True:
        steps = []
        for p in plans:
            if p.channel is None or p.software or not any(_online(cams[c]) for c in p.cameras):
                continue
            old, before = p.channel, tile_cost(p, cams)
            for new in range(old - 1, -1, -1):  # the next channel that is a different stream for one of its cameras
                if any(channel_for(cams[c], new) != channel_for(cams[c], old) for c in p.cameras):
                    break
            else:
                continue
            if cfg.max_stream_pixels and any(_too_big(cams[c], new, cfg) for c in p.cameras):
                continue
            p.channel = new
            if all(not budget or sum(cost(x, cams) for x in plans) <= budget for budget, cost, _ in limits):
                steps.append((tile_cost(p, cams) - before, -p.tile.w * p.tile.h, p.tile.index, new))
            p.channel = old
        if not steps:
            return
        _, _, index, new = min(steps)
        next(p for p in plans if p.tile.index == index).channel = new


def _fit_budget(plans: list[TilePlan], cams: dict, cfg: DisplayConfig) -> None:
    for p in [p for p in plans if p.channel is not None][cfg.max_tiles or len(plans):]:
        p.channel = None
        p.reason = f"the display chip has room for {cfg.max_tiles} tiles"
        LOG.warning("Tile %d left blank: %s", p.tile.index + 1, p.reason)
    # A step down for one limit can cost more of another: a picture that the display chip shrinks to less than two
    # thirds takes only the width of its tile in each line, a smaller one its own width. So go round until all hold.
    # Each step lowers a tile or leaves it blank, so this ends.
    again = True
    while again:
        again = False
        for budget, cost, reason in _limits(cfg):
            while budget and sum(cost(p, cams) for p in plans) > budget:
                again = True
                live = [p for p in plans if p.channel is not None]
                # Costliest first; between equals, the smallest tile on screen loses quality first.
                # With nothing left to downgrade, it goes blank.
                p = max([p for p in live if p.channel < 2] or live, key=lambda x: (cost(x, cams), -x.tile.w * x.tile.h))
                if p.channel < 2:
                    p.channel += 1
                    continue
                p.channel = None
                p.reason = reason
                LOG.warning("Tile %d left blank: %s", p.tile.index + 1, reason)


# ---------------------------------------------------------------------------- runtime


class TileRunner:
    """Shows one tile: picks the camera, resolves the stream, restarts on failure, cycles."""

    def __init__(self, plan_: TilePlan, wall: "Wall") -> None:
        self.plan = plan_
        self.wall = wall
        self.player = wall.player_factory(plan_.tile)
        self.pos = 0
        self.motion = asyncio.Event()
        self.task: Optional[asyncio.Task] = None
        self._last_url: dict[str, str] = {}
        self.current: Optional[str] = None

    def start(self) -> None:
        self.task = asyncio.create_task(self._run(), name=f"tile-{self.plan.tile.index + 1}")

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass
        await self.player.close()

    def on_motion(self, cam_id: str) -> None:
        if self.plan.cycle_mode == "motion" and cam_id in self.plan.cameras and cam_id != self.current:
            self.pos = self.plan.cameras.index(cam_id)
            self.motion.set()

    async def _url(self, cam: str) -> str:
        """Ask for a new address every time: Protect refuses one that is a few hours old. If Protect cannot
        answer, try the last one, because the video port can be up while the control channel is down."""
        cid = channel_for(self.wall.cameras.get(cam, {}), self.plan.channel or 0)
        try:
            self._last_url[cam] = await self.wall.resolver(cam, cid if cid is not None else 0)
        except Exception as exc:  # noqa: BLE001
            if cam not in self._last_url:
                raise
            LOG.warning("Tile %d: trying the last address for %s: %s", self.plan.tile.index + 1, cam, exc)
        return self._last_url[cam]

    def _move_on(self, failures: int) -> None:
        """Leave a camera that does not play. A motion tile tries its camera once more first."""
        if failures >= (2 if self.plan.cycle_mode == "motion" else 1):
            self.pos += 1

    async def _run(self) -> None:
        p = self.plan
        failures = 0
        try:
            await self.player.open()
        except Exception as exc:  # noqa: BLE001 - load() starts the player again
            LOG.warning("Tile %d: the player did not open: %s", p.tile.index + 1, exc)
        while True:
            self.motion.clear()  # before the pick, so motion during the address request still counts
            cam = p.cameras[self.pos % len(p.cameras)]
            self.current = cam
            info = self.wall.cameras.get(cam, {})
            try:
                url = await self._url(cam)
                name = str(info.get("name") or "") if self.wall.cfg.show_names else ""
                await self.player.load(url, name=name, audio=p.audio, software=p.software, volume=self.wall.volume)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("Tile %d: no stream for %s: %s", p.tile.index + 1, info.get("name", cam), exc)
                failures += 1
                self._move_on(failures)
                await asyncio.sleep(min(30, 2 * failures))
                continue
            # It answered, so it is back, also when Protect does not say so. Only the Pi player waits for the answer.
            if not _online(info) and self.wall.cfg.max_membus:
                self.wall.camera_update(cam, {"isConnected": True})
            started = time.monotonic()
            ended = asyncio.create_task(self.player.ended())
            waiters = {ended, asyncio.create_task(self.motion.wait())}
            timer = None
            if len(p.cameras) > 1 and p.cycle_mode != "motion":
                timer = asyncio.create_task(asyncio.sleep(p.cycle_interval))
                waiters.add(timer)
            try:
                done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in waiters:
                    t.cancel()
            if ended in done:
                ran = time.monotonic() - started
                failures = 0 if ran > 60 else failures + 1
                LOG.info("Tile %d: stream of %s ended after %.0fs", p.tile.index + 1, info.get("name", cam), ran)
                self._move_on(failures)
                await asyncio.sleep(min(30, 1 + 2 * failures))
                continue
            if timer is not None and timer in done:
                self.pos += 1
            elif self.motion.is_set():
                await asyncio.sleep(max(0.0, MOTION_DWELL - (time.monotonic() - started)))
            failures = 0


class Wall:
    def __init__(self, cfg: DisplayConfig, width: int, height: int,
                 player_factory: Callable[[Tile], "PlayerLike"], resolver: Resolver) -> None:
        self.cfg = cfg
        self.width = width
        self.height = height
        self.player_factory = player_factory
        self.resolver = resolver
        self.cameras: dict[str, dict] = {}
        self.runners: dict[int, TileRunner] = {}
        self.plans: list[TilePlan] = []
        self.volume = 100
        self._lock = asyncio.Lock()
        self._configure: Optional[dict] = None
        self._again: Optional[asyncio.Task] = None

    async def apply(self, configure: dict) -> None:
        async with self._lock:
            await self._apply(configure)

    async def _plan_again(self) -> None:
        """The room of a camera that comes or goes in the decoder moves to the other tiles, or back. The cameras
        are the newest ones, with their updates, and the view is the newest that Protect sent."""
        async with self._lock:
            if self._configure is not None:
                await self._apply({**self._configure, "cameras": list(self.cameras.values())})

    async def _apply(self, configure: dict) -> None:
        self._configure = configure
        self.cameras = {c["id"]: dict(c) for c in (configure.get("cameras") or [])
                        if isinstance(c, dict) and c.get("id")}
        plans = plan(configure, self.width, self.height, self.cfg)
        layout = (configure.get("liveview") or {}).get("layout")
        LOG.info("Live view: layout %s, %d tiles", layout, len(plans))
        for p in plans:
            names = ", ".join(self.cameras[c].get("name", c) for c in p.cameras) or "-"
            LOG.info("  tile %d: %s, channel %s%s", p.tile.index + 1, names,
                     "blank" if p.channel is None else p.channel,
                     f" ({p.reason})" if p.reason else "")
        old = self.runners
        keep: dict[int, TileRunner] = {}
        new_keys = {p.tile.index: p.key() for p in plans}
        for idx, r in list(old.items()):
            if new_keys.get(idx) == r.plan.key():
                keep[idx] = r
            else:
                await r.stop()
        for p in plans:
            if p.tile.index in keep or p.channel is None or not p.cameras:
                continue
            r = TileRunner(p, self)
            keep[p.tile.index] = r
            r.start()
        self.runners = keep
        self.plans = plans

    def camera_update(self, cam_id: str, delta: dict) -> None:
        cam = self.cameras.get(cam_id)
        if cam is None:
            return
        old_motion = cam.get("lastMotion") or 0
        was_online = _online(cam)
        cam.update(delta)
        if _online(cam) != was_online and self._configure is not None:
            LOG.info("%s is %s: the tiles get their streams again", cam.get("name", cam_id),
                     "offline" if was_online else "back")
            self._again = asyncio.get_running_loop().create_task(self._plan_again())
        new_motion = delta.get("lastMotion")
        if isinstance(new_motion, (int, float)) and new_motion > old_motion:
            for r in self.runners.values():
                r.on_motion(cam_id)

    def set_volume(self, volume: int) -> None:
        self.volume = max(0, min(100, volume))
        for r in self.runners.values():
            asyncio.create_task(r.player.set_volume(self.volume))

    async def clear(self) -> None:
        async with self._lock:
            for r in self.runners.values():
                await r.stop()
            self.runners = {}
            self.plans = []

    def summary(self) -> list[dict]:
        return [{"tile": p.tile.index + 1, "cameras": p.cameras, "channel": p.channel, "reason": p.reason}
                for p in self.plans]


class PlayerLike:  # documentation only: what TileRunner needs from a player
    async def open(self) -> None: ...
    async def load(self, url: str, *, name: str, audio: bool, software: bool, volume: int) -> None: ...
    async def ended(self) -> None: ...
    async def set_volume(self, volume: int) -> None: ...
    async def close(self) -> None: ...
