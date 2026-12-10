"""Runs the real macOS window against a local RTSP server. Started by test_gstplayer.py.

Usage: window_app.py <drag|views|app> <rtsp url> <tcp port> <udp port>. It prints PASSED and exits with 0, or prints
what went wrong. After each step every tile must be in its place, with its own name and live pictures.

drag   A person drags the window edge while nine tiles play, then closes the window.
views  Protect changes the live view many times, also while tiles still start. The window must show exactly the last
       view. A tile must be black when its camera is not there, and from the moment that its stream ends until it
       plays again. A tile that changes between three cameras never shows one under the name of another. Then the
       person quits the app.
app    The whole app as a person starts it, with deploy/config.mac.toml and a small stand-in for Protect: adoption,
       four tiles, and a clean stop on SIGTERM.

The window is on top but almost invisible.
"""

import asyncio
import ctypes
import logging
import math
import os
import re
import signal
import ssl
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))  # test this checkout, not an installed copy

import aiohttp
import objc
from AppKit import (
    NSApp, NSApplication, NSApplicationActivationPolicyAccessory, NSEvent, NSEventTypeLeftMouseDown,
    NSEventTypeLeftMouseDragged, NSEventTypeLeftMouseUp, NSMakePoint, NSWindowOcclusionStateVisible,
)
from Foundation import NSBundle
from PyObjCTools import AppHelper

# Stay out of the Dock, from the first moment. GStreamer and MacWindow both ask for an icon later, so refuse that.
NSBundle.mainBundle().infoDictionary()["LSUIElement"] = "1"
NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
objc.classAddMethods(NSApplication, [objc.selector(lambda self, policy: True, selector=b"setActivationPolicy:",
                                                   signature=NSApplication.setActivationPolicy_.signature)])

from fake_controller import CAM_A, CAM_B, CAM_C, FakeProtect  # noqa: E402
from vviewport import macwindow  # noqa: E402
from vviewport.__main__ import main  # noqa: E402
from vviewport.config import Config  # noqa: E402
from vviewport.display import Wall  # noqa: E402

story, url = sys.argv[1:3]
logging.basicConfig(level=logging.INFO)
macwindow.TITLE = "vviewport test"
COLORS = ["black", "blue", "green", "cyan", "red", "magenta", "yellow", "white"]
WIDTHS = {**{f"Cam {i}": 320 + 32 * i for i in range(9)}, "Front door": 320, "Garage": 352}  # see Server
BARS = ["white", "yellow", "cyan", "green", "magenta", "red", "blue"]
seen: dict = {}


def check(ok: bool, what: str) -> None:
    print("ok  " if ok else "FAIL", what, flush=True)
    if not ok:
        os._exit(1)


def rows(memory, plane: int, first: int, count: int) -> list[bytes]:
    """Brightness (plane 0) or colors (plane 1) of a picture."""
    ref = objc.pyobjc_id(memory)
    top, pitch = macwindow.address(ref, plane), macwindow.row_bytes(ref, plane)
    return [ctypes.string_at(top + (first + i) * pitch, memory.width()) for i in range(count)]


