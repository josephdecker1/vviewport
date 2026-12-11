"""Reads the picture back that the virtual display (vkms) makes for vvplay."""

import ctypes as C
import fcntl
import mmap
import os
import select
import struct

ALLOW_MODESET = 0x400
CRTC, CONNECTOR, PLANE = 0xCCCCCCCC, 0xC0C0C0C0, 0xEEEEEEEE
WRITEBACK = 18


def _u32(n):
    return (C.c_uint32 * n)()


def _ioctl(fd, number, form, *values):
    data = bytearray(struct.pack(form, *values))
    fcntl.ioctl(fd, 3 << 30 | len(data) << 16 | ord("d") << 8 | number, data)
    return struct.unpack(form, data)


class Display:
    """Uses the card file of the running vvplay, because only one program can change the screen."""

    def __init__(self, pid: int) -> None:
        number = next(f for f in os.listdir(f"/proc/{pid}/fd") if os.readlink(f"/proc/{pid}/fd/{f}").startswith("/dev/dri/card"))
        pidfd = os.pidfd_open(pid)
        self.fd = C.CDLL(None, use_errno=True).syscall(438, pidfd, int(number), 0)  # pidfd_getfd
        os.close(pidfd)
        fcntl.ioctl(self.fd, 0x4010640D, struct.pack("QQ", 5, 1))  # show the writeback connector too
        crtcs, connectors = _u32(8), _u32(8)
        _ioctl(self.fd, 0xA0, "4Q8I", 0, C.addressof(crtcs), C.addressof(connectors), 0, 0, 8, 8, 0, 0, 0, 0, 0)
        self.crtc = crtcs[0]
        kinds = {c: _ioctl(self.fd, 0xA7, "4Q12I", *[0] * 8, c, *[0] * 7)[9] for c in connectors if c}
        self.connector = next(c for c, kind in kinds.items() if kind == WRITEBACK)
        self.ids = {name: pid for name, (pid, _) in self.props(self.connector, CONNECTOR).items()}
        mode = self.props(self.crtc, CRTC)["MODE_ID"][1]
        blob = C.create_string_buffer(68)
        _ioctl(self.fd, 0xAC, "IIQ", mode, 68, C.addressof(blob))
        self.width, _, _, _, _, self.height = struct.unpack_from("6H", blob.raw, 4)
        handle, self.pitch, size = _ioctl(self.fd, 0xB2, "6IQ", self.height, self.width, 32, 0, 0, 0, 0)[4:]
        at = _ioctl(self.fd, 0xB3, "IIQ", handle, 0, 0)[2]
        self.memory = mmap.mmap(self.fd, size, offset=at)
        self.fb = _ioctl(self.fd, 0xB8, "5I4I4I4I4x4Q", 0, self.width, self.height, int.from_bytes(b"XR24", "little"), 0,
                         handle, 0, 0, 0, self.pitch, *[0] * 7, *[0] * 4)[0]
        # Once and without a picture. This restarts the screen, and vkms forgets a picture that comes with a restart.
        self._set(CRTC_ID=self.crtc)

    def props(self, obj: int, kind: int) -> dict:
        """Name -> (id, value)."""
        ids, values = _u32(64), (C.c_uint64 * 64)()
        n = _ioctl(self.fd, 0xB9, "2Q3I4x", C.addressof(ids), C.addressof(values), 64, obj, kind)[2]
        names = (bytes(_ioctl(self.fd, 0xAA, "2QII32sII", 0, 0, i, 0, b"", 0, 0)[4]).rstrip(b"\0").decode() for i in ids[:n])
        return {name: (i, v) for name, i, v in zip(names, ids, values)}

    def layers(self) -> list[dict]:
        """What each layer of the screen shows, from the bottom to the top. Without the layers that are off."""
        ids = _u32(64)
        n = _ioctl(self.fd, 0xB5, "QI4x", C.addressof(ids), 64)[1]
        got = ({k: v for k, (_, v) in self.props(p, PLANE).items()} for p in ids[:n])
        return [p for p in got if p["FB_ID"]]

    def _set(self, **want: int) -> None:
        objs, counts = (C.c_uint32 * 1)(self.connector), (C.c_uint32 * 1)(len(want))
        props, values = (C.c_uint32 * len(want))(*(self.ids[k] for k in want)), (C.c_uint64 * len(want))(*want.values())
        _ioctl(self.fd, 0xBC, "2I6Q", ALLOW_MODESET, 1, *map(C.addressof, (objs, counts, props, values)), 0, 0)

    def picture(self) -> "Picture":
        fence = C.c_int32(-1)
        self._set(WRITEBACK_FB_ID=self.fb, WRITEBACK_OUT_FENCE_PTR=C.addressof(fence))
        if not select.select([fence.value], [], [], 5)[0]:
            raise TimeoutError("the display did not give its picture back")
        os.close(fence.value)
        return Picture(self.memory[:], self.width, self.height, self.pitch)


class Picture:
    def __init__(self, data: bytes, width: int, height: int, pitch: int) -> None:
        self.data, self.width, self.height, self.pitch = data, width, height, pitch

    def rgb(self, x: float, y: float) -> tuple[int, int, int]:
        at = int(y) * self.pitch + int(x) * 4
        return tuple(self.data[at:at + 3][::-1])

    def part(self, x: int, y: int, w: int, h: int) -> list[bytes]:
        """Rows of pixels, without the fourth byte."""
        rows = (self.data[(y + i) * self.pitch + x * 4:(y + i) * self.pitch + (x + w) * 4] for i in range(h))
        return [b"".join(r[k:k + 3] for k in range(0, len(r), 4)) for r in rows]

    def save(self, path: str) -> None:
        rgb = bytearray(len(self.data) // 4 * 3)
        rgb[0::3], rgb[1::3], rgb[2::3] = self.data[2::4], self.data[1::4], self.data[0::4]
        with open(path, "wb") as f:
            f.write(b"P6 %d %d 255\n" % (self.width, self.height) + rgb)
