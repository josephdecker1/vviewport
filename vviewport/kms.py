"""The screen of a computer without a desktop, through the kernel's display interface (DRM/KMS).

The display chip puts every video on its own plane, scales it and mixes the planes. So no video picture is copied,
and there is no X server and no GPU work. One thread sends the newest picture of every tile to the chip in one step
per screen refresh. On top of the videos lies the paper: a screen-sized plane that is transparent except for text.
"""

from __future__ import annotations

import ctypes as C
import fcntl
import glob
import gzip
import logging
import mmap
import os
import struct
import threading
from typing import Callable, Optional

LOG = logging.getLogger(__name__)

U16, U32, U64, I32 = C.c_uint16, C.c_uint32, C.c_uint64, C.c_int
OVERLAY, PRIMARY = 0, 1
ALLOW_MODESET = 0x400
OBJ_CRTC, OBJ_CONNECTOR, OBJ_PLANE = 0xCCCCCCCC, 0xC0C0C0C0, 0xEEEEEEEE
FONTS = "/usr/share/consolefonts/Lat15-TerminusBold{}.psf.gz"


def fourcc(code: str) -> int:
    return int.from_bytes(code.encode(), "little")


def _struct(name: str, *fields) -> type:
    return type(name, (C.Structure,), {"_fields_": [(n, t) for t, names in fields for n in names.split()]})


Mode = _struct("Mode", (U32, "clock"), (U16, "w hss hse ht hskew h vss vse vt vscan"), (U32, "refresh flags type"),
               (C.c_char * 32, "name"))
Resources = _struct("Resources", (I32, "n_fbs"), (C.POINTER(U32), "fbs"), (I32, "n_crtcs"), (C.POINTER(U32), "crtcs"),
                    (I32, "n_connectors"), (C.POINTER(U32), "connectors"), (I32, "n_encoders"),
                    (C.POINTER(U32), "encoders"), (U32, "min_w max_w min_h max_h"))
Connector = _struct("Connector", (U32, "id encoder type type_id"), (I32, "connection"), (U32, "mm_w mm_h"),
                    (I32, "subpixel n_modes"), (C.POINTER(Mode), "modes"), (I32, "n_props"), (C.c_void_p, "props values"),
                    (I32, "n_encoders"), (C.POINTER(U32), "encoders"))
Encoder = _struct("Encoder", (U32, "id type crtc possible_crtcs possible_clones"))
PlaneIds = _struct("PlaneIds", (U32, "n"), (C.POINTER(U32), "ids"))
PlaneInfo = _struct("PlaneInfo", (U32, "n_formats"), (C.POINTER(U32), "formats"),
                    (U32, "id crtc fb crtc_x crtc_y x y possible_crtcs gamma"))
Props = _struct("Props", (U32, "n"), (C.POINTER(U32), "ids"), (C.POINTER(U64), "values"))
Enum = _struct("Enum", (U64, "value"), (C.c_char * 32, "name"))
Prop = _struct("Prop", (U32, "id flags"), (C.c_char * 32, "name"), (I32, "n_values"), (C.POINTER(U64), "values"),
               (I32, "n_enums"), (C.POINTER(Enum), "enums"), (I32, "n_blobs"), (C.c_void_p, "blobs"))


def _libdrm() -> C.CDLL:
    lib = C.CDLL("libdrm.so.2", use_errno=True)
    for name, result in (("drmModeGetResources", Resources), ("drmModeGetConnector", Connector),
                         ("drmModeGetEncoder", Encoder), ("drmModeGetPlaneResources", PlaneIds),
                         ("drmModeGetPlane", PlaneInfo), ("drmModeObjectGetProperties", Props),
                         ("drmModeGetProperty", Prop)):
        getattr(lib, name).restype = C.POINTER(result)
    lib.drmModeAtomicAlloc.restype = C.c_void_p
    lib.drmModeAtomicAddProperty.argtypes = [C.c_void_p, U32, U32, U64]
    lib.drmModeAtomicCommit.argtypes = [I32, C.c_void_p, U32, C.c_void_p]
    lib.drmModeAtomicFree.argtypes = [C.c_void_p]
    return lib


