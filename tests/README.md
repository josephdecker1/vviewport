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

The scripts that build both for a Debian kernel are not in this repository. They are in a private folder, in
`scripts/oneoff/2026-12-10-vvp-vvplay`.

What this cannot show: how fast the real chips are, how many pictures wait in the real decoder, how many decoders the firmware
gives, and the colors on a real screen. A real Pi Zero W played three cameras on 2026-12-11. The README has its processor time,
memory and decoder delay. How many decoders the firmware gives, and the colors on a real screen, are still unchecked.
