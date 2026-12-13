# vviewport

Put your UniFi Protect cameras on any TV with a Raspberry Pi.

vviewport makes a Raspberry Pi act like a UniFi Protect Viewport. Protect finds it on your network and lists it as a
Viewport, you press Adopt, and from then on you run it from Protect like the real one. Assign it a live view and your
cameras fill the screen. Change the view or the layout in Protect and the TV follows, no restart needed.

There's no browser on the TV and no Protect login stored on the Pi. vviewport talks to Protect the same way a real
Viewport does, so it uses the live views you already built. After a restart it reconnects on its own, without a new
adoption.

I built it to run on a Raspberry Pi Zero W. The Pi's own video chip decodes the camera streams and its display chip scales the
tiles, so the processor has very little to do. On my Zero W with three cameras, the player uses 7 % of the processor and
the board sits about 80 % idle. If you'd rather have your cameras on your desk, there's a Mac version that draws all of
them in one window.

## Where it stands

It works on my setup: a UDM Pro, a Pi Zero W and an M1 Mac, with H.264 cameras. That's one console, so I'd love to hear
how it does on yours - open an issue and tell me what you run. A Pi 3 on real hardware, other consoles and Protect
versions, and removing the device from Protect are not tested yet. [docs/status.md](docs/status.md) has the full list of
what is checked and what is still a guess.

On a Raspberry Pi Zero to 3 it plays H.264 only, up to nine tiles at once. Set H.265 cameras to H.264 in Protect.

## Get started

- [Install on a Raspberry Pi](docs/raspberry-pi.md), along with the limits of the Pi's chips
- [Run on a Mac](docs/mac.md), in one window
- [Test plan for your network](docs/test-plan.md), to check each step on your own setup

If adoption doesn't work for you, the [fallback mode](docs/fallback.md) shows a live view through a view-only Protect
user instead.

## More

- [How it works](docs/how-it-works.md), from discovery to video, and where the protocol facts come from
- [Security notes](docs/security-notes.md), and how to report a security problem in the [security policy](docs/SECURITY.md)
- [Development](docs/development.md), with the source files and how to run the tests
- [Contributing](docs/CONTRIBUTING.md), for reports from your setup and pull requests

## License

Apache License 2.0, see `LICENSE`. Three files of the test drivers in `tests/pi-chips/` are GPL-2.0, because they build
into or change Linux kernel drivers. `NOTICE` says which, and what came from where.

UniFi, UniFi Protect and Viewport are trademarks of Ubiquiti Inc. vviewport is not made or endorsed by Ubiquiti.
