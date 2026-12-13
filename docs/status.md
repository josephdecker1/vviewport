# Status

**Status: works against one real Protect console.** On 2026-12-09 a UDM Pro (UniFi OS 6.0.19)
adopted vviewport running on an M1 Mac. Three H.264 cameras played without sound, within 1 second of real
time after 4.5 minutes. After a restart it reconnected without a new adoption. Another live view showed up without
a restart. On 2026-12-11 a Raspberry Pi Zero W ran it against the same console: adopted, three cameras at full rate,
with the right colors. Not tested yet: removal, cycling by time or motion, the one-tile layout with sound, a dropped
connection, H.265 from a real camera, a Raspberry Pi 3, and any other console or Protect version.

The [test plan](test-plan.md) has you check the rest on your own network.

## What is checked and what is a guess

| Item | Status |
|---|---|
| Discovery answer | Checked. Byte-exact against two frames captured from a real Viewport (before and after adoption). |
| Adoption API and logins | From the spec. Checked against the fake Protect. |
| Control channel headers and messages | From the spec. Checked against the fake Protect. |
| The X and mpv version runs on Raspberry Pi OS Bookworm's own packages | Checked with the same versions (Python 3.11, aiohttp 3.8.4, cryptography 38) on x86. Not run on a Pi. |
| The Pi's screen (`kms`) | Checked on a virtual display and a virtual decoder, by reading the screen back pixel by pixel: nine tiles with names, the place and the size of each picture, the colors of seven kinds of cameras, an offline camera, a lost connection, 60 live view changes, and a display without room for all tiles. The decoder's driver was the real one of the Pi. See [tests/README.md](../tests/README.md). On a real Pi Zero W on 2026-12-11: adopted, three cameras played with the right colors, with the processor time, memory and decoder delay in [Limits](raspberry-pi.md#limits-of-a-raspberry-pi-zero-to-3). Unchecked: how many cameras the real chips can do at once, and the sound through HDMI. |
| mpv tile windows and control | Checked on a virtual X screen with mpv 0.37. Bookworm has mpv 0.35. Not run on a Pi. |
| When the device counts itself as adopted | Checked on a UDM Pro. No adoption loop. vviewport switches to "adopted" when the first `configure` arrives. After that it reconnects with `x-adopted: true` and no token, as the captures show. |
| Asking for Medium or Low streams (channel 1 or 2) | Medium checked on a UDM Pro. Low is not tested. If Protect refuses, vviewport falls back to channel 0. |
| Playing the RTSP address from `getStreamAlias` | Checked on a UDM Pro, also for a camera with RTSP turned off in Protect. An address worked for at least 6 minutes and was refused after 3.5 hours, so vviewport asks for a new one before every play. |
| One-tile layout with sound | **Known fault with mpv.** mpv follows the audio clock. One camera sent 30 s of video timestamps for 15 s of audio, so with sound on its picture falls behind for as long as it plays. Tiles without sound are fixed. The one-window mode for macOS does not wait for any clock, but it has not played sound from a real camera yet. |
| Layout 15 shape | **Guess** from a drawing in the spec. The other 15 are clear. |
| Motion cycling | **Guess** at the rule. A tile with "cycle on motion" moves to the camera that had motion, then stays at least 3 seconds. |
| Protect accepts a MAC that is not Ubiquiti's | Checked on a UDM Pro with a private Wi-Fi address. |
| Protect firmware updates | Ignored. Protect may keep showing an update for this device. Do not press it; nothing happens. |
| Different VLANs | Not supported for discovery. Keep the Pi on the same network as the console. `controller.announce_port` is an untested option copied from Keystone. |
