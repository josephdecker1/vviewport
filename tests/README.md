# Tests

`python3 -m pytest` runs everything that this computer can run. It skips the rest and says why.

| Test | What it needs |
|---|---|
| `test_stream.py` | A C compiler with the address sanitizer. It feeds made-up cameras, and 20,000 damaged ones, to `player/stream.h`. |
| `test_gstplayer.py`, `test_sound.py`, `test_mac_colors.py` | GStreamer with an H.264 encoder and its RTSP server. The last one also needs a Mac. |
| `test_piscreen.py` | Root on a Linux computer with the two virtual chips below. No Raspberry Pi. |
| All others | Only the Python packages of `.[test]`. |

## The virtual chips of a Raspberry Pi

`test_piscreen.py` plays real streams and reads the screen back pixel by pixel. For that the kernel needs:

1. **A display**: the module `vkms`, changed in three places. It has 16 overlay layers and a cursor layer, it scales pictures, and it
   refuses more line memory than a Pi 0 to 3 has. All three are as in the driver of the Pi (`vc4`).
2. **A decoder**: the unchanged driver of the Pi, `bcm2835-codec`, from the kernel of Raspberry Pi. Under it is a small module in the
   place of the firmware. It gives the H.264 to a Python program, which decodes it with GStreamer and gives the picture back.
   For the story `slow` it takes a fixed time for each picture, and has room for 300 pictures that wait.

Both are in `pi-chips/`, for Debian 13 with the kernel from trixie-backports (checked with kernel 7.3):

- On a Mac or Linux computer with [Lima](https://lima-vm.io): `tests/pi-chips/lima.sh`. The first run makes a VM called `vvp-pi`,
  installs the kernel, builds both drivers and runs `test_piscreen.py` in it. On an M1 that took 6 minutes after the Debian
  image was downloaded. Later runs copy this checkout into the VM and run the test again. Remove the VM with `limactl delete -f vvp-pi`.
- On a Debian 13 computer or VM of your own, as root: `pi-chips/setup.sh`, restart, `pi-chips/build.sh`, `pi-chips/load.sh`
  (again after each restart), then `python3 -m pytest tests/test_piscreen.py`.

The files in `pi-chips/` are GPL-2.0, because they build into the Linux kernel. The rest of this repository is Apache-2.0.

What this cannot show: how fast the real chips are, how many pictures wait in the real decoder, and how many decoders the
firmware gives. A real Pi Zero W played three cameras with the right colors on 2026-12-11. The README has its processor time,
memory and decoder delay. How many decoders the firmware gives is still unchecked.
