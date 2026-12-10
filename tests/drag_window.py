"""Opens the real macOS window, plays one stream in nine tiles and drags the window edge. Run by test_gstplayer.py.

Usage: drag_window.py <rtsp url>. Exit code 0 means that the window survived, every tile drew video, and
no video thread asked AppKit for `visibleRect`. That call crashes the app only now and then, so the test looks for the
call itself. The window is on top but almost invisible, because macOS draws no video in a covered window.
"""

import asyncio
import math
import sys
import threading
import time

import objc
from AppKit import (
    NSApp, NSEvent, NSEventTypeLeftMouseDown, NSEventTypeLeftMouseDragged, NSEventTypeLeftMouseUp, NSMakePoint, NSView,
)
from Foundation import NSThread

from vviewport import macwindow
from vviewport.config import Config
from vviewport.layouts import Tile

macwindow.NSApplicationActivationPolicyRegular = 1  # no Dock icon
macwindow.TITLE = "vviewport test"
drawn, sizes, wrong_thread = [], set(), []
visible_rect = NSView.instanceMethodForSelector_(b"visibleRect")


def visibleRect(self):
    if not NSThread.isMainThread():
        wrong_thread.append(self.className())
    return visible_rect(self)


objc.classAddMethods(NSView, [objc.selector(visibleRect, selector=b"visibleRect", signature=NSView.visibleRect.signature)])


class Agent:
    def __init__(self) -> None:
        self.loop, self.stop = None, asyncio.Event()

    def request_stop(self) -> None:
        self.loop.call_soon_threadsafe(self.stop.set)

    async def run(self) -> int:
        self.loop = asyncio.get_running_loop()
        tiles = [Tile(i, i % 3 * 640, i // 3 * 360, 638, 358) for i in range(9)]
        players = [macwindow.GstPlayer(t, win.cfg.display, win) for t in tiles]
        for p in players:
            await p.load(sys.argv[1], name="Yard", audio=False, software=False, volume=0)
        threading.Thread(target=drag, daemon=True).start()
        await self.stop.wait()
        for p in players:
            _, sink = p.pipe.get_by_name("vsink").iterate_sinks().next()  # glimagesink is a bin around the real one
            drawn.append(sink.get_property("stats").get_value("rendered"))
            await p.close()
        return 0


def mouse(kind, x: float) -> None:
    w = win.window
    NSApp().postEvent_atStart_(
        NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
            kind, NSMakePoint(x, w.frame().size.height / 2), 0, time.monotonic(), w.windowNumber(), None, 0, 1, 1.0),
        False)


def drag() -> None:
    time.sleep(2)
    for _ in range(6):
        edge = win.window.frame().size.width - 1
        mouse(NSEventTypeLeftMouseDown, edge)
        for i in range(100):
            mouse(NSEventTypeLeftMouseDragged, edge + 250 * math.sin(i / 8))
            time.sleep(0.01)
            sizes.add(int(win.window.frame().size.width))
        mouse(NSEventTypeLeftMouseUp, edge)
        time.sleep(0.1)
    win.agent.request_stop()


def build() -> None:
    make_window()
    win.window.setLevel_(3)
    win.window.setAlphaValue_(0.02)
    win.window.setIgnoresMouseEvents_(True)
    win.window.orderFrontRegardless()


win = macwindow.MacWindow(Config())
win.agent, make_window, win._build = Agent(), win._build, build
win.run()
print(f"frames drawn per tile {drawn}, window widths {len(sizes)}, visibleRect from a video thread {wrong_thread}")
sys.exit(not (len(drawn) == 9 and min(drawn) > 20 and len(sizes) > 20 and not wrong_thread))
