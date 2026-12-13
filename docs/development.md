# Development

## Files

| Path | What it is |
|---|---|
| `vviewport/discovery.py` | UDP 10001 discovery answer |
| `vviewport/mgmt.py` | HTTPS API on port 8080 (`/api/adopt` and the rest) |
| `vviewport/control.py` | The two WebSocket channels to Protect |
| `vviewport/ucp4.py` | The binary message format |
| `vviewport/layouts.py` | The 16 Viewport layouts |
| `vviewport/display.py` | Picks streams per tile, decode budget, slot cycling |
| `vviewport/player.py` | mpv windows, one per tile |
| `vviewport/gstplayer.py` | GStreamer playback, all tiles in one process |
| `vviewport/macwindow.py` | The one window on macOS |
| `vviewport/piscreen.py` | The screen of a Raspberry Pi: tells `vvplay` what to show |
| `vviewport/rtsp.py`, `vviewport/sound.py` | For the Pi: the start of a camera connection, and the sound of the one-tile layout |
| `player/vvplay.c`, `player/stream.h` | The C program that shows the cameras on a Raspberry Pi |
| `vviewport/apisource.py` | Fallback mode |
| `tests/` | Tests, including a fake Protect that adopts the device end to end |
| `tests/pi-chips/` | A virtual display and decoder that behave like a Pi's, to test `vvplay` without a Pi |
| `deploy/` | Install script, systemd units, X session, example config |

## Tests

Run the tests with `python3 -m pytest` after `uv pip install -e ".[test]"`. With `.[mac,test]` the tests also play
real video from a small RTSP server on your machine. On a Mac three tests also use the real
window, almost invisible and with no Dock icon, so keep the screen on. [tests/README.md](../tests/README.md) says what each test needs.
