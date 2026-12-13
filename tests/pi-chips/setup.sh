#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# As root on Debian 13 (trixie): kernel 7.3.4 from trixie-backports and the packages that test_piscreen.py needs.
# Restart the computer after it, so that the new kernel runs. Then build.sh.
# trixie-backports keeps only its newest kernel, so the kernel comes from snapshot.debian.org on 2026-12-11, where 7.3.4 stays.
set -euo pipefail
. /etc/os-release
[ "$VERSION_CODENAME" = trixie ] || { echo "this is for Debian 13 (trixie), not $PRETTY_NAME" >&2; exit 1; }
KV=7.3.4+deb13
echo "deb [check-valid-until=no] https://snapshot.debian.org/archive/debian/20261211T000000Z trixie-backports main" \
  > /etc/apt/sources.list.d/trixie-backports-snapshot.list
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
A=$(dpkg --print-architecture)
apt-get install -y -qq -t trixie-backports "linux-image-$KV-$A" "linux-headers-$KV-$A"
apt-get install -y -qq --no-install-recommends build-essential curl console-setup-linux python3 python3-aiohttp python3-cryptography \
  python3-gi python3-pytest python3-pytest-asyncio gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 \
  gir1.2-gst-rtsp-server-1.0 gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
  gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly gstreamer1.0-libav
# Debian's cloud images start a "cloud" kernel, which has no display and no video drivers, and a backports kernel can update
# it too. Remove every cloud kernel except the running one, so that the full kernel starts after the restart.
C=$(dpkg-query -W -f '${db:Status-Abbrev} ${Package}\n' 'linux-image-*cloud*' 2>/dev/null |
    awk -v run="linux-image-$(uname -r)" '/^ii/ && $2 != run {print $2}')
[ -z "$C" ] || apt-get purge -y -qq $C
N=$(ls /boot/vmlinuz-* | sort -V | tail -1)
[ "$N" = "/boot/vmlinuz-$KV-$A" ] || { echo "$N would start first, not $KV-$A" >&2; exit 1; }
echo "Installed kernel: $N. Restart, then run build.sh."
