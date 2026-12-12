# vviewport: a virtual UniFi Protect Viewport

vviewport makes a Raspberry Pi (or any small Linux box with a screen) act like a UniFi Protect
Viewport (UP-Viewport). Protect finds it, you press Adopt, and it shows the live view you assign
to it in Protect on the attached screen.

**Status: works against one real Protect console.** On 2026-12-09 a UDM Pro (UniFi OS 6.0.19)
adopted vviewport running on an M1 Mac. Three H.264 cameras played without sound, within 1 second of real
time after 4.5 minutes. After a restart it reconnected without a new adoption. Another live view showed up without
a restart. On 2026-12-11 a Raspberry Pi Zero W ran it against the same console: adopted, three cameras at full rate,
with the right colors. Not tested yet: removal, cycling by time or motion, the one-tile layout with sound, a dropped
connection, H.265 from a real camera, a Raspberry Pi 3, and any other console or Protect version.
The test plan is below.

If adoption does not work, there is a fallback mode (`mode = "api"`) that does not need adoption.
It logs in with a local Protect user and shows one live view.

## How it works

A real Viewport is an Android box. Protect talks to it in four ways. vviewport does all four.

| Step | Real Viewport | vviewport |
|---|---|---|
| 1. Discovery | Answers Protect's UDP 10001 query with a list of fields (MAC, IP, firmware, model "UP Viewport", system ID 0xe980, and more) | Sends the same answer. The bytes match two answers captured from a real Viewport, field for field. |
| 2. Adoption | Runs HTTPS on port 8080. Protect calls `POST /api/adopt` with a token and its own address. | Same endpoint, same default logins (`ubnt`/`ubnt` and `ui`/`ui`), same "Success" answer. |
| 3. Control | Opens a WebSocket to Protect on port 7442 (protocol "ucp4"). Protect sends the live view (`configure`). | Same connection, same headers and binary message format. Answers `getInfo`, `networkStatus`, `changeUserPassword`, `configure`, `enableUpdatesChannel`, and asks `getConsoleInfo`. |
| 4. Video | Asks `getStreamAlias` for each camera, then pulls the stream from Protect. | Asks the same, then plays the RTSP address Protect gives back (`rtsp://console:7447/...`). |

A second WebSocket (protocol "updates") carries camera changes, such as motion. vviewport uses
it to switch tiles that cycle on motion.

The 16 layouts are the fixed Viewport layouts. Slot 1 of the live view goes into tile 1, and so on.
There are three ways to show them (`[display] backend`):

| Backend | For | How |
|---|---|---|
| `kms` | Raspberry Pi Zero to 3 | No desktop. A small C program, `vvplay`, has the screen and plays all cameras. The Pi's video chip decodes, and its display chip scales the pictures and puts them on the screen. No picture is copied. Python talks to Protect and tells `vvplay` what to show. |
| `window` | macOS | One process and one window. |
| `mpv` | Other Linux computers | An X server with one mpv window per tile. |

### Where the protocol facts come from

