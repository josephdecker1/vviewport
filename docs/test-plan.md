# Test plan for your network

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

## If the video stays black

First check the camera in Protect. A tile whose stream does not play says "no video", and vviewport tries it
again every 30 seconds or so. If all tiles say it, look in `journalctl -u vviewport` for a missing decoder. RTSP does not need to be on: a camera with RTSP off played on a UDM Pro.

A tile that says "cannot be shown" gets video, but the display refused it. Usually all tiles together are too much.
`journalctl -u vviewport` shows the reason.

If some tiles play, the others say "no video", and the journal says "the decoder does not start", then the video chip has
no memory left. Set a larger `gpu_mem` in `/boot/firmware/config.txt` and restart the Pi.
