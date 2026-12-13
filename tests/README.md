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

Both are in `tests/pi-chips/`, for Debian 13 with kernel 7.3.4 from trixie-backports. trixie-backports keeps only its newest
kernel, so `setup.sh` takes 7.3.4 from snapshot.debian.org, and `build.sh` takes the driver sources from one commit of the
Raspberry Pi kernel for 7.3. Both stop with a message on any other kernel.

- On a Mac or Linux computer with [Lima](https://lima-vm.io): `tests/pi-chips/lima.sh`. The first run makes a VM called
  `vvp-pi`, installs the kernel, builds both drivers and runs `test_piscreen.py` in it. On an M1 that took 6 minutes after
  the Debian image was downloaded. Later runs copy this checkout into the VM, build and load the drivers again if their
  files changed, and run the test. Remove the VM with `limactl delete -f vvp-pi`.
- On a Debian 13 VM of your own, as root: `tests/pi-chips/setup.sh`, restart, `tests/pi-chips/build.sh`,
  `tests/pi-chips/load.sh` (again after each restart and each build), then `python3 -m pytest tests/test_piscreen.py`.
  Use a VM with no display device of its own, as Lima makes. Elsewhere `vvplay` takes the real display instead of the
  virtual one, and `load.sh` stops. Secure Boot also refuses the drivers, because they are not signed.

`tests/pi-chips/codec/fakefw.c`, `codec/fake_bus.h` and `vkms-like-vc4.py` are GPL-2.0, because they build into or change Linux kernel
drivers. The rest of this repository is Apache-2.0. See `NOTICE`.

What this cannot show: how fast the real chips are, how many pictures wait in the real decoder, and how many decoders the
firmware gives. A real Pi Zero W played three cameras with the right colors on 2026-12-11. docs/raspberry-pi.md has its processor time,
memory and decoder delay. How many decoders the firmware gives is still unchecked.
