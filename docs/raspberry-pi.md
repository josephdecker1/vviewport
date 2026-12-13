# Raspberry Pi

## Install on a Raspberry Pi

1. Flash **Raspberry Pi OS Lite, Trixie or newer** with Raspberry Pi Imager: 64-bit for a Pi 3, 32-bit for a Pi Zero W.
   Turn on SSH in the Imager settings. For a Pi Zero W, set the name and the password of your 2.4 GHz Wi-Fi there too.
2. Connect a Pi 3 by **Ethernet**. The Pi must be on the same network (VLAN) as your Protect console. Connect the
   screen by HDMI before power-on.
3. Get the code on your computer, copy it to the Pi and install:
   ```sh
   git clone https://github.com/josephdecker1/vviewport.git
   scp -r vviewport pi@<pi-ip>:
   ssh pi@<pi-ip>
   cd vviewport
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
- The other numbers are estimates. The [test plan](test-plan.md) has you check them.

With the `mpv` backend on a Pi 4, Pi 5 or an x86 mini PC, set `max_stream_pixels = 0`, `h265 = "hardware"`, a larger
`decode_budget`, and the right `hwdec` (see `deploy/config.example.toml`). The `kms` backend decodes H.264 in hardware only.
