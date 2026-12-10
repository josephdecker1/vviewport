"""Runs the screen of the Pi (kms.py, piscreen.py) against a local RTSP server, on the kernel's virtual display (vkms).

Usage: pi_app.py <wall|hardware|decoder|full|refused|views> <rtsp url> [picture.ppm]. It prints PASSED and exits with 0, or prints
what went wrong. It needs root. It reads back the picture that the display made and looks at the pixels.

wall      Nine cameras, the third is offline. Eight play in their places with their names, the third says "no video".
          Then the stream of the fifth ends. It must turn black, say "no video", and come back.
hardware  The same with pictures in display memory, as the decoder of the Pi makes them. The first tile changes its
          camera a few times before. Nothing may be copied, and the decoder must get its memory back.
decoder   Five cameras through the decoder of the Pi (v4l2h264dec), exactly as the app asks for it, also while the
          live view changes. It must give pictures, and nothing may be copied or stay open. It needs a V4L2 decoder.
          A stand-in that does not decode is enough, when it makes each line one step brighter than the line above.
full      Sixteen cameras, the most that Protect can show.
refused   The display refuses the pictures of one tile, from the start and later while it plays. That tile must turn
          black and say so, the others must still play, and it must come back when the display takes it again.
views     Protect changes the live view many times, also while tiles still start. The screen must show exactly the
          last view, and nothing may stay behind.

vkms cannot scale, so the decoder makes the pictures in the size of the tiles. The Pi scales them itself.
"""

import asyncio
import ctypes as C
import gc
import logging
import mmap
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))  # test this checkout, not an installed copy

from vviewport import kms, piscreen  # noqa: E402
from vviewport.config import Config  # noqa: E402
from vviewport.display import Wall  # noqa: E402
from vviewport.layouts import tiles  # noqa: E402
from vviewport.piscreen import Gst, GstAllocators, GstVideo  # noqa: E402

fit = piscreen.fit
WRITEBACK = 18
BARS = ["white", "yellow", "cyan", "green", "magenta", "red", "blue"]
NAMES = {(1, 1, 1): "white", (1, 1, 0): "yellow", (0, 1, 1): "cyan", (0, 1, 0): "green", (1, 0, 1): "magenta",
         (1, 0, 0): "red", (0, 0, 1): "blue", (0, 0, 0): "black"}


def check(ok: bool, what: str) -> None:
    print("ok  " if ok else "FAIL", what, flush=True)
    if not ok:
        os._exit(1)


def display_memory() -> int:
    """MB. It belongs to the kernel, so it is not in the numbers of this process."""
    return next(int(line.split()[1]) for line in open("/proc/meminfo") if line.startswith("Shmem:")) // 1024


