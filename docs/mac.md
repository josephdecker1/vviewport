# Run on a Mac, in one window

One process draws every tile in one window that you can move and resize. It needs no Homebrew packages.

```sh
uv venv && uv pip install -e ".[mac]"
cp deploy/config.mac.toml my-config.toml     # fill in the three marked values
.venv/bin/vviewport -c my-config.toml run
```

The first start takes 2 to 3 minutes before the window opens, because macOS checks every new GStreamer file.
Later starts take seconds. The display stays on while you can see the window. Cover or hide the window, and the
Mac sleeps as usual. Close the window to stop. Protect then shows the Viewport as offline.
