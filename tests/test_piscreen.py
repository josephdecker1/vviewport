"""The screen of the Pi on the kernel's virtual display. Skipped without vkms (16 overlays and writeback) and root."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

if not (Path("/sys/devices/platform/vkms").exists() and os.geteuid() == 0):
    pytest.skip("no virtual display", allow_module_level=True)

from test_gstplayer import rtsp, running_server  # noqa: E402,F401


@pytest.mark.parametrize("story", ["wall", "hardware", "full", "refused", "views"])
def test_the_screen_shows(rtsp, story):  # noqa: F811
    """The stories are in pi_app.py."""
    run = subprocess.run([sys.executable, Path(__file__).with_name("pi_app.py"), story, rtsp.url],
                         capture_output=True, text=True, timeout=120)
    assert run.returncode == 0 and "PASSED" in run.stdout, \
        f"exit {run.returncode}\n{run.stdout[-3000:]}\n{run.stderr[-3000:]}"
