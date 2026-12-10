"""Runs the real macOS window against a local RTSP server. Started by test_gstplayer.py.

Usage: window_app.py <drag|views> <rtsp url>. It prints PASSED and exits with 0, or prints what went wrong.

drag   A person drags the window edge while nine tiles play, then closes the window. The app must survive, and no
       video thread may ask AppKit for `visibleRect`. That call crashes the app only now and then, so this looks for
       the call itself.
views  Protect changes the live view many times, also while tiles still start. The window must show exactly the last
       view. Then the person quits the app.

The window is on top but almost invisible, because macOS draws no video in a covered window.
"""

import asyncio
import logging
import math
import os
import sys
import threading
import time

import objc
from AppKit import (
    NSApp, NSApplication, NSApplicationActivationPolicyAccessory, NSEvent, NSEventTypeLeftMouseDown,
    NSEventTypeLeftMouseDragged, NSEventTypeLeftMouseUp, NSMakePoint, NSView,
)
from Foundation import NSThread
from PyObjCTools import AppHelper

# Stay out of the Dock. GStreamer and MacWindow both ask for an icon later, so refuse that.
NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
objc.classAddMethods(NSApplication, [objc.selector(lambda self, policy: True, selector=b"setActivationPolicy:",
                                                   signature=NSApplication.setActivationPolicy_.signature)])

from vviewport import macwindow  # noqa: E402
from vviewport.config import Config  # noqa: E402
from vviewport.display import Wall  # noqa: E402

story, url = sys.argv[1:]
logging.basicConfig(level=logging.INFO)
macwindow.TITLE = "vviewport test"
wrong_thread = []
visible_rect = NSView.instanceMethodForSelector_(b"visibleRect")


def visibleRect(self):
    if not NSThread.isMainThread():
        wrong_thread.append(self.className())
    return visible_rect(self)


objc.classAddMethods(NSView, [objc.selector(visibleRect, selector=b"visibleRect", signature=NSView.visibleRect.signature)])


def check(ok: bool, what: str) -> None:
    print("ok  " if ok else "FAIL", what, flush=True)
    if not ok:
        os._exit(1)


def view(layout: int) -> dict:
    cams = [{"id": f"cam{i}", "name": f"Cam {i}", "channels": [{"id": 0, "width": 320, "height": 240, "fps": 15}]}
            for i in range(9)]
    return {"liveview": {"layout": layout, "slots": [{"cameras": [f"cam{i}"]} for i in range(layout)]}, "cameras": cams}


class Agent:
    """Stands in for App: the same Wall and GstPlayer, but no console."""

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

    def drawn(self) -> list:
        sinks = [r.player.pipe and r.player.pipe.get_by_name("vsink") for r in self.wall.runners.values()]
        # glimagesink is a bin around the sink that counts
        return [s.iterate_sinks().next()[1].get_property("stats").get_value("rendered") if s else 0 for s in sinks]

    async def all_play(self, tiles: int) -> None:
        async with asyncio.timeout(20):
            while not (len(self.drawn()) == tiles and min(self.drawn()) > 20):
                await asyncio.sleep(0.1)

    async def drag(self) -> None:
        await self.wall.apply(view(9))
        await self.all_play(9)
        widths = await asyncio.to_thread(drag)
        check(len(widths) > 20, f"the drag gave {len(widths)} window widths")
        check(not wrong_thread, f"visibleRect came from a video thread {len(wrong_thread)} times")
        await self.all_play(9)
        AppHelper.callAfter(win.window.performClose_, None)

    async def views(self) -> None:
        for gap in (0, 0.005, 0.02, 0.1, 0.2, 0.22, 0.24, 0.26, 0.28, 0.3, 0.2, 0.25, 0.3):
            await self.wall.apply(view(9))
            await asyncio.sleep(gap)
            await self.wall.apply(view(4))
            await asyncio.sleep(gap)
        await self.all_play(4)
        boxes = win.window.contentView().subviews().count()
        check(boxes == len(win.surfaces) == 4, f"4 tiles wanted, {boxes} in the window")
        AppHelper.callAfter(NSApp().terminate_, None)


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
win.agent, make_window, win._build = Agent(), win._build, build
sys.exit(win.run())
