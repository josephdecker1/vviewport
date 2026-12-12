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
    chans = [_channels(cams[c]).get(channel_for(cams[c], p.channel), {}) for c in p.cameras]
    widths = [ch.get("width") or 1280 for ch in chans]
    return max(w if 3 * p.tile.w >= 2 * w else p.tile.w for w in widths)


def _fit_budget(plans: list[TilePlan], cams: dict, cfg: DisplayConfig) -> None:
    for p in [p for p in plans if p.channel is not None][cfg.max_tiles or len(plans):]:
        p.channel = None
        p.reason = f"the display chip has room for {cfg.max_tiles} tiles"
        LOG.warning("Tile %d left blank: %s", p.tile.index + 1, p.reason)
    for budget, cost, reason in ((cfg.decode_budget, tile_cost, "over decode budget"),
                                 (cfg.max_line, line_cost, "all pictures together are too wide for the display chip")):
        while budget and sum(cost(p, cams) for p in plans) > budget:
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

    async def apply(self, configure: dict) -> None:
        async with self._lock:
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
        cam.update(delta)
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