def bars(memory) -> list[str]:
    """The colors across the picture in a tile."""
    w, h, out = memory.width(), memory.height(), []
    light, color = rows(memory, 0, h // 3, 1)[0], rows(memory, 1, h // 6, 1)[0]
    for x in ((2 * i + 1) * w // 28 * 2 for i in range(7)):
        y, u, v = 1.164 * (light[x] - 16), color[x] - 128, color[x + 1] - 128
        red, green, blue = y + 1.793 * v, y - 0.213 * u - 0.533 * v, y + 2.112 * u
        out.append(COLORS[(red > 127) * 4 + (green > 127) * 2 + (blue > 127)])
    return out


def look(names: list[str]) -> list[str]:
    """What is wrong in the window. Runs on the main thread. `names` are the texts in the tiles."""
    wrong, content = [], win.window.contentView()
    surfaces = sorted(win.surfaces, key=lambda s: s.tile.index)
    if not len(names) == len(surfaces) == len(content.subviews()):
        wrong.append(f"{len(names)} tiles wanted, {len(surfaces)} known, {len(content.subviews())} in the window")
    sx, sy = content.bounds().size.width / win.width, content.bounds().size.height / win.height
    for s, name in zip(surfaces, names):
        n, t, f, text = f"tile {s.tile.index + 1}", s.tile, s.box.frame(), s.label.stringValue()
        want = t.x * sx, (win.height - t.y - t.h) * sy, t.w * sx, t.h * sy
        if max(abs(a - b) for a, b in zip(want, (*f.origin, *f.size))) > 1:
            wrong.append(f"{n} is at {f}, not at {want}")
        if tuple(s.video.frame().size) != tuple(f.size) or tuple(s.layer.bounds().size) != tuple(f.size):
            wrong.append(f"the video does not fill {n}")
        if text != name or s.label.frame().size.width < 5 * len(name) or s.label.superview() != s.video.superview():
            wrong.append(f"{n} says {text!r}, not {name!r}")
        memory = s.layer.contents()
        if memory is not None:
            check(memory.width() == WIDTHS.get(text), f"{n} says {text!r} and shows a picture of {memory.width()} pixels")
        now = memory and (memory.hash(), memory.seed())
        if "no video" in name:
            if memory is not None:
                wrong.append(f"{n} is not black")
        elif memory is None or bars(memory) != BARS:
            wrong.append(f"{n} shows {memory and bars(memory)}")
        elif seen.get(t.index) == now:
            wrong.append(f"{n} does not move")
        seen[t.index] = now
    awake, visible = bool(win.awake), bool(win.window.occlusionState() & NSWindowOcclusionStateVisible)
    if awake != visible:
        wrong.append(f"the display is kept awake: {awake}, but the window is visible: {visible}")
    return wrong


async def shows(names: list[str], what: str) -> None:
    for _ in range(90):  # a camera that does not answer takes 10 seconds
        await asyncio.sleep(0.5)
        wrong = await asyncio.wrap_future(macwindow.on_main(look, names))
        if not wrong:
            break
    check(not wrong, f"{what}: {'; '.join(wrong) or 'all right'}")


def view(layout: int) -> dict:
    cams = [{"id": f"cam{i}", "name": f"Cam {i}", "channels": [{"id": 0, "width": 320, "height": 240, "fps": 15}]}
            for i in range(9)]
    return {"liveview": {"layout": layout, "slots": [{"cameras": [f"cam{i}"]} for i in range(layout)]}, "cameras": cams}


class Agent:
    """Stands in for App in drag and views: the same Wall and GstPlayer, but no console."""

    def __init__(self) -> None:
        self.loop, self.stop = None, asyncio.Event()

    def request_stop(self) -> None:
        self.loop.call_soon_threadsafe(self.stop.set)

    async def run(self) -> int:
        self.loop = asyncio.get_running_loop()
        self.wall = Wall(win.cfg.display, win.width, win.height, lambda tile: macwindow.GstPlayer(tile, win), self.resolve)
        await (self.drag if story == "drag" else self.views)()
        async with asyncio.timeout(5):
            await self.stop.wait()
        await self.wall.clear()
        print("PASSED", flush=True)
        return 0

    async def resolve(self, cam: str, _channel: int) -> str:
        return f"{url}/{cam}"

    async def drag(self) -> None:
        names = [f"Cam {i}" for i in range(9)]
        await self.wall.apply(view(9))
        await shows(names, "nine tiles")
        widths = await asyncio.to_thread(drag)
        check(len(widths) > 20, f"the drag gave {len(widths)} window widths")
        await shows(names, "after the drag")
        AppHelper.callAfter(win.window.performClose_, None)

    async def views(self) -> None:
        odd = macwindow.Picture(322, 3, "ITU_R_709_2", b"420v")  # macOS wants longer rows than 322 pixels
        want = [bytes([i + 1]) * 322 for i in range(5)]  # three rows of brightness, two of colors
        data = b"".join(w + b"rest" for w in want)
        odd.write(0, data, 326, 0)
        odd.write(1, data, 326, 3 * 326)
        pitch = macwindow.row_bytes(odd.ref, 0)
        check(pitch > 326 and rows(odd.memory, 0, 0, 3) + rows(odd.memory, 1, 0, 2) == want,
              f"a picture with rows of 326 bytes in memory with rows of {pitch}")
        for gap in (0, 0.005, 0.02, 0.1, 0.2, 0.22, 0.24, 0.26, 0.28, 0.3, 0.2, 0.25, 0.3):
            await self.wall.apply(view(9))
            await asyncio.sleep(gap)
            await self.wall.apply(view(4))
            await asyncio.sleep(gap)
        names = [f"Cam {i}" for i in range(4)]
        await shows(names, "the last view")
        pipe = next(r for r in self.wall.runners.values() if r.plan.tile.index == 0).player.pipe
        pipe.get_bus().post(macwindow.Gst.Message.new_eos(pipe))  # video still comes in, as after an error in the sound
        await shows(["Cam 0 - no video", *names[1:]], "a stream that ended")
        await shows(names, "and started again")
        last = view(4)
        last["liveview"]["slots"][1]["cameras"] = ["gone"]
        last["cameras"].append({**last["cameras"][0], "id": "gone", "name": "Gate"})
        await self.wall.apply(last)
        await shows(["Cam 0", "Gate - no video", "Cam 2", "Cam 3"], "a camera that is not there")
        last["liveview"]["slots"][0] = {"cameras": ["cam0", "cam5", "cam8"], "cycleInterval": 1}
        await self.wall.apply(last)
        player = next(r for r in self.wall.runners.values() if r.plan.tile.index == 0).player
        while not player.surface:
            await asyncio.sleep(0.01)
        surface, shown, memories, most = player.surface, [], set(), 0
        for _ in range(500):
            await asyncio.sleep(0.02)
            name, memory = await asyncio.wrap_future(macwindow.on_main(
                lambda: (surface.label.stringValue(), surface.layer.contents())))
            if memory is None:
                memories = set()
                continue
            check(memory.width() == WIDTHS[name], f"{name} has {memory.width()} pixels")
            memories.add(memory.hash())
            most = max(most, len(memories))
            if shown[-1:] != [name]:
                shown.append(name)
        check(shown[1:5] in (["Cam 5", "Cam 8", "Cam 0", "Cam 5"], ["Cam 8", "Cam 0", "Cam 5", "Cam 8"]),
              f"one tile shows three cameras in turn: {shown}")
        check(most == 3, f"a camera uses {most} pieces of memory in turn, so macOS never reads one that is being written")
        AppHelper.callAfter(NSApp().terminate_, None)


async def adopt_and_stop() -> None:
    """Runs next to the real App, in a thread of its own."""
    protect = FakeProtect(layout=4)
    protect.urls = {CAM_A: f"{url}/cam0", CAM_B: f"{url}/cam1", CAM_C: f"{url}/cam2"}
    await protect.start()
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    body = {"username": "ubnt", "password": "ubnt", "hosts": [f"127.0.0.1:{protect.port}"], "token": "t" * 32,
            "protocol": "wss", "mode": 0, "nvr": "UNVR4", "controller": "Protect", "consoleId": "c", "consoleName": "UNVR"}
    status = None
    async with aiohttp.ClientSession() as session:
        for _ in range(100):
            try:
                async with session.post(f"https://127.0.0.1:{sys.argv[3]}/api/adopt", json=body, ssl=ctx) as r:
                    status = r.status
                break
            except aiohttp.ClientConnectionError:
                await asyncio.sleep(0.2)
    check(status == 200, f"the app takes the adoption: {status}")
    await shows(["Front door", "Garage", "Garage"], "the view of the console")
    asyncio.get_running_loop().call_later(10, lambda: check(False, "the app stops on SIGTERM"))
    print("PASSED", flush=True)  # when the app now also ends with 0
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.sleep(60)


def mouse(kind, x: float) -> None:
    w = win.window
    NSApp().postEvent_atStart_(
        NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
            kind, NSMakePoint(x, w.frame().size.height / 2), 0, time.monotonic(), w.windowNumber(), None, 0, 1, 1.0),
        False)


def drag() -> set:
    widths = set()
    for _ in range(6):
        edge = win.window.frame().size.width - 1
        mouse(NSEventTypeLeftMouseDown, edge)
        for i in range(100):
            mouse(NSEventTypeLeftMouseDragged, edge + 250 * math.sin(i / 8))
            time.sleep(0.01)
            widths.add(int(win.window.frame().size.width))
        mouse(NSEventTypeLeftMouseUp, edge)
        time.sleep(0.1)
    return widths


def build(self) -> None:
    global win
    win = self
    make_window(self)
    win.window.setFrameAutosaveName_("")  # keep the place of the person's own window
    win.window.setLevel_(3)
    win.window.setAlphaValue_(0.02)
    win.window.setIgnoresMouseEvents_(True)
    win.window.orderFrontRegardless()


make_window, macwindow.MacWindow._build = macwindow.MacWindow._build, build
if story == "app":
    folder = tempfile.TemporaryDirectory()
    text = (Path(__file__).parents[1] / "deploy" / "config.mac.toml").read_text()
    for key, value in {"state_dir": folder.name, "ip": "127.0.0.1", "mac": "02:11:22:33:44:55", "host": "127.0.0.1"}.items():
        text, found = re.subn(f'(?m)^{key} = "[^"]*"', f'{key} = "{value}"', text)
        check(found == 1, f"config.mac.toml has {key}")
    config = Path(folder.name, "config.toml")
    config.write_text(text.replace("[device]", f"[device]\nmgmt_port = {sys.argv[3]}\ndiscovery_port = {sys.argv[4]}"))
    threading.Thread(target=lambda: asyncio.run(adopt_and_stop()), daemon=True).start()
    sys.exit(main(["-c", str(config), "run"]))
cfg = Config()
cfg.display.decode_budget = 0
win = macwindow.MacWindow(cfg)
win.agent = Agent()
sys.exit(win.run())
