#!/bin/sh
# Installs the virtual Viewport on Raspberry Pi OS Lite or Debian. Run from the project folder:
#   sudo sh deploy/install.sh        a Raspberry Pi Zero to 3 gets the version without a desktop, others get X and mpv
#   sudo sh deploy/install.sh x11    X and mpv, also on a Raspberry Pi Zero to 3
set -eu
[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }
HERE=$(cd "$(dirname "$0")/.." && pwd)
SCREEN=${1:-x11}
[ $# = 0 ] && grep -qsE "Raspberry Pi (Zero|[123] |Model|Compute Module [13])" /proc/device-tree/model && SCREEN=kms

apt-get update
if [ "$SCREEN" = kms ]; then
  # gcc builds player/vvplay.c. console-setup-linux has the letters for the names. GStreamer plays the sound, nothing else.
  apt-get install -y --no-install-recommends python3 python3-aiohttp python3-cryptography gcc libc6-dev console-setup-linux \
    python3-gi gir1.2-gstreamer-1.0 gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-libav gstreamer1.0-alsa
else
  apt-get install -y --no-install-recommends python3 python3-aiohttp python3-cryptography \
    mpv xserver-xorg xinit x11-xserver-utils
fi

id vviewport >/dev/null 2>&1 || \
  useradd --system --home-dir /var/lib/vviewport --shell /usr/sbin/nologin vviewport
for g in video render input audio tty; do
  getent group "$g" >/dev/null && usermod -aG "$g" vviewport
done
install -d -o vviewport -g vviewport -m 0700 /var/lib/vviewport
install -d -m 0755 /opt/vviewport /etc/vviewport
rm -rf /opt/vviewport/vviewport /opt/vviewport/deploy /opt/vviewport/player
cp -r "$HERE/vviewport" "$HERE/deploy" /opt/vviewport/
python3 -m compileall -q /opt/vviewport/vviewport  # the service user cannot write there
if [ "$SCREEN" = kms ]; then
  install -d -m 0755 /opt/vviewport/player
  gcc -O2 -o /opt/vviewport/player/vvplay "$HERE/player/vvplay.c"
  # The decoders work in the memory of the video chip. Its default, 64 or 76 MB, is not for many streams.
  BOOT=/boot/firmware/config.txt
  if [ -f $BOOT ] && ! grep -q '^ *gpu_mem' $BOOT; then printf '\n[all]\ngpu_mem=128\n' >> $BOOT; fi
fi
install -m 0755 "$HERE/deploy/vviewport" /usr/local/bin/vviewport
if [ ! -f /etc/vviewport/config.toml ]; then
  install -m 0644 "$HERE/deploy/config.example.toml" /etc/vviewport/config.toml
  [ "$SCREEN" = kms ] && sed -i 's/^backend = "mpv" /backend = "kms" /' /etc/vviewport/config.toml
fi

if [ "$SCREEN" = kms ]; then
  install -m 0644 "$HERE/deploy/vviewport-pi.service" /etc/systemd/system/vviewport.service
else
  chmod 0755 /opt/vviewport/deploy/xsession
  # Let the service user start X on tty1.
  [ -f /etc/X11/Xwrapper.config ] && cp -n /etc/X11/Xwrapper.config /etc/X11/Xwrapper.config.before-vviewport
  printf 'allowed_users=anybody\nneeds_root_rights=yes\n' > /etc/X11/Xwrapper.config
  install -m 0644 "$HERE/deploy/vviewport.service" /etc/systemd/system/vviewport.service
  systemctl disable getty@tty1.service 2>/dev/null || true
fi
systemctl daemon-reload
systemctl enable vviewport.service
echo
echo "Installed. Next:"
echo "  1. Edit /etc/vviewport/config.toml: set your console's address as host under [controller]"
grep -q "^backend = \"$([ "$SCREEN" = kms ] && echo kms || echo mpv)\"" /etc/vviewport/config.toml || \
  echo "     and under [display] set backend = \"$([ "$SCREEN" = kms ] && echo kms || echo mpv)\" (your old config has another one)"
if [ "$SCREEN" = kms ]; then echo "  2. sudo reboot     (the memory for the video chip, gpu_mem, changes only at the start)"
else echo "  2. sudo systemctl start vviewport"; fi
echo "  3. journalctl -u vviewport -f"
