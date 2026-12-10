"""One macOS window that holds every tile. AppKit needs the main thread, so the agent runs in a second one."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import signal
import threading
from concurrent.futures import Future

import objc
from AppKit import (
    NSApp, NSApplication, NSApplicationActivationPolicyRegular, NSBackingStoreBuffered, NSBezierPath, NSBox, NSBoxCustom,
    NSColor, NSEvent, NSEventTypeApplicationDefined, NSFont, NSImage, NSMakeRect, NSMenu, NSMenuItem, NSObject,
    NSScreen, NSTerminateLater, NSTextField, NSView, NSWindow, NSWindowCollectionBehaviorFullScreenPrimary,
    NSWindowOcclusionStateVisible, NSWindowStyleMaskClosable, NSWindowStyleMaskMiniaturizable,
    NSWindowStyleMaskResizable, NSWindowStyleMaskTitled,
)
from Foundation import NSActivityIdleDisplaySleepDisabled, NSDictionary, NSNull, NSProcessInfo, NSTimer
from PyObjCTools import AppHelper

from .app import App
from .config import Config
from .gstplayer import Gst, GstPlayer, gi
from .layouts import Tile

gi.require_version("GstVideo", "1.0")
from gi.repository import GstVideo  # noqa: E402

LOG = logging.getLogger(__name__)

TITLE = "UP Viewport"


def on_main(fn, *args) -> Future:
    """Run fn on the main thread and return a Future with its result."""
    fut: Future = Future()

    def call() -> None:
        try:
            fut.set_result(fn(*args))
        except Exception as exc:  # noqa: BLE001
            fut.set_exception(exc)

    AppHelper.callAfter(call)
    return fut


def c_function(library: str, name: str, result, *args):
    f = getattr(ctypes.CDLL(f"/System/Library/Frameworks/{library}.framework/{library}"), name)
    f.restype, f.argtypes = result, args
    return f


def constant(name: str) -> ctypes.c_void_p:
    return ctypes.c_void_p.in_dll(ctypes.CDLL("/System/Library/Frameworks/CoreVideo.framework/CoreVideo"), name)


P, SIZE, U32 = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32
cv_create = c_function("CoreVideo", "CVPixelBufferCreate", ctypes.c_int, P, SIZE, SIZE, U32, P, P)
cv_set = c_function("CoreVideo", "CVBufferSetAttachment", None, P, P, P, U32)
cv_surface = c_function("CoreVideo", "CVPixelBufferGetIOSurface", P, P)
cv_release = c_function("CoreVideo", "CVPixelBufferRelease", None, P)
lock = c_function("IOSurface", "IOSurfaceLock", ctypes.c_int, P, U32, P)
unlock = c_function("IOSurface", "IOSurfaceUnlock", ctypes.c_int, P, U32, P)
address = c_function("IOSurface", "IOSurfaceGetBaseAddressOfPlane", P, P, SIZE)
row_bytes = c_function("IOSurface", "IOSurfaceGetBytesPerRowOfPlane", SIZE, P, SIZE)


class Picture:
    """Memory that the macOS window server reads itself, in the format of the decoder (NV12). macOS makes the colors.

    Not one of GStreamer's own sinks: glimagesink keeps about 0.1 MB for every stream start and can crash while a
    person resizes the window, and avsamplebufferlayersink crashes when a stream stops (both in 1.28.9).
    """

    def __init__(self, width: int, height: int, matrix: str, kind: bytes) -> None:
        with objc.autorelease_pool():
            options, made = NSDictionary.dictionaryWithDictionary_({"IOSurfaceProperties": {}}), P()
            if cv_create(None, width, height, int.from_bytes(kind, "big"), objc.pyobjc_id(options), ctypes.byref(made)):
                raise MemoryError(f"macOS gives no memory for a picture of {width}x{height}")
            cv_set(made, constant("kCVImageBufferYCbCrMatrixKey"), constant(f"kCVImageBufferYCbCrMatrix_{matrix}"), 1)
            self.ref = cv_surface(made)
            self.memory = objc.objc_object(c_void_p=self.ref)
            cv_release(made)
        self.rows = height, (height + 1) // 2

    def write(self, plane: int, data, stride: int, at: int) -> None:
        """Copy brightness (plane 0) or colors (plane 1), from `at` in `data`, with `stride` bytes from row to row."""
        rows, pitch = self.rows[plane], row_bytes(self.ref, plane)
        lock(self.ref, 0, None)
        try:
            to = memoryview((ctypes.c_ubyte * (pitch * rows)).from_address(address(self.ref, plane))).cast("B")
            if stride == pitch:
                to[:] = data[at:at + pitch * rows]
            else:
                n = min(stride, pitch)
                for y in range(rows):
                    to[y * pitch:y * pitch + n] = data[at + y * stride:at + y * stride + n]
        finally:
            unlock(self.ref, 0, None)


class Surface:
    """A black box with the video and the camera name on top of it."""

    def __init__(self, screen: "MacWindow", tile: Tile) -> None:
        self.screen, self.tile = screen, tile
        self.box = NSBox.alloc().init()
        self.box.setBoxType_(NSBoxCustom)
        self.box.setBorderWidth_(0)
        self.box.setContentViewMargins_((0, 0))
        self.box.setFillColor_(NSColor.blackColor())
        self.video, self.layer = NSView.alloc().init(), objc.lookUpClass("CALayer").layer()
        self.layer.setContentsGravity_("resizeAspect")
        self.layer.setActions_({"contents": NSNull.null()})  # or macOS fades from each picture to the next one
        self.video.setLayer_(self.layer)
        self.video.setWantsLayer_(True)
        self.label = NSTextField.labelWithString_("")
        self.label.setTextColor_(NSColor.whiteColor())
        self.label.setFont_(NSFont.systemFontOfSize_weight_(12, 0.23))
        self.box.contentView().addSubview_(self.video)
        self.box.contentView().addSubview_(self.label)
        self.kind, self.pictures = None, []
        self.turn, self.live, self.software = 0, False, None

    def attach(self, sink) -> None:
        """Runs on a GStreamer thread."""
        self.live, self.software = True, sink.get_parent().get_by_name("software")
        sink.connect("new-sample", self._frame)

    def _frame(self, sink) -> Gst.FlowReturn:
        """Runs on a GStreamer thread for every picture."""
        sample = sink.emit("pull-sample")
        if sample:
            buf, info = sample.get_buffer(), GstVideo.VideoInfo.new_from_caps(sample.get_caps())
            color = info.colorimetry
            # vtdec always makes limited range, and still says "full" when the camera sends that, as UniFi cameras do.
            full = self.software and color.range == GstVideo.VideoColorRange(1)
            old = color.matrix == GstVideo.VideoColorMatrix.BT601
            kind = info.width, info.height, "ITU_R_601_4" if old else "ITU_R_709_2", b"420f" if full else b"420v"
            if self.kind != kind:
                # on the screen, on its way, and being written
                self.kind, self.pictures = kind, [Picture(*kind) for _ in range(3)]
            # The oldest one, or the next if macOS still reads that one, as when pictures come in a burst.
            step = 2 if self.pictures[(self.turn + 1) % 3].memory.isInUse() else 1
            self.turn = (self.turn + step) % 3
            layout = GstVideo.buffer_get_video_meta(buf) or info
            for plane in (0, 1):  # each alone, because vtdec keeps them apart and buf.map() would join them first
                _, n, _, at = buf.find_memory(layout.offset[plane], 1)
                block = buf.peek_memory(n)
                ok, mapped = block.map(Gst.MapFlags.READ)
                if not ok:
                    return Gst.FlowReturn.OK
                try:
                    self.pictures[self.turn].write(plane, mapped.data, layout.stride[plane], at)
                finally:
                    block.unmap(mapped)
            AppHelper.callAfter(self._show, self.pictures[self.turn].memory)
        return Gst.FlowReturn.OK

    def _show(self, memory) -> None:
        self.layer.setContents_(memory if self.live else None)

    def clear(self) -> None:
        """Black until the next stream. The old one may still send pictures."""
        self.live = False
        AppHelper.callAfter(self._show, None)

    def set_label(self, text: str) -> None:
        def apply() -> None:
            self.label.setStringValue_(text)
            self.label.sizeToFit()
        AppHelper.callAfter(apply)

    def place(self, width: float, height: float) -> None:
        t = self.tile
        sx, sy = width / self.screen.width, height / self.screen.height
        self.box.setFrame_(NSMakeRect(t.x * sx, height - (t.y + t.h) * sy, t.w * sx, t.h * sy))
        self.video.setFrame_(self.box.contentView().bounds())
        self.label.setFrameOrigin_((8, 6))

    def close(self) -> None:
        AppHelper.callAfter(self.screen.remove, self)


def dock_icon() -> NSImage:
    """Four white tiles on blue. A plain symbol is black, and cannot be seen on a dark Dock."""
    icon = NSImage.alloc().initWithSize_((256, 256))
    icon.lockFocus()
    NSColor.colorWithRed_green_blue_alpha_(0.12, 0.42, 0.86, 1).set()
    NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(NSMakeRect(24, 24, 208, 208), 46, 46).fill()
    NSColor.whiteColor().set()
    for x in (66, 132):
        for y in (74, 132):
            NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(NSMakeRect(x, y, 58, 50), 8, 8).fill()
    icon.unlockFocus()
    return icon


class Delegate(NSObject):
    def windowDidResize_(self, _note) -> None:
        self.owner.layout()

    def windowWillClose_(self, _note) -> None:
        self.owner.quit()

    def windowDidChangeOcclusionState_(self, _note) -> None:
        self.owner.keep_awake(bool(self.owner.window.occlusionState() & NSWindowOcclusionStateVisible))

    def applicationShouldTerminate_(self, _app) -> int:
        self.owner.quitting = True
        self.owner.quit()
        return NSTerminateLater  # the agent disconnects first, see _stopped


class MacWindow:
    """The screen for GstPlayer: which decoder and sink to use, and a place for each tile."""

    sink = "appsink emit-signals=true max-buffers=1 drop=true"
    audio_sink = "osxaudiosink"

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.width, self.height = cfg.display.width or 1920, cfg.display.height or 1080
        cfg.display.width, cfg.display.height = self.width, self.height
        self.surfaces: list[Surface] = []
        self.agent = App(cfg, make_player=lambda tile: GstPlayer(tile, self))
        self.code = 0
        self.quitting = False  # macOS waits for our answer
        self.awake = None

    # ------------------------------------------------------------- called by GstPlayer
    @staticmethod
    def decoder(software) -> str:
        return f"{software} name=software ! videoconvert ! video/x-raw,format=NV12" if software else \
            "vtdec ! video/x-raw,format=NV12"

    async def add(self, tile: Tile) -> Surface:
        def make() -> Surface:
            s = Surface(self, tile)
            self.surfaces.append(s)
            self.window.contentView().addSubview_(s.box)
            self.layout()
            return s
        made = asyncio.wrap_future(on_main(make))
        try:
            return await asyncio.shield(made)
        except asyncio.CancelledError:  # the view changed already, so nobody else will remove this tile
            made.add_done_callback(lambda f: f.result().close())
            raise

    def remove(self, surface: Surface) -> None:
        surface.box.removeFromSuperview()
        if surface in self.surfaces:
            self.surfaces.remove(surface)

    # ------------------------------------------------------------- main thread
    def layout(self) -> None:
        size = self.window.contentView().bounds().size
        for s in self.surfaces:
            s.place(size.width, size.height)

    def keep_awake(self, on: bool) -> None:
        """The display stays on while a person can see the window. Covered or hidden, normal sleep comes back."""
        info = NSProcessInfo.processInfo()
        if on and not self.awake:
            self.awake = info.beginActivityWithOptions_reason_(NSActivityIdleDisplaySleepDisabled, TITLE)
        elif not on and self.awake:
            info.endActivity_(self.awake)
            self.awake = None

    def _build(self) -> None:
        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(NSApplicationActivationPolicyRegular)
        app.setApplicationIconImage_(dock_icon())
        self.delegate = Delegate.alloc().init()
        self.delegate.owner = self
        app.setDelegate_(self.delegate)
        menu, item, sub = NSMenu.alloc().init(), NSMenuItem.alloc().init(), NSMenu.alloc().init()
        sub.addItemWithTitle_action_keyEquivalent_(f"Hide {TITLE}", "hide:", "h")
        sub.addItemWithTitle_action_keyEquivalent_("Close Window", "performClose:", "w")
        sub.addItemWithTitle_action_keyEquivalent_(f"Quit {TITLE}", "terminate:", "q")
        item.setSubmenu_(sub)
        menu.addItem_(item)
        app.setMainMenu_(menu)
        visible = NSScreen.mainScreen().visibleFrame().size
        w = min(1280, visible.width * 0.75)
        style = (NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable
                 | NSWindowStyleMaskResizable)
        self.window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, w, w * self.height / self.width), style, NSBackingStoreBuffered, False)
        self.window.setReleasedWhenClosed_(False)
        self.window.setTitle_(TITLE)
        self.window.setBackgroundColor_(NSColor.colorWithWhite_alpha_(0.22, 1))  # shows in the gaps between tiles
        self.window.setContentAspectRatio_((self.width, self.height))
        self.window.setContentMinSize_((480, 480 * self.height / self.width))
        self.window.setCollectionBehavior_(NSWindowCollectionBehaviorFullScreenPrimary)
        self.window.setDelegate_(self.delegate)
        self.window.center()
        self.window.setFrameAutosaveName_("vviewport")  # opens where it was last time
        self.window.orderFront_(None)

    def quit(self) -> None:
        self.agent.request_stop()

    def _stopped(self) -> None:
        if self.quitting:
            NSApp().replyToApplicationShouldTerminate_(True)  # ends the process
        NSApp().stop_(None)  # takes effect at the next event, so send one
        NSApp().postEvent_atStart_(
            NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
                NSEventTypeApplicationDefined, (0, 0), 0, 0, 0, None, 0, 0, 0), True)

    def _work(self) -> None:
        try:
            self.code = asyncio.run(self.agent.run())
        except Exception:  # noqa: BLE001
            LOG.exception("The agent stopped")
            self.code = 1
        AppHelper.callAfter(self._stopped)

    def run(self) -> int:
        LOG.info("Loading GStreamer. The first time after an install takes 2 to 3 minutes")
        Gst.init(None)
        self._build()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: self.quit())
        # Python only handles signals between its own instructions, so give it some.
        NSTimer.scheduledTimerWithTimeInterval_repeats_block_(0.5, True, lambda _t: None)
        worker = threading.Thread(target=self._work, name="agent")
        worker.start()
        NSApp().run()
        worker.join()
        return self.code
