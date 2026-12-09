#!/bin/sh
# Installs the virtual Viewport on Raspberry Pi OS Lite (Bookworm) or Debian 12.
# Run from the project folder: sudo sh deploy/install.sh
set -eu
[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }
HERE=$(cd "$(dirname "$0")/.." && pwd)

apt-get update
apt-get install -y --no-install-recommends \
  python3 python3-aiohttp python3-cryptography \
  mpv xserver-xorg xinit x11-xserver-utils

id vviewport >/dev/null 2>&1 || \
  useradd --system --home-dir /var/lib/vviewport --shell /usr/sbin/nologin vviewport
for g in video render input audio tty; do
  getent group "$g" >/dev/null && usermod -aG "$g" vviewport
done
install -d -o vviewport -g vviewport -m 0700 /var/lib/vviewport
install -d -m 0755 /opt/vviewport /etc/vviewport
rm -rf /opt/vviewport/vviewport /opt/vviewport/deploy
cp -r "$HERE/vviewport" "$HERE/deploy" /opt/vviewport/
chmod 0755 /opt/vviewport/deploy/xsession
install -m 0755 "$HERE/deploy/vviewport" /usr/local/bin/vviewport
[ -f /etc/vviewport/config.toml ] || install -m 0644 "$HERE/deploy/config.example.toml" /etc/vviewport/config.toml

# Let the service user start X on tty1.
[ -f /etc/X11/Xwrapper.config ] && cp -n /etc/X11/Xwrapper.config /etc/X11/Xwrapper.config.before-vviewport
printf 'allowed_users=anybody\nneeds_root_rights=yes\n' > /etc/X11/Xwrapper.config

install -m 0644 "$HERE/deploy/vviewport.service" /etc/systemd/system/vviewport.service
systemctl daemon-reload
systemctl disable getty@tty1.service 2>/dev/null || true
systemctl enable vviewport.service
echo
echo "Installed. Next:"
echo "  1. Edit /etc/vviewport/config.toml (Pi 3: set hwdec = \"v4l2m2m-copy\")"
echo "  2. sudo systemctl start vviewport"
echo "  3. journalctl -u vviewport -f"
