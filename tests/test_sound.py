"""The sound of one camera (sound.py), into a file in the place of the speakers."""

import subprocess
import sys
import time

import pytest

pytest.importorskip("gi")
from test_gstplayer import rtsp, running_server  # noqa: E402,F401


def loudest(data: bytes) -> int:
    return max(map(abs, memoryview(data[:len(data) // 2 * 2]).cast("h")), default=0)


def test_the_sound_follows_the_volume_and_ends_with_its_parent(rtsp, tmp_path):  # noqa: F811
    out = tmp_path / "sound"
    out.touch()

    def more(seconds=1.0) -> int:
        time.sleep(0.5)  # what is on its way
        at = out.stat().st_size
        time.sleep(seconds)
        return loudest(out.read_bytes()[at:])

    run = subprocess.Popen([sys.executable, "-m", "vviewport.sound", f"audio/x-raw,format=S16LE ! filesink buffer-mode=unbuffered location={out}"],
                           stdin=subprocess.PIPE, text=True, bufsize=1)
    try:
        run.stdin.write(f"{rtsp.url}/cam0\n100\n")
        for _ in range(100):
            if out.stat().st_size:
                break
            time.sleep(0.1)
        loud = more()
        assert loud > 5000 and len(rtsp.setups) == 1, "it must not ask for the video too"
        run.stdin.write("25\n")
        assert loud / 5 < more() < loud / 3
        run.stdin.write("0\n")
        assert more() == 0 and out.stat().st_size > 0
        run.stdin.close()
        assert run.wait(5) == 0
    finally:
        run.kill()
        run.wait()


def test_no_sound_from_a_camera_that_is_gone(rtsp):  # noqa: F811
    run = subprocess.Popen([sys.executable, "-m", "vviewport.sound", "fakesink"], stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                           text=True, bufsize=1)
    run.stdin.write(f"{rtsp.url}/nothing\n100\n")  # and the input stays open
    try:
        assert run.wait(20) == 1 and "vviewport.sound: " in run.stderr.read()
    finally:
        run.kill()
        run.wait()
