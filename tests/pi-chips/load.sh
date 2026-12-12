#!/bin/bash
# SPDX-License-Identifier: GPL-2.0
# As root, after build.sh: load the virtual chips and start decode.py. Again after each restart of the computer.
# Usage: load.sh [parameters of bcm2835-codec, see codec/fakefw.c]. DECODE=0: no real decoding.
set -euo pipefail
D=$(cd "$(dirname "$0")" && pwd); PI=${PI:-/opt/pi}; cd "$PI/drivers"
if [ -f "$PI/decode.pid" ]; then kill "$(cat "$PI/decode.pid")" 2>/dev/null || true; rm -f "$PI/decode.pid"; sleep 0.3; fi
rmmod bcm2835-codec vkms 2>/dev/null || true
modprobe -a drm_client_lib drm_kms_helper drm_shmem_helper v4l2-mem2mem videobuf2-dma-contig 2>/dev/null || true
insmod gpu/drm/vkms/vkms.ko enable_overlay=1 enable_writeback=1 enable_cursor=1
insmod staging/vc04_services/bcm2835-codec/bcm2835-codec.ko "$@"
if [ "${DECODE:-1}" != 0 ]; then
  setsid python3 "$D/decode.py" > "$PI/decode.log" 2>&1 < /dev/null &
  echo $! > "$PI/decode.pid"; sleep 1.5; cat "$PI/decode.log"
fi
ls /dev/dri /dev/video*
