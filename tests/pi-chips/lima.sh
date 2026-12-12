#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# On a Mac (or Linux) with Lima: run test_piscreen.py on the virtual chips, in a Debian 13 VM. Usage: lima.sh [pytest arguments]
# The first run makes the VM $VM (default vvp-pi), installs the kernel, restarts the VM and builds the drivers.
# Each run copies this checkout (the files git knows and new files it does not ignore) to /opt/vvp in the VM, and builds and
# loads the drivers again when their files changed. Remove the VM afterwards with: limactl delete -f vvp-pi
set -euo pipefail
D=$(cd "$(dirname "$0")" && pwd); REPO=$(cd "$D/../.." && pwd); VM=${VM:-vvp-pi}
in_vm() { limactl shell --workdir /tmp "$VM" -- "$@"; }
MAC=(); tar --version | grep -q bsdtar && MAC=(--no-mac-metadata --no-xattrs)
copy() {
  git -C "$REPO" ls-files -co --exclude-standard -z |
    COPYFILE_DISABLE=1 tar -C "$REPO" ${MAC[@]+"${MAC[@]}"} --null -T - -cf - |
    in_vm sudo sh -c 'rm -rf /opt/vvp.new && mkdir /opt/vvp.new && tar -C /opt/vvp.new -xf - && rm -rf /opt/vvp && mv /opt/vvp.new /opt/vvp'
}

if ! limactl list -q | grep -qx "$VM"; then
  limactl create -y --name "$VM" --cpus 4 --memory 3 --mount-none template:debian-13
fi
[ "$(limactl list --format '{{.Status}}' "$VM")" = Running ] || limactl start "$VM"
copy
if ! in_vm test -x /usr/bin/gst-launch-1.0; then
  in_vm sudo bash /opt/vvp/tests/pi-chips/setup.sh
  limactl stop "$VM"; limactl start "$VM"
fi
if ! in_vm sudo sh -c 'bash /opt/vvp/tests/pi-chips/sources.sh | cmp -s - /opt/pi/built-from'; then
  in_vm sudo bash /opt/vvp/tests/pi-chips/build.sh
  in_vm sudo bash /opt/vvp/tests/pi-chips/load.sh
fi
in_vm sh -c 'test -d /sys/module/vkms && test -d /sys/module/bcm2835_codec' || in_vm sudo bash /opt/vvp/tests/pi-chips/load.sh
in_vm sudo sh -c 'cd /opt/vvp && exec python3 -m pytest -v -p no:cacheprovider tests/test_piscreen.py "$@"' sh "$@"
