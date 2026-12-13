#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# As root, after build.sh: load the virtual chips and start decode.py. Again after each restart of the computer, and after
# each build. Usage: load.sh [parameters of bcm2835-codec, see codec/fakefw.c]. DECODE=0: no real decoding.
set -euo pipefail
D=$(cd "$(dirname "$0")" && pwd); PI=${PI:-/opt/pi}; cd "$PI/drivers"
P=/run/vvp-decode.pid   # /run is empty after a restart, so an old number never stops another program
if [ -f "$P" ]; then
  pid=$(cat "$P"); grep -q decode.py "/proc/$pid/cmdline" 2>/dev/null && kill "$pid" && sleep 0.3; rm -f "$P"
fi
rmmod bcm2835-codec vkms 2>/dev/null || true
for m in bcm2835_codec vkms; do
  [ ! -d /sys/module/$m ] || { echo "$m is still loaded: a program still uses it (lsof /dev/fakefw /dev/dri/* /dev/video*)" >&2; exit 1; }
done
modprobe -a drm_client_lib drm_kms_helper drm_shmem_helper v4l2-mem2mem videobuf2-dma-contig 2>/dev/null || true
insmod gpu/drm/vkms/vkms.ko enable_overlay=1 enable_writeback=1 enable_cursor=1
[ -e /sys/class/drm/card0-Writeback-1 ] || {   # vvplay takes the first display, and the test reads back vkms only
  echo "card0 is not the virtual display: use a VM with no display device of its own (ls /sys/class/drm)" >&2; exit 1; }
insmod staging/vc04_services/bcm2835-codec/bcm2835-codec.ko "$@"
if [ "${DECODE:-1}" != 0 ]; then
  setsid python3 "$D/decode.py" > "$PI/decode.log" 2>&1 < /dev/null &
  echo $! > "$P"; sleep 1.5; cat "$PI/decode.log"
fi
ls /dev/dri /dev/video*
