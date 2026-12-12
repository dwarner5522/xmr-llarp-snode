#!/usr/bin/env bash
# Build llarpd with the XMR-LLARP patches: the snode-ledger whitelist (M6) and access
# lease checks (G3).
#
# It never touches your llarp checkout: it clones it (read-only) into ./work, checks out
# the commit the network runs, fetches the pinned submodules, applies patches/*.patch and
# builds. The result is ./bin/llarpd. It speaks the same protocol as other llarpd
# 0.11.1-9540db2e7 nodes; the lease messages only pass between lease clients and patched
# relays, and the lease-free marker looks like the usual random padding to anyone else.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
LLARP_SRC="${LLARP_SRC:-$here/../../../llarp}"   # your existing llarp checkout
COMMIT="${LLARP_COMMIT:-9540db2e7}"             # what the network runs (llarpd --version)
work="$here/work"

if [ ! -d "$work/src/.git" ]; then
  git clone --quiet "$LLARP_SRC" "$work/src"
fi
cd "$work/src"
git fetch --quiet "$LLARP_SRC" || true
git checkout --quiet --force "$COMMIT"
git reset --quiet --hard "$COMMIT"
git clean --quiet -fd   # files earlier patches added (this is the scratch clone in ./work)
git submodule update --init --recursive --quiet
for p in "$here"/patches/*.patch; do
  git apply "$p"
  echo "applied $(basename "$p")"
done

cmake -S "$work/src" -B "$work/build" \
  -DCMAKE_BUILD_TYPE=Release -DNATIVE_BUILD=OFF -DWITH_TESTS=OFF -DUSE_JEMALLOC=OFF \
  -DBUILD_STATIC_DEPS=OFF -DLLARP_VERSIONTAG="$COMMIT-xmrledger" >/dev/null
cmake --build "$work/build" --target llarpd -j "$(nproc)"
mkdir -p "$here/bin"
install -m 755 "$work/build/daemon/llarpd" "$here/bin/llarpd"
"$here/bin/llarpd" --version