class Framebuffer:
    """A picture in memory that the display chip can read. The kernel forgets it when Python does."""

    def __init__(self, display: "Display", handle: int, w: int, h: int, code: int, pitches, offsets) -> None:
        self.display, self.id = display, 0
        four, fb = U32 * 4, U32()
        display.check(display.lib.drmModeAddFB2(
            display.fd, w, h, code, four(*[handle] * len(pitches)), four(*pitches), four(*offsets), C.byref(fb), 0),
            f"picture {w}x{h} refused, pitch {list(pitches)}, offset {list(offsets)}")
        self.id = fb.value

    def __del__(self) -> None:
        if self.id:
            self.display.lib.drmModeRmFB(self.display.fd, self.id)


class Memory:
    """Memory of the display that Python can write. The kernel gives it zeroed.

    It stays as long as this object, its `map` or a picture made from it is there.
    """

    def __init__(self, display: "Display", width: int, height: int, bits: int) -> None:
        self.display = display
        made = bytearray(struct.pack("IIIIIIQ", height, width, bits, 0, 0, 0, 0))
        fcntl.ioctl(display.fd, 0xC02064B2, made)  # DRM_IOCTL_MODE_CREATE_DUMB
        *_, self.handle, self.pitch, size = struct.unpack("IIIIIIQ", made)
        where = bytearray(struct.pack("IIQ", self.handle, 0, 0))
        fcntl.ioctl(display.fd, 0xC01064B3, where)  # DRM_IOCTL_MODE_MAP_DUMB
        self.map = mmap.mmap(display.fd, size, offset=struct.unpack("IIQ", where)[2])

    def __del__(self) -> None:
        self.display.forget_memory(self.handle)


class Plane:
    """One layer of the screen. show() and hide() can be called from any thread."""

    def __init__(self, display: "Display", pid: int, formats: set) -> None:
        self.display, self.id, self.formats = display, pid, formats
        self.props = display.props(pid, OBJ_PLANE)
        self.refused: Callable[[str], None] = lambda why: None
        self.sent: dict = {}  # what the chip knows already, so that a new picture is one change and not ten
        self.on_screen = None  # keeps the picture alive while the chip reads it

    def choice(self, prop: str, name: str) -> dict:
        """The value of a named choice, for show(). Empty when the chip does not have it."""
        choices = self.props[prop][3] if prop in self.props else {}
        return {prop: choices[name]} if name in choices else {}

    def show(self, fb: Framebuffer, size: tuple, place: tuple, keep=None, extra: dict = {}) -> None:
        """Show `fb` of `size` (w, h) at `place` (x, y, w, h). `keep` stays alive as long as the picture is needed."""
        x, y, w, h = place
        self.display.put(self, {"FB_ID": fb.id, "CRTC_ID": self.display.crtc, "SRC_X": 0, "SRC_Y": 0,
                                "SRC_W": size[0] << 16, "SRC_H": size[1] << 16,
                                "CRTC_X": x, "CRTC_Y": y, "CRTC_W": w, "CRTC_H": h, **extra}, (fb, keep))

    def hide(self) -> None:
        self.display.put(self, {"FB_ID": 0, "CRTC_ID": 0}, None)


