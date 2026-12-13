#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# Print one checksum of the files that go into the built drivers, with the kernel they are built for.
set -euo pipefail
D=$(cd "$(dirname "$0")" && pwd)
cat "$D/build.sh" "$D/vkms-like-vc4.py" "$D/codec/fakefw.c" "$D/codec/fake_bus.h" "$D/decode.py" "$D/load.sh" | sha256sum | cut -d" " -f1
uname -r
