"""Runs the screen of the Pi (piscreen.py and vvplay) against a local RTSP server, on the kernel's virtual display.

Usage: pi_app.py <wall|colors|refused|silent|slow|stalls|views> <rtsp url> [picture.ppm]. It prints PASSED and exits with 0, or prints what went wrong.
It needs root, vkms, and a V4L2 decoder for H.264 with the multi-planar interface. tests/README.md says how to get them without a Pi.
It reads back the picture that the display made and looks at the pixels.

wall      Nine cameras of different sizes, the third is offline. Eight play in their places with their names, the third says "no
          video". Then the connection of the fifth ends. It must turn black, say "no video", and come back.
colors    Cameras that describe their colors in different ways. The bars must have the right colors.
refused   The display has no room for all tiles. The ones without room must be black and say so, the others must play, and they
          must come back when there is room. Tiles that play must not stop when others do not fit. vvplay must not ask the
          display about a refused tile at each refresh.
silent    A camera stops sending, and the connection stays open. Its tile must turn black after a while, and the others play on.
slow      The decoder is slower than the cameras. The tiles must leave pictures out, so that they stay live, and say so once in the
          log. Also when the time stamps of a camera run three times as fast as the clock.
stalls    The network stands still for a quarter second now and then, as Wi-Fi does. The video must keep its pace. And a camera
          whose clock runs at a third of the speed must play too, without a line about gaps.
views     Protect changes the live view many times, also while tiles still start. The screen must show exactly the last view, and
          nothing may stay behind.
"""

import asyncio
import contextlib
import logging
import os
import re
import signal
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))  # test this checkout, not an installed copy

from readback import Display  # noqa: E402
from vviewport import piscreen  # noqa: E402
from vviewport.config import Config  # noqa: E402
from vviewport.display import Wall  # noqa: E402
from vviewport.layouts import tiles  # noqa: E402

BARS = [(1, 1, 1), (1, 1, 0), (0, 1, 1), (0, 1, 0), (1, 0, 1), (1, 0, 0), (0, 0, 1)]  # the test picture, as bright or dark
LIMIT = Path("/sys/module/vkms/parameters/lbm")  # only with the changed vkms: room in the display chip
ROOM = 48 << 10  # as in a Pi 0 to 3
PACE = Path("/sys/module/bcm2835_codec/parameters/pace_ms")  # the time that the decoder takes for a picture
INSIDE = PACE.with_name("inside")  # the number of pictures that it takes before it is done with the first one


def check(ok: bool, what: str) -> None:
    print("ok  " if ok else "FAIL", what, flush=True)
    if not ok:
        os._exit(1)


def place(t, w: int, h: int) -> tuple[int, int, int, int]:
    """The largest place for a w x h picture in the middle of the tile."""
    scale = min(t.w / w, t.h / h)
    pw, ph = round(w * scale), round(h * scale)
    return t.x + (t.w - pw) // 2, t.y + (t.h - ph) // 2, pw, ph


def size(cam: int) -> tuple[int, int]:
    return 320 + 32 * (cam % 9), 240


def bars(pic, t, cam: int) -> list:
    x, y, w, h = place(t, *size(cam))
    return [tuple(int(v > 128) for v in pic.rgb(x + w * (i + 0.5) / 7, y + h / 3)) for i in range(7)]


def black(pic, t) -> bool:
    """Everything above the name."""
    return not any(any(row) for row in pic.part(t.x, t.y, t.w, t.h - screen.font.height - 8))