class Display:
    def __init__(self) -> None:
        self.lib = _libdrm()
        self.fd, connector = self._open()
        try:
            self._setup(connector)
        except BaseException:
            os.close(self.fd)
            raise

    # ------------------------------------------------------------- setup
    def check(self, result: int, what: str) -> int:
        if result < 0:
            code = C.get_errno() or -result
            raise OSError(code, f"{what}: {os.strerror(code)}")
        return result

    def _open(self):
        for path in sorted(glob.glob("/dev/dri/card*")):
            fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
            ok = all(self.lib.drmSetClientCap(fd, U64(cap), U64(1)) == 0 for cap in (2, 3))  # all planes, atomic
            res = self.lib.drmModeGetResources(fd) if ok else None
            for i in range(res[0].n_connectors if res else 0):
                con = self.lib.drmModeGetConnector(fd, res[0].connectors[i])
                if con and con[0].connection == 1 and con[0].n_modes and con[0].n_encoders:
                    LOG.info("Display: %s", path)
                    self.crtcs = [res[0].crtcs[k] for k in range(res[0].n_crtcs)]
                    return fd, con[0]
            os.close(fd)
        raise RuntimeError("no screen found: is the HDMI cable in, and is the screen on?")

    def props(self, obj: int, kind: int) -> dict:
        """Name -> (id, value, flags, {choice: value}) for a display object."""
        out, got = {}, self.lib.drmModeObjectGetProperties(self.fd, obj, kind)
        for i in range(got[0].n if got else 0):
            p = self.lib.drmModeGetProperty(self.fd, got[0].ids[i])[0]
            out[p.name.decode()] = (p.id, got[0].values[i], p.flags,
                                    {p.enums[k].name.decode(): p.enums[k].value for k in range(p.n_enums)})
        return out

    def _setup(self, con) -> None:
        if not self.lib.drmIsMaster(self.fd):
            raise RuntimeError("another program uses the screen, for example a desktop")
        modes = [con.modes[i] for i in range(con.n_modes)]
        fits = [m for m in modes if m.w <= 1920 and m.h <= 1200] or modes  # the Pi 3 cannot do more
        mode = next((m for m in fits if m.type & 8), fits[0])  # 8: the one the screen prefers
        self.width, self.height = mode.w, mode.h
        possible = self.lib.drmModeGetEncoder(self.fd, con.encoders[0])[0].possible_crtcs
        index = next(i for i in range(len(self.crtcs)) if possible >> i & 1)
        self.crtc = self.crtcs[index]
        planes = []
        ids = self.lib.drmModeGetPlaneResources(self.fd)[0]
        for i in range(ids.n):
            info = self.lib.drmModeGetPlane(self.fd, ids.ids[i])[0]
            if info.possible_crtcs >> index & 1:
                planes.append(Plane(self, info.id, {info.formats[k] for k in range(info.n_formats)}))
        planes.sort(key=lambda p: (p.props.get("zpos", (0, 0))[1], p.id))
        overlays = [p for p in planes if p.props["type"][1] == OVERLAY]
        if len(overlays) < 2:
            raise RuntimeError("this display cannot put videos on top of each other (no overlay planes)")
        # The text needs the top one. The base plane is the last choice: some chips want it to fill the screen.
        top = overlays.pop()
        self.order = overlays + [p for p in planes if p.props["type"][1] == PRIMARY]
        self.free = list(self.order)
        self._lock, self._wake = threading.Lock(), threading.Condition()
        self._todo: dict = {}
        self.paper = Paper(self, top)
        blob = U32()
        self.check(self.lib.drmModeCreatePropertyBlob(self.fd, C.byref(mode), C.sizeof(mode), C.byref(blob)), "mode")
        con_props, crtc_props = self.props(con.id, OBJ_CONNECTOR), self.props(self.crtc, OBJ_CRTC)
        changes = [(con.id, con_props["CRTC_ID"][0], self.crtc), (self.crtc, crtc_props["MODE_ID"][0], blob.value),
                   (self.crtc, crtc_props["ACTIVE"][0], 1)]
        for plane in planes:
            if plane is not top:
                changes += [(plane.id, plane.props[k][0], 0) for k in ("FB_ID", "CRTC_ID")]
        top.sent, top.on_screen = self._todo.pop(top)
        changes += [(top.id, top.props[k][0], v) for k, v in top.sent.items()]
        self._commit(changes, ALLOW_MODESET)
        LOG.info("Screen %dx%d at %d Hz, %d video layers", mode.w, mode.h, mode.refresh, len(self.free))
        self.start()

    def start(self) -> None:
        self._quit = False
        self._thread = threading.Thread(target=self._work, name="screen", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._wake:
            self._quit = True
            self._wake.notify()
        self._thread.join(5)

    # ------------------------------------------------------------- pictures
    def import_memory(self, dmabuf: int) -> int:
        handle = U32()
        self.check(self.lib.drmPrimeFDToHandle(self.fd, dmabuf, C.byref(handle)), "memory of the decoder")
        return handle.value

    def forget_memory(self, handle: int) -> None:
        self.lib.drmCloseBufferHandle(self.fd, U32(handle))

    def take(self) -> Optional[Plane]:
        with self._lock:
            return self.free.pop(0) if self.free else None

    def give(self, plane: Plane) -> None:
        plane.refused = lambda why: None
        plane.hide()
        with self._lock:
            self.free.append(plane)
            self.free.sort(key=self.order.index)

    def put(self, plane: Plane, values: dict, keep) -> None:
        with self._wake:
            self._todo[plane] = (values, keep)  # a newer picture replaces one that was not shown yet
            self._wake.notify()

    def _commit(self, changes: list, flags: int = 0) -> None:
        """Returns when the change is on the screen."""
        req = self.lib.drmModeAtomicAlloc()
        try:
            for obj, prop, value in changes:
                self.check(self.lib.drmModeAtomicAddProperty(req, obj, prop, value & 0xFFFFFFFFFFFFFFFF), "change")
            self.check(self.lib.drmModeAtomicCommit(self.fd, req, flags, None), "the display refused the picture")
        finally:
            self.lib.drmModeAtomicFree(req)

    def _work(self) -> None:
        try:
            self._run()
        except Exception:  # noqa: BLE001  (without this thread the last pictures would stay and look live)
            LOG.exception("The screen stopped working")
            os._exit(1)

    def _run(self) -> None:
        while True:
            with self._wake:
                while not self._todo and not self._quit:
                    self._wake.wait()
                todo, self._todo = self._todo, {}
                last = self._quit
            changes = {p: [(p.id, p.props[k][0], v) for k, v in values.items() if p.sent.get(k) != v]
                       for p, (values, _) in todo.items()}
            try:
                self._commit([c for part in changes.values() for c in part])
                shown = list(todo)
            except OSError:
                shown = [p for p in todo if self._alone(p, changes[p])]  # find the one that the display refuses
            for p in shown:
                p.sent.update(todo[p][0])
                p.on_screen = todo[p][1]
            if last:
                return

    def _alone(self, plane: Plane, changes: list) -> bool:
        try:
            self._commit(changes)
            return True
        except OSError as exc:
            plane.refused(str(exc.strerror))
            return False

    def close(self) -> None:
        self.stop()
        os.close(self.fd)  # the kernel brings the text console back


class Paper:
    """Text on top of the videos. One bit of transparency is enough, so a pixel takes 2 bytes where the chip allows."""

    def __init__(self, display: Display, plane: Plane) -> None:
        self.plane, self.width = plane, display.width
        small = fourcc("AR15") in plane.formats
        self.px = 2 if small else 4
        self.white, self.black = (b"\xff\xff", b"\x00\x80") if small else (b"\xff" * 4, b"\x00\x00\x00\xff")
        memory = Memory(display, display.width, display.height, self.px * 8)
        self.map, self.pitch = memory.map, memory.pitch
        fb = Framebuffer(display, memory.handle, display.width, display.height, fourcc("AR15" if small else "AR24"),
                         [self.pitch], [0])
        self.font = Font("24x12" if display.height >= 900 else "20x10")
        plane.show(fb, (display.width, display.height), (0, 0, display.width, display.height))

    def write(self, x: int, y: int, width: int, text: str) -> int:
        """White on black, at most `width` pixels. Returns the width used."""
        text = text[:max(0, width // self.font.width - 1)]
        rows = self.font.rows(text, self.white, self.black) if text else []
        for i, row in enumerate(rows):
            at = (y + i) * self.pitch + x * self.px
            self.map[at:at + len(row)] = row
        return len(rows[0]) // self.px if rows else 0

    def wipe(self, x: int, y: int, width: int) -> None:
        for i in range(self.font.height):
            at = (y + i) * self.pitch + x * self.px
            self.map[at:at + width * self.px] = bytes(width * self.px)


class Font:
    """A console font (PSF version 2). It needs no font library."""

    def __init__(self, size: str) -> None:
        data = gzip.open(FONTS.format(size)).read()
        magic, _, start, _, count, step, self.height, self.width = struct.unpack("<8I", data[:32])
        if magic != 0x864AB572:
            raise ValueError("not a PSF2 font")
        self.glyphs = [data[start + i * step:start + (i + 1) * step] for i in range(count)]
        self.index = {}
        for i, chars in enumerate(data[start + count * step:].split(b"\xff")[:count]):
            for ch in chars.split(b"\xfe")[0].decode("utf-8", "ignore"):
                self.index.setdefault(ch, i)

    def rows(self, text: str, on: bytes, off: bytes) -> list[bytes]:
        """One bytes object per row of pixels, with half a letter of space on both sides."""
        step, space = (self.width + 7) // 8, off * (self.width // 2)
        glyphs = [self.glyphs[self.index.get(ch, self.index.get("?", 0))] for ch in text]
        out = []
        for y in range(self.height):
            bits = (int.from_bytes(g[y * step:(y + 1) * step], "big") >> (step * 8 - self.width) for g in glyphs)
            out.append(space + b"".join(on if b >> (self.width - 1 - x) & 1 else off
                                        for b in bits for x in range(self.width)) + space)
        return out
