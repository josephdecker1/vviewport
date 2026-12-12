"""The screen of the Pi with real pictures, on virtual chips. Skipped without them and without root. See README.md in this folder."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

if not (Path("/sys/module/vkms").exists() and Path("/sys/module/bcm2835_codec").exists() and os.geteuid() == 0):
    pytest.skip("no virtual display and decoder", allow_module_level=True)

from test_gstplayer import rtsp, running_server  # noqa: E402,F401

PLAYER = Path(__file__).parents[1] / "player"


@pytest.fixture(scope="module")
def vvplay():
    subprocess.run(["gcc", "-O2", "-Wall", "-Wextra", "-Werror", "-o", PLAYER / "vvplay", PLAYER / "vvplay.c"], check=True)


@pytest.mark.parametrize("story", ["wall", "colors", "refused", "silent", "slow", "stalls", "views"])
def test_the_screen_shows(vvplay, rtsp, story):  # noqa: F811
    """The stories are in pi_app.py."""
    if story == "refused" and not Path("/sys/module/vkms/parameters/lbm").exists():
        pytest.skip("this virtual display has no limit")
    if story == "slow" and not Path("/sys/module/bcm2835_codec/parameters/pace_ms").exists():
        pytest.skip("this virtual decoder is always fast")
    run = subprocess.run([sys.executable, Path(__file__).with_name("pi_app.py"), story, rtsp.url],
                         capture_output=True, text=True, timeout=180)
    assert run.returncode == 0 and "PASSED" in run.stdout, \
        f"exit {run.returncode}\n{run.stdout[-3000:]}\n{run.stderr[-3000:]}"
