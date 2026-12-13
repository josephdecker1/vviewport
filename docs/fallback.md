# Fallback: show a live view without adoption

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
