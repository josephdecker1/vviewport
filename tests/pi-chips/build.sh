#!/bin/bash
# SPDX-License-Identifier: GPL-2.0
# As root on the Linux computer of setup.sh: build the two virtual chips of a Raspberry Pi 0 to 3 into $PI (default /opt/pi).
# vkms = the kernel's virtual display, changed by vkms-like-vc4.py to behave like the Pi's display chip (vc4).
# bcm2835-codec = the Pi's own decoder driver, unchanged, with codec/fakefw.c in the place of the firmware.
# The driver sources come from github.com/raspberrypi/linux, branch rpi-<major>.<minor>.y of the running kernel.
# Checked with kernel 7.3. On another kernel vkms-like-vc4.py stops if the code it changes looks different.
set -euo pipefail
D=$(cd "$(dirname "$0")" && pwd); PI=${PI:-/opt/pi}
K=/lib/modules/$(uname -r)/build; V=$(uname -r | grep -oE '^[0-9]+\.[0-9]+')
[ -d "$K" ] || { echo "no headers for kernel $(uname -r) in $K: run setup.sh and restart" >&2; exit 1; }
R=https://raw.githubusercontent.com/raspberrypi/linux/rpi-$V.y; S=$PI/src/rpi-$V.y
get() { [ -s "$S/$1" ] || curl -sfL -m 60 --create-dirs -o "$S/$1" "$R/$1" || { echo "cannot get $R/$1" >&2; exit 1; }; }
for f in Makefile composer.c composer.h plane.c formats.c formats.h drv.c drv.h output.c config.c config.h crtc.c \
         writeback.c connector.c connector.h configfs.c configfs.h colorop.c luts.c luts.h; do
  case $f in Makefile) get drivers/gpu/drm/vkms/$f ;; *) get drivers/gpu/drm/vkms/vkms_$f ;; esac
done
get drivers/staging/vc04_services/bcm2835-codec/bcm2835-v4l2-codec.c
for f in common encodings msg-common msg-format msg-port msg parameters vchiq; do
  get drivers/platform/raspberrypi/vchiq-mmal/mmal-$f.h
done

B=$PI/drivers; rm -rf "$B"; mkdir -p "$B"; cp -R "$S/drivers/." "$B/"
python3 "$D/vkms-like-vc4.py" "$B/gpu/drm/vkms"
sed -i '/tests/d' "$B/gpu/drm/vkms/Makefile"
C=$B/staging/vc04_services/bcm2835-codec
cp "$D"/codec/* "$C/"
sed -i 's,<linux/raspberrypi/vchiq_bus.h>,"fake_bus.h",' "$C/bcm2835-v4l2-codec.c"
printf 'obj-m := bcm2835-codec.o\nbcm2835-codec-y := bcm2835-v4l2-codec.o fakefw.o\n' > "$C/Makefile"
for m in gpu/drm/vkms staging/vc04_services/bcm2835-codec; do
  make -s -C "$K" M="$B/$m" CONFIG_DRM_VKMS=m modules
done
ls -la "$B/gpu/drm/vkms/vkms.ko" "$C/bcm2835-codec.ko"
echo "Built for kernel $(uname -r). Next: load.sh"
