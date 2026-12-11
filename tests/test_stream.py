"""The way from the network to the decoder in vvplay: player/stream.h with made-up cameras, through tests/stream_test.c."""

import random
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

CC = shutil.which("cc") or shutil.which("gcc")
if not CC:
    pytest.skip("no C compiler", allow_module_level=True)

START = b"\0\0\0\1"
OK = b"RTSP/1.0 200 OK\r\nCSeq: 4\r\nSession: 1\r\n\r\n"
PPS = b"\x68\xee\x3c\x80"


@pytest.fixture(scope="module")
def program(tmp_path_factory):
    out = tmp_path_factory.mktemp("stream") / "stream_test"
    subprocess.run([CC, "-g", "-O1", "-Wall", "-Wextra", "-Werror", "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                    "-o", out, Path(__file__).with_name("stream_test.c")], check=True)
    return out


@pytest.fixture
def play(program, tmp_path):
    def run(data: bytes, sets: bytes = b"", channel=0, step=1000, pause=0):
        (tmp_path / "data").write_bytes(sets + data)
        got = subprocess.run([program, tmp_path / "data", str(channel), str(len(sets)), str(step), str(pause)],
                             capture_output=True, text=True, timeout=60)
        assert got.returncode == 0, got.stderr[-3000:]
        lines = [line.partition(" ") for line in got.stdout.splitlines()]
        return [bytes.fromhex(v) for k, _, v in lines if k == "picture"], {k: v for k, _, v in lines if k != "picture"}
    return run


def sps(w, h, *, profile=77, crop_right=0, crop_bottom=0, fields=False, order=0, scaling=False, colors=None, full=False, shape=0,
        offset=-3, in_order=False, reorder=0, refs=1):
    """A sequence parameter set. w and h are whole blocks of 16, the crop is in pixels. colors: the number of the matrix.
    in_order: with the bitstream restriction (H.264 E.1.1) that says how many pictures may come out of order (reorder)."""
    b = ""

    def bits(value, n):
        nonlocal b
        b += f"{value:0{n}b}"

    def ue(value):
        n = (value + 1).bit_length()
        bits(value + 1, 2 * n - 1)

    def se(value):
        ue(2 * value - 1 if value > 0 else -2 * value)

    bits(0x67, 8), bits(profile, 8), bits(0, 8), bits(31, 8), ue(0)
    if profile == 100:
        ue(1), ue(0), ue(0), bits(0, 1), bits(scaling, 1)
        if scaling:
            for i in range(8):
                bits(i in (0, 6), 1)
                for k in range({0: 16, 6: 64}.get(i, 0)):
                    se(1 if k % 2 else -1)
    ue(0), ue(order)
    if order == 0:
        ue(2)
    if order == 1:
        bits(0, 1), se(offset), se(2), ue(2), se(5), se(-5)
    ue(refs), bits(0, 1), ue(w // 16 - 1), ue(h // 16 // (1 + fields) - 1), bits(not fields, 1)
    if fields:
        bits(0, 1)
    bits(1, 1), bits(bool(crop_right or crop_bottom), 1)
    if crop_right or crop_bottom:
        ue(0), ue(crop_right // 2), ue(0), ue(crop_bottom // 2 // (1 + fields))
    vui = colors is not None or full or shape or in_order
    bits(bool(vui), 1)
    if vui:
        bits(bool(shape), 1)
        if shape:
            bits(shape, 8)
        if shape == 255:
            bits(4, 16), bits(3, 16)
        signal = colors is not None or full or bool(shape)
        bits(0, 1), bits(signal, 1)
        if signal:
            bits(5, 3), bits(full, 1), bits(colors is not None, 1)
        if colors is not None:
            bits(1, 8), bits(1, 8), bits(colors, 8)
        bits(0, 5), bits(in_order, 1)  # chroma location, timing, two HRDs, picture structure
        if in_order:
            bits(1, 1), ue(2), ue(1), ue(16), ue(16), ue(reorder), ue(max(refs, reorder, 1))
    b += "1" + "0" * (-len(b) - 1 & 7)
    out, zeros = bytearray(), 0
    for byte in int(b, 2).to_bytes(len(b) // 8, "big"):
        if zeros == 2 and byte < 4:  # would look like the start of a unit
            out.append(3)
            zeros = 0
        out.append(byte)
        zeros = 0 if byte else zeros + 1
    return bytes(out)


class Camera:
    """Makes the packets of a camera."""

    def __init__(self, channel=0, seq=65530):
        self.channel, self.seq, self.time = channel, seq, 0xFFFFFF00

    def packet(self, payload, last=False, head=b"", flags=0, tail=b""):
        self.seq = self.seq + 1 & 0xFFFF
        rtp = struct.pack(">BBHII", 0x80 | flags, 96 | last << 7, self.seq, self.time, 7) + head + payload + tail
        return struct.pack(">cBH", b"$", self.channel, len(rtp)) + rtp

    def next(self):
        self.time = self.time + 3000 & 0xFFFFFFFF

    def pieces(self, unit, size=100, last=True):
        """The unit in pieces (FU-A)."""
        body = [unit[i:i + size] for i in range(1, len(unit), size)]
        return [self.packet(bytes([unit[0] & 0xE0 | 28, (i == 0) << 7 | (i == len(body) - 1) << 6 | unit[0] & 31]) + part,
                            last and i == len(body) - 1) for i, part in enumerate(body)]

    def together(self, *units, last=False):
        """Several units in one packet (STAP-A)."""
        return self.packet(b"\x78" + b"".join(struct.pack(">H", len(u)) + u for u in units), last)


SLICE = {"P": 0x98, "I": 0x88, "B": 0x9C}  # the first slice of the picture, then its type: ue 5, 7 or 6


def unit(kind, size, seed=0, slice=None):
    """A unit with random data. A slice starts with the right head, so that it is not taken for a B picture."""
    head = bytes([SLICE[slice or ("I" if kind == 5 else "P")]]) if kind in (1, 5) else b""
    return bytes([0x60 | kind]) + head + random.Random(seed * 100 + kind).randbytes(size - 1 - len(head))


SPS = sps(1280, 720)
SAID = sps(1280, 720, in_order=True)  # as vvplay gives it to the decoder
KEY, P1, P2 = unit(5, 2500), unit(1, 700, 1), unit(1, 90, 2)


def usual(cam=None):
    """Parameter sets in one packet, a key picture in pieces, then two more pictures."""
    cam = cam or Camera()
    out = [cam.together(SPS, PPS), *cam.pieces(KEY)]
    cam.next()
    out += cam.pieces(P1)
    cam.next()
    out.append(cam.packet(P2, last=True))
    return out


PICTURES = [START + SAID + START + PPS + START + KEY, START + P1, START + P2]


@pytest.mark.parametrize("step", [1, 3, 7, 1000, 100000])
@pytest.mark.parametrize("pause", [0, 5])
def test_the_decoder_gets_whole_pictures(play, step, pause):
    """In whatever portions the network brings the data, and also when the decoder has no free buffer for some time."""
    pictures, end = play(OK + b"".join(usual()), step=step, pause=pause)
    assert pictures == PICTURES
    assert end == {"size": "1280x720 bt709", "end": "", "left": "0"}


def test_other_things_in_the_connection_do_not_matter(play):
    """Answers to keep-alive requests, with and without a text, reports about the stream, and the sound."""
    cam, report = Camera(channel=2), Camera(channel=3)
    parts = usual(cam)
    for at, extra in ((3, b"RTSP/1.0 200 OK\r\nCSeq: 5\r\n\r\n"), (9, report.packet(b"\xC8" * 50)), (12, Camera(channel=0).packet(KEY[:80])),
                      (20, b"RTSP/1.0 454 Session Not Found\r\nCSeq: 6\r\nContent-Length: 6\r\n\r\n$\0\0\2xy")):
        parts.insert(at, extra)
    for step in (1, 50, 5000):
        pictures, end = play(OK + b"".join(parts), channel=2, step=step)
        assert pictures == PICTURES and end["end"] == "" and end["left"] == "0"


def test_nothing_before_the_first_whole_picture(play):
    """The connection starts in the middle. The parameter sets come from the description."""
    cam = Camera()
    parts = cam.pieces(P1)
    cam.next()
    parts += cam.pieces(KEY)
    cam.next()
    parts += [cam.packet(P2, last=True)]
    pictures, _ = play(OK + b"".join(parts), sets=START + SPS + START + PPS)
    assert pictures == [START + SAID + START + PPS + START + KEY, START + P2]


def test_without_the_mark_at_the_end_of_a_picture(play):
    """The next time stamp ends it."""
    cam = Camera()
    parts = [cam.packet(SPS), cam.packet(PPS), *cam.pieces(KEY, last=False)]
    cam.next()
    parts += [cam.packet(P1), *cam.pieces(unit(1, 300, 5), last=False)]   # one picture of two units
    cam.next()
    parts.append(cam.packet(P2, last=True))
    pictures, _ = play(OK + b"".join(parts))
    assert pictures == [PICTURES[0], START + P1 + START + unit(1, 300, 5), START + P2]


def test_long_packet_heads(play):
    """Two more sources, an extension of 2 words, and 5 bytes of filling."""
    cam = Camera()
    parts = [cam.together(SPS, PPS, KEY, last=True)]
    cam.next()
    parts.append(cam.packet(P2, last=True, head=b"srcAsrcB" + b"\xBE\xDE\0\2" + b"extended", flags=0x32, tail=b"\0\0\0\0\5"))
    pictures, _ = play(OK + b"".join(parts))
    assert pictures == [PICTURES[0], START + P2]


def test_a_lost_packet_costs_one_unit(play):
    """Nothing of a unit comes after its missing piece, and the pictures after it are whole."""
    parts = usual()
    del parts[27]  # of P1
    pictures, _ = play(OK + b"".join(parts))
    assert pictures[0] == PICTURES[0] and pictures[2] == PICTURES[2]
    assert PICTURES[1].startswith(pictures[1]) and len(pictures[1]) < len(PICTURES[1])


def test_a_slow_decoder_goes_on_with_the_next_key_picture(play):
    cam = Camera()
    parts = usual(cam)
    cam.next()
    pictures, end = play(OK + b"".join(parts + usual(cam)), pause=-1)
    assert pictures == [PICTURES[0]] * 2 and end["end"] == "" and end["left"] == "0"
    # The same in the middle of a unit. The camera says too early that the picture is complete.
    cam = Camera()
    parts = [cam.together(SPS, PPS), *cam.pieces(KEY, last=False)]
    parts[4] = parts[4][:5] + bytes([parts[4][5] | 0x80]) + parts[4][6:]
    cam.next()
    pictures, _ = play(OK + b"".join(parts + usual(cam)), pause=-1, step=100)
    assert pictures == [PICTURES[0][:len(PICTURES[0]) - len(KEY) + 401], PICTURES[0]]


def test_a_picture_that_is_too_large_is_left_out(play):
    cam = Camera()
    parts = [cam.together(SPS, PPS, KEY, last=True)]
    cam.next()
    parts += cam.pieces(unit(1, 70000), size=1400)  # stream_test has room for 65536
    cam.next()
    parts.append(cam.packet(P2, last=True))
    pictures, end = play(OK + b"".join(parts))
    assert pictures == [PICTURES[0], START + P2] and end["end"] == ""


def test_a_new_size_ends_the_stream(play):
    """The tile starts again with a new decoder. The same parameter sets again are normal."""
    cam = Camera()
    parts = usual(cam)
    cam.next()
    parts.append(cam.together(SPS, PPS, KEY, last=True))
    cam.next()
    parts.append(cam.together(sps(640, 368, crop_bottom=8, colors=1), PPS, KEY, last=True))  # the same colors as before
    pictures, end = play(OK + b"".join(parts))
    assert len(pictures) == 4 and end["end"] == "the camera changed its picture to 640x360"


def said_by_vvplay(play, data):
    """The set as vvplay gives it to the decoder: from the connection, and from the description of the stream."""
    pictures, end = play(OK + Camera().together(data, PPS, KEY, last=True))
    assert len(pictures) == 1 and end["end"] == "", end
    described, _ = play(OK + b"".join(Camera().pieces(KEY)), sets=START + data + START + PPS)
    assert described == pictures
    head, said, rest = pictures[0].split(START, 2)[0], pictures[0].split(START)[1], pictures[0].split(START, 2)[2]
    assert head == b"" and rest == PPS + START + KEY
    return said


@pytest.mark.parametrize("how", [dict(crop_bottom=8), dict(crop_bottom=8, colors=1), dict(colors=1, full=True, shape=255),
                                 dict(crop_bottom=8, fields=True, profile=100, scaling=True), dict(order=1, offset=-2 ** 29),
                                 dict(refs=2), dict(refs=0), dict(refs=16, colors=6)])
def test_the_sets_say_that_the_pictures_stay_in_order(play, how):
    """Without that, the decoder of the Pi holds back up to 16 pictures before the first comes out, and again after each key
    picture. The rest of the set stays as it was. The decoder may keep as many pictures as the set has references."""
    w, h = (1920, 1088) if how.get("profile") else (720, 576) if "order" in how else (640, 368)
    data, said = sps(w, h, **how), sps(w, h, **how, in_order=True)
    assert said != data
    assert said_by_vvplay(play, data) == said


# The sets of three cameras, read on a Pi Zero W on 2026-12-11. ffmpeg's trace_headers read the changed ones without an error,
# with all fields of the camera and then the restriction: no picture out of order, a buffer of one.
REAL = [("674d001ee941405ff2c2000007d20001d53808", "674d001ee941405ff2c2000007d20001d5381b41108d40"),  # Main 3.0, timing
        ("27640033ad00ce80a02ff966a020203e00000300020000030078604000f4240005b8dffff814",  # High 5.1: chroma location, timing, an
         "27640033ad00ce80a02ff966a020203e00000300020000030078604000f4240005b8dffff81da08846a0"),  # HRD, picture structure
        ("674d401f8d8d40780b7fe02dc040405000003e80000ea609da08846a", None)]  # Main 3.1, says it already


@pytest.mark.parametrize("data,said", REAL)
def test_the_sets_of_real_cameras(play, data, said):
    data = bytes.fromhex(data)
    assert said_by_vvplay(play, data) == (bytes.fromhex(said) if said else data)


@pytest.mark.parametrize("data", [bytes.fromhex(REAL[1][0])[:30], sps(640, 368, refs=17)])
def test_a_set_that_this_does_not_understand_stays_as_it_is(play, data):
    """A set that ends inside its VUI, and one with more references than H.264 allows."""
    assert said_by_vvplay(play, data) == data


def test_a_set_that_says_it_already_stays_as_it_is(play):
    """Also its B pictures: the camera said how many may come out of order."""
    for data in (sps(640, 368, in_order=True), sps(640, 368, in_order=True, reorder=2, colors=1)):
        cam = Camera()
        parts = [cam.together(data, PPS, KEY)]
        cam.next()
        parts.append(cam.packet(unit(1, 300, 1, slice="B"), last=True))
        pictures, end = play(OK + b"".join(parts))
        assert pictures == [START + data + START + PPS + START + KEY, START + unit(1, 300, 1, slice="B")] and end["end"] == ""


def test_b_pictures_end_the_stream_and_the_next_one_keeps_the_sets(play, program, tmp_path):
    """A camera with B pictures changes their order, so the set must not say otherwise. vvplay then starts the tile again with
    keep, and the sets stay as the camera sent them."""
    cam = Camera()
    parts = [cam.together(SPS, PPS), *cam.pieces(KEY)]
    cam.next()
    parts += cam.pieces(unit(1, 700, 1, slice="B"))
    cam.next()
    parts.append(cam.packet(P2, last=True))
    pictures, end = play(OK + b"".join(parts))
    assert pictures == [PICTURES[0]] and end["end"] == "the camera sends B pictures, so its stream starts again as it is"
    (tmp_path / "data").write_bytes(OK + b"".join(parts))
    got = subprocess.run([program, tmp_path / "data", "0", "0", "1000", "0", "keep"], capture_output=True, text=True, timeout=60)
    assert got.returncode == 0, got.stderr[-3000:]
    lines = [line.partition(" ") for line in got.stdout.splitlines()]
    assert [bytes.fromhex(v) for k, _, v in lines if k == "picture"] == [
        START + SPS + START + PPS + START + KEY, START + unit(1, 700, 1, slice="B"), START + P2]


@pytest.mark.parametrize("data,why", [
    (b"RTSP/1.0 454 Session Not Found\r\nCSeq: 4\r\n\r\n", "the server refused: RTSP/1.0 454 Session Not Found"),
    (b"x" * 3000, "the server sent something that is not RTSP"),
    (b"RTSP/1.0 200 OK\0\0\0\0", "the server sent something that is not RTSP"),
    (b"RTSP/1.0 200 OK\r\nContent-Length: -5\r\n\r\n", "the server sent a text of -5 bytes"),
    (b"RTSP/1.0 200 OK\r\nContent-Length: 99999999999\r\n\r\n", "the server sent a text of 99999999999 bytes")])
def test_a_server_that_does_not_play(play, data, why):
    assert play(data)[1]["end"] == why


@pytest.mark.parametrize("data,size", [
    (sps(1280, 720), "1280x720 bt709"), (sps(640, 368, crop_bottom=8), "640x360 bt601"),
    (sps(1920, 1088, crop_bottom=8, profile=100), "1920x1080 bt709"), (sps(960, 720, colors=1, full=True), "960x720 bt709 full"),
    (sps(640, 368, crop_bottom=8, colors=1), "640x360 bt709"), (sps(1280, 720, colors=6), "1280x720 bt601"),
    (sps(1280, 720, colors=5, full=True, shape=255), "1280x720 bt601 full"), (sps(1280, 720, full=True, shape=1), "1280x720 bt709 full"),
    (sps(1920, 1088, crop_bottom=8, fields=True, profile=100, scaling=True), "1920x1080 bt709"),
    (sps(720, 576, order=1), "720x576 bt601"), (sps(720, 576, order=2, crop_right=16), "704x576 bt601"),
    (sps(720, 576, order=1, offset=-2 ** 29), "720x576 bt601")])  # so many zeros that a 3 must stand between them
def test_size_and_colors_of_a_camera(play, data, size):
    cam = Camera()
    assert play(OK + cam.together(data, PPS, KEY, last=True))[1]["size"] == size


@pytest.mark.parametrize("packet", [b"", b"\x80", b"\x80\x60\0\1\0\0\0\1\0\0\0", b"\x80\x60\0\1\0\0\0\1\0\0\0\0", b"\x90\x60\0\1\0\0\0\1\0\0\0\0ab",
                                    b"\x8f\x60\0\1\0\0\0\1\0\0\0\0abcd", b"\xa0\x60\0\1\0\0\0\1\0\0\0\xff"])
def test_packets_that_are_too_short(play, packet):
    """The last thing in the memory, so that the sanitizer sees a look behind the end."""
    pictures, end = play(OK + b"".join(usual()) + b"$\0" + struct.pack(">H", len(packet)) + packet)
    assert pictures == PICTURES and end == {"size": "1280x720 bt709", "end": "", "left": "0"}


def test_pictures_that_the_decoder_cannot_do(play):
    """Larger than 1920, or High 4:2:2. They never start."""
    for data in (sps(2688, 1520), sps(1920, 1952), b"\x67\x7a\x00\x1f\xb6\xcd"):
        pictures, _ = play(OK + Camera().together(data, PPS, KEY, last=True))
        assert pictures == []


def test_a_number_that_is_too_large(play):
    """The largest step that a scaling list can write. The sanitizer sees an overflow."""
    b = f"{0x67:08b}{100:08b}{0:08b}{31:08b}" + "1" + "010" + "1" + "1" + "0" + "1" + "1" + "0" * 31 + "1" * 30 + "0"
    b += "1" * (-len(b) % 8)
    play(OK + Camera().together(int(b, 2).to_bytes(len(b) // 8, "big"), PPS, KEY, last=True))


def test_damaged_data(program, tmp_path):
    """Random damage, 20,000 times. The sanitizers watch each byte."""
    sets = START + sps(1920, 1088, crop_bottom=8, profile=100, scaling=True, colors=1, full=True) + START + PPS
    data = OK + b"".join(usual()) + b"RTSP/1.0 200 OK\r\nCSeq: 5\r\nContent-Length: 3\r\n\r\nabc"
    (tmp_path / "data").write_bytes(sets + data)
    got = subprocess.run([program, tmp_path / "data", "0", str(len(sets)), "fuzz", "20000"], capture_output=True, text=True, timeout=300)
    assert got.returncode == 0, got.stderr[-3000:]
    assert int(got.stdout.split()[0]) > 5000  # otherwise the damage stops everything at the start, and this finds nothing
