# Security notes

- Before adoption, anyone on the network can call the Pi's port 8080 with the default logins and
  adopt it. That is how a real Viewport works too. Set `[controller] host` to stop it.
- After adoption, Protect sets a new password, which is stored hashed.
- vviewport trusts Protect's certificate on first connect and then requires the same one. If you
  replace the console, run `sudo -u vviewport vviewport forget-pin` and restart.
- "Reboot" and "factory reset" from Protect restart the service. They do not reboot the Pi.