def label(pic, t, text: str) -> bool:
    font = screen.font
    width, bits = font.draw(text[:(t.w - 16) // font.width - 1])
    row = (width + 7) // 8
    want = [b"".join(b"\xff\xff\xff" if bits[y * row + x // 8] >> (7 - x % 8) & 1 else b"\0\0\0" for x in range(width))
            for y in range(font.height)]
    return pic.part(t.x + 8, t.y + t.h - font.height - 8, width, font.height) == want


def border(pic, t, cam: int) -> bool:
    """Black around the picture, where a tile of an earlier view would still be visible."""
    x, y, w, h = place(t, *size(cam))
    parts = (t.x, t.y, t.w, y - t.y - 1), (t.x, t.y, x - t.x - 1, t.h // 2), (x + w + 1, t.y, t.x + t.w - x - w - 1, t.h // 2)
    return not any(any(row) for px, py, pw, ph in parts if pw > 0 and ph > 0 for row in pic.part(px, py, pw, ph))


def snow(pic, t, cam: int) -> list[bytes]:
    """The part of the test picture that is different in every frame."""
    x, y, w, h = place(t, *size(cam))
    return pic.part(x + w * 5 // 6, y + h * 4 // 5, w // 8, h // 8)


def files(pid: int) -> list[str]:
    return sorted(os.readlink(f"/proc/{pid}/fd/{f}") for f in os.listdir(f"/proc/{pid}/fd"))


async def passing(reader, writer, how: dict) -> None:
    """Passes on what a camera sends. how["speed"]: factor for the time stamps of its video. how["pause"]: stand still for
    0.25 s each 1.5 s, as Wi-Fi does, and then pass on all that came in the meantime."""
    pause_at = time.monotonic() + 1
    while not writer.is_closing() and (head := await reader.read(1)):
        if head == b"$":  # a packet. Channel 0 is the video, and bytes 4 to 7 are the time stamp
            head += await reader.readexactly(3)
            data = bytearray(await reader.readexactly(int.from_bytes(head[2:], "big")))
            if head[1] == 0:
                data[4:8] = (int(int.from_bytes(data[4:8], "big") * how["speed"]) & 0xFFFFFFFF).to_bytes(4, "big")
        else:
            head += await reader.readuntil(b"\r\n\r\n")
            data = await reader.readexactly(int((re.search(rb"(?i)content-length: *(\d+)", head) or [0, 0])[1]))
        if how.get("pause") and time.monotonic() > pause_at:
            await asyncio.sleep(0.25)
            pause_at = time.monotonic() + 1.5
        writer.write(head + data)


def view(layout: int) -> dict:
    cams = [{"id": f"cam{i}", "name": f"Camera {i}", "channels": [{"id": 0, "width": 320, "height": 240, "fps": 15}]}
            for i in range(16)]
    return {"liveview": {"layout": layout, "slots": [{"cameras": [f"cam{i}"]} for i in range(layout)]}, "cameras": cams}


class Agent:
    """In the place of App: no Protect, only the wall."""

    def __init__(self) -> None:
        self.stop_event = asyncio.Event()

    async def run(self) -> int:
        self.child = int(Path(f"/proc/self/task/{os.getpid()}/children").read_text().split()[0])
        self.display = d = Display(self.child)
        self.empty = files(self.child)
        self.wall = Wall(cfg.display, d.width, d.height, lambda t: piscreen.PiPlayer(t, screen), self.resolve)
        self.offline, self.clocks = -1, False
        if LIMIT.exists():
            LIMIT.write_text(str(ROOM))
        await getattr(self, story)()
        await self.wall.clear()
        await asyncio.sleep(0.5)
        pic = d.picture()
        left = [(p["CRTC_X"], p["CRTC_Y"], p["CRTC_W"], p["CRTC_H"]) for p in d.layers()]
        check(not left, f"all layers are off {left or ''}")
        check(not any(any(row) for row in pic.part(0, 0, d.width, d.height)), "the empty screen is black")
        check(files(self.child) == self.empty, f"no file stayed open in vvplay: {len(files(self.child))}")
        before = ticks(self.child)
        await asyncio.sleep(1)
        check(ticks(self.child) == before, "vvplay sleeps when nothing plays")
        check(not screen.failed, "vvplay still works")
        print("PASSED", flush=True)
        return 0

    async def resolve(self, cam: str, _channel: int) -> str:
        n = int(cam[3:])
        return f"{url}/{'nothing' if n == self.offline else 'clock' if self.clocks else f'cam{n % 9}'}"

    async def shows(self, layout: int, dark: dict = {}) -> None:
        """Wait until the screen shows this layout. `dark`: tile -> what it says instead of playing."""
        d, want = self.display, tiles(layout, self.display.width, self.display.height, cfg.display.gap)
        for left in range(40, -1, -1):
            await asyncio.sleep(0.5)
            pic = d.picture()
            await asyncio.sleep(0.15)
            later, wrong = d.picture(), []
            for t in want:
                i, text = t.index, f"Camera {t.index}"
                if i in dark:
                    text += f" - {dark[i]}"
                    if not black(pic, t):
                        wrong.append(f"tile {i + 1} is not black")
                else:
                    if (got := bars(pic, t, i)) != BARS:
                        wrong.append(f"tile {i + 1} shows {got}")
                    elif snow(pic, t, i) == snow(later, t, i):
                        wrong.append(f"tile {i + 1} does not move")
                    if not border(pic, t, i):
                        wrong.append(f"something else is in tile {i + 1}")
                if not label(pic, t, text):
                    wrong.append(f"tile {i + 1} does not say {text!r}")
            if not wrong or not left:
                break
        if len(sys.argv) > 3:
            pic.save(sys.argv[3])
        check(not wrong, f"{layout} tiles, dark: {dark or 'none'} {wrong or ''}")

    async def wall_(self) -> None:
        self.offline = 2
        await self.wall.apply(view(9))
        await self.shows(9, {2: "no video"})
        tile = tiles(9, self.display.width, self.display.height, cfg.display.gap)[4]
        player = next(r.player for r in self.wall.runners.values() if r.plan.tile.index == 4)
        player.stream.sock.shutdown(2)
        started = time.monotonic()
        await asyncio.wait_for(player.ended(), 1)  # vkms is slow: it needs 0.1 s for each picture that somebody reads back
        took = time.monotonic() - started
        for _ in range(10):  # the name comes with the next picture. Each look takes vkms about 0.1 s, more when the VM is busy
            await asyncio.sleep(0.1)
            pic = self.display.picture()
            if black(pic, tile) and label(pic, tile, "Camera 4 - no video"):
                break
        shown = time.monotonic() - started
        check(black(pic, tile) and label(pic, tile, "Camera 4 - no video") and shown < 2,
              f"an ended stream ends after {took * 1000:.0f} ms, and is black with its name after {shown * 1000:.0f} ms")
        await self.shows(9, {2: "no video"})

    async def colors(self) -> None:
        tile = tiles(1, self.display.width, self.display.height, cfg.display.gap)[0]
        player = piscreen.PiPlayer(tile, screen)
        for camera, (w, h) in {"full709": (960, 720), "bt709": (640, 360), "bt601": (640, 360), "full601": (640, 360),
                               "nothing720": (1280, 720), "nothing360": (640, 360), "large": (1920, 1080)}.items():
            await player.load(f"{url}/{camera}", name="", audio=False, software=False, volume=0)
            x, y, pw, ph = place(tile, w, h)
            dark, bright = (16, 235) if "full" in camera else (0, 255)  # the test picture uses only 16 to 235
            for left in range(20, -1, -1):
                await asyncio.sleep(0.3)
                pic = self.display.picture()
                got = [pic.rgb(x + pw * (i + 0.5) / 7, y + ph / 3) for i in range(7)]
                off = max(abs(v - (dark, bright)[on]) for bar, right in zip(got, BARS) for v, on in zip(bar, right))
                if off <= 6 or not left:
                    break
            if len(sys.argv) > 3:
                pic.save(sys.argv[3])
            check(off <= 6, f"{camera}: the colors are right to {off} of 255: {got}")
            video = self.display.layers()[0]
            check((video["CRTC_X"], video["CRTC_Y"], video["CRTC_W"], video["CRTC_H"]) == (x, y, pw, ph) and
                  (video["SRC_W"] >> 16, video["SRC_H"] >> 16) == (w, h), f"{camera}: all of the picture, in the middle")
        await player.close()

    async def refused(self) -> None:
        LIMIT.write_text("20000")
        await self.wall.apply(view(9))
        await asyncio.sleep(6)
        dark = self.dark()
        check(0 < len(dark) < 9, f"tiles without room: {sorted(dark)}")
        await self.shows(9, dark)
        await asyncio.sleep(11)  # vvplay tries again each 10 seconds
        await self.shows(9, dark)
        check(len(warnings) == len(dark), f"one line in the log for each: {warnings}")
        LIMIT.write_text(str(ROOM))
        await self.shows(9)
        await self.wall.clear()
        LIMIT.write_text("20000")
        await self.wall.apply(view(9))
        while not self.dark():
            await asyncio.sleep(0.05)
        LIMIT.write_text(str(ROOM))
        await asyncio.sleep(4)
        check(self.dark(), f"tiles that wait for their next try: {sorted(self.dark())}")
        await self.shows(9)

    async def through(self, copy) -> None:
        """From now on `copy` passes on what the second camera sends.

        This has its own thread: it takes time to read the screen, and the data must not wait for that.
        """
        async def back(reader, writer):
            while data := await reader.read(1 << 16):
                writer.write(data)

        async def camera(reader, writer):
            far = await asyncio.open_connection(host, int(port))
            with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):  # somebody hangs up
                await asyncio.gather(back(reader, far[1]), copy(far[0], writer))
        host, port = url.removeprefix("rtsp://").split(":")
        loop = asyncio.new_event_loop()
        threading.Thread(target=loop.run_forever, daemon=True).start()
        relay = await asyncio.to_thread(asyncio.run_coroutine_threadsafe(asyncio.start_server(camera, "127.0.0.1", 0), loop).result)

        async def resolve(cam: str, channel: int) -> str:
            address = await self.resolve(cam, channel)
            return address.replace(f":{port}", f":{relay.sockets[0].getsockname()[1]}") if cam == "cam1" else address
        self.wall.resolver = resolve

    async def silent(self) -> None:
        flow = threading.Event()
        flow.set()

        async def copy(reader, writer):
            while data := await reader.read(1 << 16):
                while not flow.is_set():
                    await asyncio.sleep(0.05)
                writer.write(data)
        await self.through(copy)
        await self.wall.apply(view(4))
        await self.shows(4)
        flow.clear()
        started, player = time.monotonic(), screen.players[1]
        await asyncio.wait_for(player.ended(), 10)
        took = time.monotonic() - started
        check(piscreen.STALL - 0.5 < took < piscreen.STALL + 1, f"a silent camera ends after {took:.1f} s")
        await self.shows(4, {1: "no video"})
        flow.set()
        await self.shows(4)

    def ages(self) -> list[float]:
        """How old the two clocks on the screen are. They change each half second."""
        pic = self.display.picture()
        grey = [pic.rgb(t.x + t.w / 2, t.y + t.h / 2)[1] for t in tiles(2, self.display.width, self.display.height, cfg.display.gap)]
        return [(int(time.time() * 2) - round((g - 20) / 3)) % 64 / 2 for g in grey]

    async def pace(self, seconds: float) -> list[tuple[float, float]]:
        """For each tile that plays: new pictures a second, and the longest time without one."""
        last, count, longest, end = {}, {}, {}, time.monotonic() + seconds
        while (now := time.monotonic()) < end:
            for layer in self.display.layers():
                if layer["CRTC_H"] > 60 and layer["FB_ID"]:  # a video, not a name
                    key = layer["CRTC_X"], layer["CRTC_Y"]
                    if key in last and layer["FB_ID"] != last[key][0]:
                        count[key] = count.get(key, 0) + 1
                        longest[key] = max(longest.get(key, 0), now - last[key][1])
                    if key not in last or layer["FB_ID"] != last[key][0]:
                        last[key] = layer["FB_ID"], now
            await asyncio.sleep(0.004)
        return [(round(count.get(k, 0) / seconds, 1), round(longest.get(k, seconds), 2)) for k in sorted(last)]

    async def stalls(self) -> None:
        how = {"speed": 1, "pause": True}
        await self.through(lambda reader, writer: passing(reader, writer, how))
        await self.wall.apply(view(2))
        await self.shows(2)
        await asyncio.sleep(2)
        pace = await self.pace(9)
        check(len(pace) == 2 and max(gap for _, gap in pace) < 0.2, f"the network stands still 0.25 s each 1.5 s: {pace} (pictures/s, longest gap)")
        check(not warnings, f"nothing to say: {warnings}")
        await self.wall.clear()
        how.update(speed=1 / 3, pause=False)
        await self.wall.apply(view(2))
        await self.shows(2)
        await asyncio.sleep(2)
        pace = await self.pace(6)
        check(len(pace) == 2 and min(rate for rate, _ in pace) > 10, f"a camera that counts at a third of the speed: {pace}")
        check(not warnings, f"nothing to say: {warnings}")

    async def slow(self) -> None:
        how = {"speed": 1}
        await self.through(lambda reader, writer: passing(reader, writer, how))
        self.clocks = True
        INSIDE.write_text("300")
        for speed, wait, limit in (1, 14, 5), (3, 24, 9):
            how["speed"] = speed
            await self.wall.apply(view(2))
            for _ in range(20):
                await asyncio.sleep(0.5)
                if (ages := self.ages())[0] < 1.5 and ages[1] < 1.5:
                    break
            check(max(ages) < 1.5, f"the clocks of the cameras are on the screen, {ages} s old")
            PACE.write_text("67")  # 15 pictures a second, and the cameras send 30
            started, oldest = time.monotonic(), [0, 0]
            while time.monotonic() - started < wait:
                await asyncio.sleep(0.2)
                oldest = [max(a, b) for a, b in zip(oldest, self.ages())]
            PACE.write_text("0")
            check(oldest[0] < 5 and oldest[1] < limit, f"time stamps x {speed}: the oldest pictures in {wait} s were {oldest} s old")
            said = sorted(line.split(" stays")[0] for line in warnings if "only with gaps" in line)
            check(said == ["Tile 1", "Tile 2"], f"one line in the log for each: {said}")
            warnings.clear()
            await self.wall.clear()
        self.clocks = False
        INSIDE.write_text("8")
        # A pause of the program is no slow decoder. The tiles catch up and leave nothing out.
        await self.wall.apply(view(2))
        await self.shows(2)
        os.kill(self.child, signal.SIGSTOP)
        await asyncio.sleep(2)
        os.kill(self.child, signal.SIGCONT)
        await asyncio.sleep(1)
        await self.shows(2)
        check(not warnings, f"nothing to say after a pause of 2 s: {warnings}")

    @staticmethod
    def dark() -> dict:
        return {i: "cannot be shown" for i, p in screen.players.items() if p.text.endswith("cannot be shown")}

    async def views(self) -> None:
        await self.wall.apply(view(9))
        await self.shows(9)
        before, shared, own = files(self.child), memory(), rss(self.child)
        await self.wall.apply(view(5))  # each tile gets another place and size
        await self.shows(5)
        for i in range(60):
            await self.wall.apply(view((1, 9, 4, 5, 2, 8)[i % 6]))
            await asyncio.sleep((0, 0.05, 0.4, 1)[i % 4])
        await self.wall.apply(view(9))
        await self.shows(9)
        now = files(self.child)
        check(len(now) == len(before), f"files of vvplay before {len(before)}, after {len(now)}")
        check(memory() <= shared + 40, f"memory of the kernel before {shared} MB, after {memory()} MB")  # one start takes 2 MB, and there were about 290
        check(rss(self.child) <= own + 200, f"memory of vvplay before {own} KB, after {rss(self.child)} KB")
        # The next camera needs a long time to answer. The picture of the last one must not stand under its name.
        calls = []  # a writer that nobody holds closes the connection
        silent = await asyncio.start_server(lambda _r, w: calls.append(w), "127.0.0.1", 0)
        player = screen.players[4]
        task = asyncio.create_task(player.load(f"rtsp://127.0.0.1:{silent.sockets[0].getsockname()[1]}/x", name="Next",
                                               audio=False, software=False, volume=0))
        await asyncio.sleep(0.5)
        pic = self.display.picture()
        check(black(pic, player.tile) and label(pic, player.tile, "Next"), "black while the next camera starts")
        task.cancel()


def ticks(pid: int) -> str:
    return next(line for line in open(f"/proc/{pid}/status") if line.startswith("voluntary_ctxt_switches"))


def rss(pid: int) -> int:
    return next(int(line.split()[1]) for line in open(f"/proc/{pid}/status") if line.startswith("VmRSS"))


def memory() -> int:
    """MB that are in use and belong to no process: the pictures of the decoder, and the network."""
    m = {k: int(v.split()[0]) for k, v in (line.split(":") for line in open("/proc/meminfo"))}
    return (m["MemTotal"] - m["MemFree"] - m["Buffers"] - m["Cached"] - m["AnonPages"] - m["Slab"]) // 1024


class Warnings(logging.Handler):
    def emit(self, record) -> None:
        if record.levelno == logging.WARNING and record.getMessage().startswith("Tile"):
            warnings.append(record.getMessage())


if __name__ == "__main__":
    story, url = {"wall": "wall_"}.get(sys.argv[1], sys.argv[1]), sys.argv[2]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    warnings: list = []
    logging.getLogger("vviewport.piscreen").addHandler(Warnings())
    cfg = Config()
    cfg.display.decode_budget = 0
    if story == "silent":
        piscreen.STALL = 4
    screen = piscreen.PiScreen(cfg)
    screen.agent = Agent()
    started = time.monotonic()
    result = screen.run()
    print(f"{time.monotonic() - started:.0f} s")
    sys.exit(result)
