#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# As root on Debian 13 (trixie): the kernel from trixie-backports and the packages that test_piscreen.py needs.
# Restart the computer after it, so that the new kernel runs. Then build.sh.
set -euo pipefail
. /etc/os-release
[ "$VERSION_CODENAME" = trixie ] || { echo "this is for Debian 13 (trixie), not $PRETTY_NAME" >&2; exit 1; }
echo "deb http://deb.debian.org/debian trixie-backports main" > /etc/apt/sources.list.d/trixie-backports.list
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
A=$(dpkg --print-architecture)
apt-get install -y -qq -t trixie-backports "linux-image-$A" "linux-headers-$A"
apt-get install -y -qq --no-install-recommends build-essential curl console-setup-linux python3 python3-aiohttp python3-cryptography \
  python3-gi python3-pytest python3-pytest-asyncio gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 \
  gir1.2-gst-rtsp-server-1.0 gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
  gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly gstreamer1.0-libav
# Debian's cloud images start a "cloud" kernel, which has no display and no video drivers, and the line above updates it
# too. Remove every cloud kernel except the running one, so that the full kernel starts after the restart.
C=$(dpkg-query -W -f '${db:Status-Abbrev} ${Package}\n' 'linux-image-*cloud*' 2>/dev/null |
    awk -v run="linux-image-$(uname -r)" '/^ii/ && $2 != run {print $2}')
[ -z "$C" ] || apt-get purge -y -qq $C
N=$(ls /boot/vmlinuz-* | grep -v cloud | sort -V | tail -1)
[ "$(ls /boot/vmlinuz-* | sort -V | tail -1)" = "$N" ] || { echo "a cloud kernel would still start first" >&2; exit 1; }
case $N in
  */vmlinuz-7.3.*) ;;
  *) echo "trixie-backports now has $N. The drivers are checked with kernel 7.3 only, so build.sh will stop." >&2; exit 1 ;;
esac
echo "Installed kernel: $N. Restart, then run build.sh."