- [Silvenga/unifi-viewport-sdk](https://github.com/Silvenga/unifi-viewport-sdk): a written spec
  made from network captures between a real Viewport (firmware 1.4.33) and a UNVR (Protect
  7.1.83), plus the decompiled Viewport app. Their own emulator only covers discovery and
  `/api/adopt`. Nobody had built the control channel or video part before.
- [seeARMS/keystone](https://github.com/seeARMS/keystone): a working emulator of a different
  Protect device (AI Key) that uses the same message format against Protect 7.3 and 7.4. I used
  its connection approach.
- [hjdhjd/unifi-protect](https://github.com/hjdhjd/unifi-protect): the Protect API used by the
  fallback mode.

## What is checked and what is a guess

| Item | Status |
|---|---|
| Discovery answer | Checked. Byte-exact against two frames captured from a real Viewport (before and after adoption). |
| Adoption API and logins | From the spec. Checked against the fake Protect. |
| Control channel headers and messages | From the spec. Checked against the fake Protect. |
| The X and mpv version runs on Raspberry Pi OS Bookworm's own packages | Checked with the same versions (Python 3.11, aiohttp 3.8.4, cryptography 38) on x86. Not run on a Pi. |
| The Pi's screen (`kms`) | Checked on a virtual display and a virtual decoder, by reading the screen back pixel by pixel: nine tiles with names, the place and the size of each picture, the colors of seven kinds of cameras, an offline camera, a lost connection, 60 live view changes, and a display without room for all tiles. The decoder's driver was the real one of the Pi. See `tests/README.md`. On a real Pi Zero W on 2026-12-11: adopted, three cameras played with the right colors, with the processor time, memory and decoder delay under "Limits". Unchecked: how many cameras the real chips can do at once, and the sound through HDMI. |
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

## Limits of a Raspberry Pi Zero to 3

- The hardware decoder does H.264 only, up to 1920x1088, about one 1080p30 stream in total.
  It has no H.265 decoder. Set H.265 cameras to H.264 in Protect, or they stay blank
  (`h265 = "skip"`).
- vviewport adds up the size times frame rate of every tile (the "decode budget", default
  1920x1080x30). Tiles over budget drop to a lower stream, then go blank. With 640x360 30 fps
  Low streams, about 9 tiles fit. A 16-tile layout shows 9 and leaves 7 blank.
- With `kms` the display chip has limits too: nine tiles, and about 6,100 pixels in one line of all source pictures together
  (from the source of the Linux driver, not tried on a Pi). That is nine streams of 640 pixels. vviewport takes smaller streams
  when they do not fit, then leaves tiles blank. So a higher `decode_budget` does not give you more than nine.
- With `kms` and `quality = "auto"`, room that is left in the decoder goes to sharper pictures: a small tile gets its
  camera's next larger stream, the cheapest step first. The small streams of UniFi cameras carry little data (0.2 Mbit/s for
  the 480x360 of a G4 Doorbell Pro, against 1.2 Mbit/s for its 960x720), so the larger stream shrunk into the tile looks
  sharper. This fills the decoder to 90 % of `decode_budget` at most: a Pi Zero W kept every camera at full rate at 89 % by
  this count, which was 83 % in fact, because one camera sends 15 pictures a second where Protect lists 30. Nobody has
  measured more. The display chip must read the larger picture at every refresh, and the Linux driver
  refuses a screen that needs more than 1.5 GiB a second, so vviewport counts that too, the way the driver does.
  `sharpen = false` turns it off.
- An offline camera keeps its tile and takes no room from the others. When its stream starts again, or Protect says on its
  updates channel that it is back, all tiles get their streams again, and a sharper tile can go back to its small stream.
  Nobody has seen that message from a real console yet.
- Memory with `kms`, measured on a real Pi Zero W with three cameras: 27.6 MB for the Python process and 0.6 MB for `vvplay`.
  The pictures come on top, in memory that the chips share: 22.2 MB for one camera of 960x720 and two of 640x360. The decoder
  firmware asks for 10 pictures of each stream. `mpv` and X took 422 MB for five tiles.
- A view of one camera with sound starts one more process. It takes 42 to 50 MB while the sound plays (64-bit Linux).
- The video chip keeps 128 MB for itself (`gpu_mem=128`). The default is 64 MB on a Pi Zero and 76 MB on a Pi 3, and several
  streams at once need more than one stream does. Nobody has measured the smallest value that works. If you try it, tell me.
- Processor time with `kms`: about 8 % of a Pi Zero for four streams of 1280x720 at 30 fps. That is the processor only. Four such
  streams are 1.8 times what the decoder chip is made for, so with the default `decode_budget` vviewport takes smaller streams.
  The 8 % are an estimate from an emulated Pi Zero with a model of its caches, and with stand-ins for the chips.
  On a real Pi Zero W with three cameras (960x720 and 640x360 at 30 fps, 640x360 at 15 fps), `vvplay` took 7 % of the processor
  and Python 1 %. With the drivers and the Wi-Fi the board was 80 % idle, at 47 °C. Nine streams of 640x360 played on the
  emulated Pi Zero. With the test server on the same processor they took about 31 %.
- With `kms`, each picture waits 0.3 seconds after the camera made it, and then goes to the decoder. Wi-Fi stands still now and
  then: on a Pi Zero W mostly for 0.1 to 0.24 seconds, several times in 10 seconds, and once for 0.37 seconds. The wait keeps
  the video at its pace through the short ones. A longer stall still shows, 0.3 seconds shorter. The Mac window waits 0.1 seconds
  for the same reason. The wait counts on the clock of the camera: one that runs much too slow or too fast loses part of it.
- Some cameras do not say in their parameter sets how many pictures may come out of order. The decoder of the Pi then holds back
  as many as the H.264 level allows, up to 16, and gives them out in a burst at each key picture. On a Pi Zero W this made two of
  three cameras wait 0.27 and 1.05 seconds, and stand still that long every few seconds. `vvplay` adds the line that says none
  come out of order, as the WebRTC library does (`sps_vui_rewriter.cc`). A camera that then sends B pictures starts again once,
  with its sets as they are. After the change the decoder took 5 to 10 ms for each camera. Such a camera plays, but less
  smoothly: its pictures go to the decoder in groups. And the tile keeps the sets as they are for the cameras that follow on it,
  until the view changes. No camera that we measured sends B pictures.
- When the decoder is slower than the cameras, a tile with `kms` does not fall behind more and more. A second behind, it leaves out
  what waits and goes on with the next key picture. UniFi cameras send one every 2 to 4 seconds, so the picture can stand still that
  long. The journal then says "stays live only with gaps". A lower `decode_budget` helps. The same line can come after the
  network stood still for some seconds. This is tested with a stand-in for the decoder, not with the real one.
- The other numbers are estimates. The test plan has you check them.

With the `mpv` backend on a Pi 4, Pi 5 or an x86 mini PC, set `max_stream_pixels = 0`, `h265 = "hardware"`, a larger
`decode_budget`, and the right `hwdec` (see the example config). The `kms` backend decodes H.264 in hardware only.

## Run on a Mac, in one window

One process draws every tile in one window that you can move and resize. It needs no Homebrew packages.

```sh
uv venv && uv pip install -e ".[mac]"
cp deploy/config.mac.toml my-config.toml     # fill in the three marked values
.venv/bin/vviewport -c my-config.toml run
```

The first start takes 2 to 3 minutes before the window opens, because macOS checks every new GStreamer file.
Later starts take seconds. The display stays on while you can see the window. Cover or hide the window, and the
Mac sleeps as usual. Close the window to stop. Protect then shows the Viewport as offline.

## Install on a Raspberry Pi

1. Flash **Raspberry Pi OS Lite, Trixie or newer** with Raspberry Pi Imager: 64-bit for a Pi 3, 32-bit for a Pi Zero W.
   Turn on SSH in the Imager settings. For a Pi Zero W, set the name and the password of your 2.4 GHz Wi-Fi there too.
2. Connect a Pi 3 by **Ethernet**. The Pi must be on the same network (VLAN) as your Protect console. Connect the
   screen by HDMI before power-on.
3. Copy this folder to the Pi and install:
   ```sh
   scp -r virtual-viewport pi@<pi-ip>:
   ssh pi@<pi-ip>
   cd virtual-viewport
   sudo sh deploy/install.sh
   ```
   The script installs Python, a C compiler and GStreamer (for sound) from the Pi OS repositories, adds a `vviewport`
   system user, copies the code to `/opt/vviewport`, builds `vvplay` there, and enables the service. On other computers, or with
   `sudo sh deploy/install.sh x11`, it installs X and mpv instead. Then it also writes `/etc/X11/Xwrapper.config`
   (so the service user can start X; a copy of any old file is kept) and turns off the login prompt on the screen.
4. Edit `/etc/vviewport/config.toml`. Set `[controller] host` to your console's IP, so that only
   your console can adopt the Pi.
5. `sudo reboot`, then watch `journalctl -u vviewport -f`. The Pi must start again because the script sets `gpu_mem=128` in
   `/boot/firmware/config.txt`, if there is no `gpu_mem` yet. That is the memory of the video chip, where the decoders work.
   With X and mpv, `sudo systemctl start vviewport` is enough.

## Test plan for your network

Run these in order and stop at the first step that fails. Send me the output it asks for.

1. **Service starts.** `journalctl -u vviewport -b` shows "Discovery listening on UDP 10001",
   "Management API listening", and "Not adopted yet". The screen goes black.
2. **Discovery.** From any Linux or Mac machine on the same network, with this folder:
   `python3 -m vviewport probe` (needs Python 3.11 or later; or run `vviewport probe` on the Pi itself). The Pi shows up with platform
   "UP Viewport" and `is_default 00000001`. Your real UniFi devices may also answer.
3. **Protect sees it.** In Protect, open UniFi Devices. A "UP Viewport" with the Pi's MAC should
   show as ready to adopt within a minute. If it does not, send me `vviewport status` and the
   journal.
4. **Adopt.** Press Adopt. The journal should show, in order: "Adoption request from
   <console>", "Connecting to wss://<console>:7442/", "Connected to Protect", "Adopted by
   <console name>", "Live view: layout N". Protect should show the device as online.
   If it hangs at "Adopting" or loops, send me the last 200 lines:
   `journalctl -u vviewport -b --no-pager | tail -200`.
5. **Live view.** In Protect, assign a live view to the Viewport. The screen shows the tiles and
   camera names within a few seconds. The journal lists each tile and the stream it picked.
6. **Changes.** Change the assigned live view, then the layout. The screen should follow without a
   restart. Put two cameras in one slot with "cycle by time" and check they rotate.
7. **Restart.** `sudo systemctl restart vviewport`. The Pi should reconnect by itself, without a new
   adoption, and show the same live view.
8. **Pi 3 load.** Open a 4-tile and a 9-tile live view. Run `vcgencmd measure_temp` and `top`.
   Tell me if video stutters or freezes, and the layout and camera models. Hold a clock in front of a camera: the screen should
   be less than 2 seconds behind. It can be 6 when the journal says "stays live only with gaps".
9. **Remove.** In Protect, remove the device. Then
   `sudo systemctl stop vviewport && sudo -u vviewport vviewport reset && sudo systemctl start vviewport`.
   It should show as ready to adopt again.

The journal shows your console's name and IP. It does not show passwords or the adoption token.

### If the video stays black

First check the camera in Protect. A tile whose stream does not play says "no video", and vviewport tries it
again every 30 seconds or so. If all tiles say it, look in `journalctl -u vviewport` for a missing decoder. RTSP does not need to be on: a camera with RTSP off played on a UDM Pro.

A tile that says "cannot be shown" gets video, but the display refused it. Usually all tiles together are too much.
`journalctl -u vviewport` shows the reason.

If some tiles play, the others say "no video", and the journal says "the decoder does not start", then the video chip has
no memory left. Set a larger `gpu_mem` in `/boot/firmware/config.txt` and restart the Pi.

## Fallback: show a live view without adoption

Use this if adoption fails and you want a working screen now.

1. In Protect (UniFi OS), add a local user with view-only access to Protect. Do not turn on
   two-factor sign-in for this user.
2. Turn on RTSP for the Medium and Low streams of each camera in the live view.
3. Put the password in a file: `sudo sh -c 'printf "%s" "PASSWORD" > /etc/vviewport/password'`,
   then `sudo chown vviewport /etc/vviewport/password && sudo chmod 600 /etc/vviewport/password`.
4. In `/etc/vviewport/config.toml` set `mode = "api"` and fill in `[api]` (`host`, `username`,
   `password_file`, and `liveview` if you do not want that user's default view).
5. `sudo systemctl restart vviewport`. It checks for live view changes every 60 seconds.

Protect does not list the Pi as a Viewport in this mode, and you change the live view by editing
it in Protect, not by assigning it to the device.

## Security notes

- Before adoption, anyone on the network can call the Pi's port 8080 with the default logins and
  adopt it. That is how a real Viewport works too. Set `[controller] host` to stop it.
- After adoption, Protect sets a new password, which is stored hashed.
- vviewport trusts Protect's certificate on first connect and then requires the same one. If you
  replace the console, run `sudo -u vviewport vviewport forget-pin` and restart.
- "Reboot" and "factory reset" from Protect restart the service. They do not reboot the Pi.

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

Run the tests with `python3 -m pytest` after `uv pip install -e ".[test]"`. With `.[mac,test]` the tests also play
real video from a small RTSP server on your machine. On a Mac three tests also use the real
window, almost invisible and with no Dock icon, so keep the screen on. `tests/README.md` says what each test needs.

## License

Apache License 2.0, see `LICENSE`. Three files of the test drivers in `tests/pi-chips/` are GPL-2.0, because they
build into or change Linux kernel drivers. See `NOTICE` for which, and for what came from where.
