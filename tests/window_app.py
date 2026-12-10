"""Runs the real macOS window against a local RTSP server. Started by test_gstplayer.py.

Usage: window_app.py <drag|views|app> <rtsp url> <tcp port> <udp port>. It prints PASSED and exits with 0, or prints
what went wrong. After each step every tile must be in its place, with its own name and live pictures.

drag   A person drags the window edge while nine tiles play, then closes the window.
views  Protect changes the live view many times, also while tiles still start. The window must show exactly the last
       view. A tile must be black when its camera is not there, and from the moment that its stream ends until it
       plays again. Then the person quits the app.
app    The whole app with a small stand-in for Protect: adoption, four tiles, and a clean stop on SIGTERM.

The window is on top but almost invisible.
"""

import asyncio
import ctypes
import logging
import math
import os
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
from vviewport.config import Config  # noqa: E402
from vviewport.display import Wall  # noqa: E402

story, url = sys.argv[1:3]
logging.basicConfig(level=logging.INFO)
macwindow.TITLE = "vviewport test"
COLORS = ["black", "blue", "green", "cyan", "red", "magenta", "yellow", "white"]
BARS = ["white", "yellow", "cyan", "green", "magenta", "red", "blue"]
seen: dict = {}


def check(ok: bool, what: str) -> None:
    print("ok  " if ok else "FAIL", what, flush=True)
    if not ok:
        os._exit(1)


def bars(memory) -> list[str]:
    """The colors across the picture in a tile."""
    w, h = memory.width(), memory.height()
    top = macwindow.IOSURFACE.IOSurfaceGetBaseAddress(objc.pyobjc_id(memory))
    row = ctypes.string_at(top + memory.bytesPerRow() * (h // 3), w * 4)
    pixels = (row[(2 * i + 1) * w // 14 * 4:][:3] for i in range(7))  # blue, green, red
    return [COLORS[(p[2] > 127) * 4 + (p[1] > 127) * 2 + (p[0] > 127)] for p in pixels]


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
        if "no video" in text and memory is not None:
            check(False, f"{n} says {text!r} and still shows a picture")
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
        odd = macwindow.Picture(322, 3)  # macOS wants longer rows than 322 pixels
        rows = [bytes([i + 1]) * 322 * 4 for i in range(3)]
        odd.write(b"".join(rows))
        top = macwindow.IOSURFACE.IOSurfaceGetBaseAddress(odd.ref)
        check(odd.pitch > odd.row and [ctypes.string_at(top + i * odd.pitch, odd.row) for i in range(3)] == rows,
              f"a picture with rows of {odd.row} bytes in memory with rows of {odd.pitch}")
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
                async with session.post(f"https://127.0.0.1:{cfg.device.mgmt_port}/api/adopt", json=body, ssl=ctx) as r:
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


def build() -> None:
    make_window()
    win.window.setFrameAutosaveName_("")  # keep the place of the person's own window
    win.window.setLevel_(3)
    win.window.setAlphaValue_(0.02)
    win.window.setIgnoresMouseEvents_(True)
    win.window.orderFrontRegardless()


cfg = Config()
cfg.display.decode_budget = 0
win = macwindow.MacWindow(cfg)
make_window, win._build = win._build, build
if story == "app":
    folder = tempfile.TemporaryDirectory()
    cfg.state_dir, cfg.controller.host = folder.name, "127.0.0.1"
    cfg.device.ip, cfg.device.mac = "127.0.0.1", "02:11:22:33:44:55"
    cfg.device.mgmt_port, cfg.device.discovery_port = map(int, sys.argv[3:5])
    threading.Thread(target=lambda: asyncio.run(adopt_and_stop()), daemon=True).start()
else:
    win.agent = Agent()
sys.exit(win.run())