class Picture:
    """The whole screen, read back from the display."""

    def __init__(self, d: kms.Display) -> None:
        d.stop()  # only one thread may send changes
        d.lib.drmSetClientCap(d.fd, C.c_uint64(5), C.c_uint64(1))
        res = d.lib.drmModeGetResources(d.fd)[0]
        cons = [d.lib.drmModeGetConnector(d.fd, res.connectors[i])[0] for i in range(res.n_connectors)]
        con = next(c.id for c in cons if c.type == WRITEBACK)
        memory = kms.Memory(d, d.width, d.height, 32)
        fb = kms.Framebuffer(d, memory.handle, d.width, d.height, kms.fourcc("XR24"), [memory.pitch], [0])
        p, fence = d.props(con, kms.OBJ_CONNECTOR), C.c_int32(-1)
        d._commit([(con, p["CRTC_ID"][0], d.crtc), (con, p["WRITEBACK_FB_ID"][0], fb.id),
                   (con, p["WRITEBACK_OUT_FENCE_PTR"][0], C.addressof(fence))], kms.ALLOW_MODESET)
        until = time.monotonic() + 5  # the signal of vkms never comes, so wait for the last pixel
        while memory.map[-1] == 0 and time.monotonic() < until:
            time.sleep(0.01)
        os.close(fence.value)
        d._commit([(con, p["CRTC_ID"][0], 0)], kms.ALLOW_MODESET)
        d.start()
        check(memory.map[-1] != 0, "the display gave its picture back")
        self.width, self.height, self.pitch, self.data = d.width, d.height, memory.pitch, memory.map[:]

    def color(self, x: float, y: float) -> str:
        at = int(y) * self.pitch + int(x) * 4
        return NAMES[tuple(int(v > 128) for v in self.data[at:at + 3][::-1])]

    def part(self, x: int, y: int, w: int, h: int) -> list[bytes]:
        return [self.data[(y + i) * self.pitch + x * 4:(y + i) * self.pitch + (x + w) * 4] for i in range(h)]

    def save(self, path: str) -> None:
        rgb = bytearray(len(self.data) // 4 * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = self.data[2::4], self.data[1::4], self.data[0::4]
        with open(path, "wb") as f:
            f.write(b"P6 %d %d 255\n" % (self.width, self.height) + rgb)


def place(t) -> tuple:
    return fit(t, *fit(t, 320, 240)[2:])


def bars(pic: Picture, t) -> list[str]:
    x, y, w, h = place(t)
    return [pic.color(x + w * (i + 0.5) / 7, y + h / 3) for i in range(7)]


def label(pic: Picture, t, text: str) -> bool:
    font = screen.display.paper.font
    x, y = t.x + 8, t.y + t.h - font.height - 8
    want = font.rows(text, b"\xff" * 4, b"\0\0\0\xff")
    width, paper = len(want[0]) // 4, screen.display.paper
    for line in range(y, y + font.height):  # nothing behind it, as after a longer text
        if any(paper.map[line * paper.pitch + (x + width) * paper.px:line * paper.pitch + (t.x + t.w) * paper.px]):
            return False
    return pic.part(x, y, width, font.height) == want


def empty_border(pic: Picture, t) -> bool:
    """Nothing above the picture, where a tile of an earlier view would still be visible."""
    x, y, w, h = place(t)
    return all(pic.color(x + w * (i + 0.5) / 7, (t.y + y) / 2) == "black" for i in range(7)) if y - t.y > 4 else True


def snow(pic: Picture, t) -> list[bytes]:
    """The part of the test picture that is different in every frame."""
    x, y, w, h = place(t)
    return pic.part(x + w * 5 // 6, y + h * 4 // 5, w // 8, h // 8)


class Surface(piscreen.Surface):
    """Makes what the decoder of the Pi makes: pictures in a few blocks of display memory, used again and again."""

    blocks, streams, waits, torn = 6, [], 0, 0  # streams: pictures made, blocks registered, and blocks used, for each

    def attach(self, sink) -> None:
        super().attach(sink)
        self.free = []
        self.count = [0, 0, set()]
        Surface.streams.append(self.count)

    def _show(self, sample) -> None:
        buf, caps = sample.get_buffer(), sample.get_caps()
        meta = GstVideo.buffer_get_video_meta(buf)
        while len(self.free) < self.blocks:
            dumb, _pitch = maker.alloc(kms.fourcc("XR24"), meta.width, meta.height)
            self.free.append(GstAllocators.drm_dumb_memory_export_dmabuf(dumb))
            self.idle = self.free[-1].mini_object.refcount
        # More holders than at the start: the display still reads this block.
        # The one used last comes first, because that is the one which may still be on the screen.
        memory = next((m for m in reversed(self.free) if m.mini_object.refcount <= self.idle), None)
        if memory is None:
            Surface.waits += 1
            return
        self.free.remove(memory)
        self.free.append(memory)
        fd = GstAllocators.dmabuf_memory_get_fd(memory)
        if fd in self.pictures and self.pictures[fd].id == self.plane.sent.get("FB_ID"):
            Surface.torn += 1
        with mmap.mmap(fd, buf.get_size()) as block:
            block[:] = buf.extract_dup(0, buf.get_size())
        self.count[0] += 1
        self.count[2].add(fd)
        out = Gst.Buffer.new()
        out.append_memory(memory)
        GstVideo.buffer_add_video_meta(out, 0, meta.format, meta.width, meta.height)
        super()._show(Gst.Sample.new(out, caps, None, None))

    def _picture(self, dmabuf, meta):
        self.count[1] += 1
        return super()._picture(dmabuf, meta)

    def _copy(self, buf, meta):
        check(False, "a picture was copied")


class Brightness(piscreen.Surface):
    """vkms takes no I420, so it shows the brightness of the decoder's pictures, four values as one 32-bit pixel."""

    formats = []

    def _picture(self, dmabuf, meta):
        self.formats.append(meta.format.value_nick)
        handle = self.display.import_memory(dmabuf)
        try:
            return kms.Framebuffer(self.display, handle, meta.width // 4, meta.height, kms.fourcc("XR24"),
                                   [meta.stride[0]], [meta.offset[0]])
        finally:
            self.display.forget_memory(handle)

    def _copy(self, buf, meta):
        check(False, "a picture was copied")


class TileScreen:
    """PiScreen for one tile, because the decoder must know the size of the tile."""

    sink, audio_sink = piscreen.PiScreen.sink, "fakesink"

    def __init__(self, tile) -> None:
        _, _, self.w, self.h = fit(tile, 320, 240)
        self.tile = tile

    def decoder(self, _software) -> str:
        small = 2 if self.tile.index in too_small else 1  # vkms cannot make it larger again, so it refuses
        return (f"avdec_h264 ! videoconvert ! videoscale ! "
                f"video/x-raw,format=BGRx,width={self.w // small},height={self.h // small}")

    async def add(self, tile):
        return surface_type(screen, tile)


def view(layout: int) -> dict:
    cams = [{"id": f"cam{i}", "name": f"Camera {i}", "channels": [{"id": 0, "width": 320, "height": 240, "fps": 15}]}
            for i in range(16)]
    return {"liveview": {"layout": layout, "slots": [{"cameras": [f"cam{i}"]} for i in range(layout)]}, "cameras": cams}


class Agent:
    async def run(self) -> int:
        d = screen.display
        self.wall = Wall(cfg.display, d.width, d.height, lambda t: piscreen.GstPlayer(t, TileScreen(t)), self.resolve)
        await getattr(self, story)()
        await self.wall.clear()
        await asyncio.sleep(0.2)
        pic = Picture(d)
        check(not any(v for i, v in enumerate(pic.data[:d.height * pic.pitch]) if i % 4 != 3), "the empty screen is black")
        check(len(d.free) == len(d.order), f"all {len(d.order)} video layers are free again")
        print("PASSED", flush=True)
        return 0

    @staticmethod
    async def resolve(cam: str, _channel: int) -> str:
        n = int(cam[3:])
        return f"{url}/{'nothing' if n == offline else f'cam{n % 9}'}"

    async def shows(self, layout: int, dark: int) -> None:
        """Wait until the screen shows this layout. Tile `dark` has no picture."""
        want = tiles(layout, screen.display.width, screen.display.height, cfg.display.gap)
        for left in range(20, -1, -1):
            await asyncio.sleep(0.5)
            pic = Picture(screen.display)
            got = [bars(pic, t) for t in want]
            if all((g == BARS) == (t.index != dark) for g, t in zip(got, want)) or not left:
                break
        if len(sys.argv) > 3:
            pic.save(sys.argv[3])
        await asyncio.sleep(0.5)
        later = Picture(screen.display)
        for t, g in zip(want, got):
            name = f"Camera {t.index}"
            if t.index == dark:
                name += " - no video" if t.index == offline else " - cannot be shown"
                check(set(g) == {"black"}, f"tile {t.index + 1} is black")
            else:
                check(g == BARS, f"tile {t.index + 1} shows its camera: {' '.join(g)}")
                check(snow(pic, t) != snow(later, t), f"tile {t.index + 1} is live")
            check(label(pic, t, name), f"tile {t.index + 1} says {name!r}")
            check(empty_border(pic, t), f"nothing else is in tile {t.index + 1}")

    async def wall_(self) -> None:
        await self.wall.apply(view(9))
        await self.shows(9, dark=2)
        tile = tiles(9, screen.display.width, screen.display.height, cfg.display.gap)[4]
        pipe = next(r for r in self.wall.runners.values() if r.plan.tile.index == 4).player.pipe
        pipe.get_bus().post(Gst.Message.new_eos(pipe))  # video still comes in, as after an error in the sound
        await asyncio.sleep(0.5)
        pic = Picture(screen.display)
        check(set(bars(pic, tile)) == {"black"} and label(pic, tile, "Camera 4 - no video"), "an ended stream turns black")
        await self.shows(9, dark=2)

    async def hardware(self) -> None:
        global maker
        maker = GstAllocators.DRMDumbAllocator.new_with_device_path("/dev/dri/card0")
        body = view(9)
        body["liveview"]["slots"][0] = {"cameras": ["cam0", "cam3"], "cycleInterval": 2}
        await self.wall.apply(body)
        await asyncio.sleep(7)
        await self.wall_()
        streams = [(new, len(used)) for pictures, new, used in Surface.streams if pictures > 12]
        check(len(streams) >= 8 + 2, f"{len(streams)} of {len(Surface.streams)} streams showed more than 12 pictures")
        check(all(new == used for new, used in streams), f"registered and used memory blocks of each stream: {streams}")
        check(Surface.waits == 0, "the decoder always had free memory")
        query = Gst.Query.new_allocation(Gst.Caps.from_string("video/x-raw"), True)
        counter = next(iter(self.wall.runners.values())).player.pipe.get_by_name("pictures")  # right behind the decoder
        counter.get_static_pad("sink").query(query)
        check(query.find_allocation_meta(GstVideo.video_meta_api_get_type())[0], "the decoder may use its own layout")
        check(Surface.torn == 0, f"{Surface.torn} pictures were written while they were on the screen")

    async def decoder(self) -> None:
        d, show = screen.display, kms.Plane.show
        self.wall.player_factory = lambda t: piscreen.GstPlayer(t, screen)
        screen.audio_sink = "fakesink"
        kms.Plane.show = lambda plane, fb, size, place, *rest: show(
            plane, fb, (size[0] // 4, min(size[1], place[3])),
            (*place[:2], size[0] // 4, min(size[1], place[3])), *rest)  # the lines that fit
        for i in range(12):
            await self.wall.apply(view((1, 9, 4, 5)[i % 4]))
            await asyncio.sleep((0, 0.1, 0.6, 1.5)[i % 4])
        for left in range(20, -1, -1):
            await asyncio.sleep(0.5)
            pic = Picture(d)
            await asyncio.sleep(0.1)
            later, wrong = Picture(d), []
            for t in tiles(5, d.width, d.height, cfg.display.gap):
                x, y, _, h = fit(t, 320 + 32 * t.index, 240)
                h = min(h, 240)
                lines = [p[0] for p in pic.part(x + 20, y, 1, h)]
                if any((b - a) % 200 != 1 for a, b in zip(lines, lines[1:])):
                    wrong.append(f"tile {t.index + 1} shows {lines[:5]}")
                elif lines == [p[0] for p in later.part(x + 20, y, 1, h)]:
                    wrong.append(f"tile {t.index + 1} does not move")
                if not label(pic, t, f"Camera {t.index}"):
                    wrong.append(f"tile {t.index + 1} has the wrong name")
            if not wrong or not left:
                break
        check(not wrong, f"the decoder plays five cameras: {wrong or Brightness.formats[-1]}")
        await self.wall.clear()
        await asyncio.sleep(0.5)
        files = [os.readlink(f"/proc/self/fd/{f}") for f in os.listdir("/proc/self/fd") if os.path.exists(f"/proc/self/fd/{f}")]
        check(not any("/dev/video" in f for f in files), "the decoder is closed")

    async def full(self) -> None:
        await self.wall.apply(view(16))
        await self.shows(16, dark=-1)

    async def refused(self) -> None:
        d, tries = screen.display, []
        d._alone = lambda *a, real=d._alone: (tries.append(a), real(*a))[1]
        too_small.add(2)
        await self.wall.apply(view(9))
        await self.shows(9, dark=2)
        check(len(tries) < 20, f"only {len(tries)} pictures were sent one by one, which is slow")
        check(len(refusals) == 1, f"one line in the log: {refusals}")
        too_small.clear()
        player = next(r.player for r in self.wall.runners.values() if r.plan.tile.index == 2)

        async def load(address: str) -> None:
            await player.load(address, name="Camera 2", audio=False, software=False, volume=0)

        await load(f"{url}/cam2")
        await self.shows(9, dark=-1)
        # The display refuses a tile while it plays, as when other tiles take the room, and later takes it again.
        piscreen.RETRY = 1
        piscreen.fit = lambda t, w, h: fit(t, w, h) if t.index != 2 else (t.x, t.y, 2 * w, 2 * h)
        await self.shows(9, dark=2)
        piscreen.fit = fit
        await self.shows(9, dark=-1)
        # The next camera needs a long time to answer. The picture of the last one must not stand under its name.
        calls = []  # a writer that nobody holds closes the connection
        silent = await asyncio.start_server(lambda _r, w: calls.append(w), "127.0.0.1", 0)
        await load(f"rtsp://127.0.0.1:{silent.sockets[0].getsockname()[1]}/x")
        await asyncio.sleep(0.5)
        tile, pic = player.tile, Picture(d)
        check(set(bars(pic, tile)) == {"black"} and label(pic, tile, "Camera 2"), "black while the next camera starts")

    async def views(self) -> None:
        await self.wall.apply(view(9))
        await self.shows(9, dark=-1)
        files, memory = len(os.listdir("/proc/self/fd")), display_memory()
        for i in range(40):
            await self.wall.apply(view((1, 9, 4, 5, 2, 8)[i % 6]))
            await asyncio.sleep((0, 0.05, 0.4, 1)[i % 4])
        await self.wall.apply(view(5))
        await self.shows(5, dark=-1)
        gc.collect()
        now = len(os.listdir("/proc/self/fd"))
        check(now <= files + 5, f"open files before {files}, after {now}")
        now = display_memory()
        check(now <= memory + 20, f"display memory before {memory} MB, after {now} MB")


class Refusals(logging.Handler):
    def emit(self, record) -> None:
        if "refused" in record.getMessage():
            refusals.append(record.getMessage())


story, url = {"wall": "wall_"}.get(sys.argv[1], sys.argv[1]), sys.argv[2]
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
refusals: list = []
too_small: set = set()
logging.getLogger("vviewport.piscreen").addHandler(Refusals())
offline = 2 if story in ("wall_", "hardware") else -1
surface_type = piscreen.Surface
cfg = Config()
cfg.display.decode_budget = 0
screen = piscreen.PiScreen(cfg)
if story == "hardware":
    surface_type = Surface
if story == "decoder":
    piscreen.Surface = Brightness
screen.agent = Agent()
sys.exit(screen.run())
