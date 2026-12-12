#!/usr/bin/env bash
# Build P2Pool with the XMR-LLARP mining-gateway patch (milestone G1).
#
# It clones SChernykh/p2pool into ./work at a pinned release, applies patches/*.patch and
# builds ./bin/p2pool. The patch only adds a console command that switches the mining
# wallet at runtime; the sidechain protocol is untouched, so it pools with stock P2Pool.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
REPO="${P2POOL_REPO:-https://github.com/SChernykh/p2pool.git}"
TAG="${P2POOL_TAG:-v4.18.1}"
COMMIT="${P2POOL_COMMIT:-abc833598f80d7a0345b6020ced90f19957d7a7c}"   # v4.18.1
work="$here/work"

if [ ! -d "$work/src/.git" ]; then
  git clone --quiet --branch "$TAG" "$REPO" "$work/src"
fi
cd "$work/src"
git fetch --quiet --tags "$REPO" "$TAG" || true
git checkout --quiet --force "$COMMIT"
git reset --quiet --hard "$COMMIT"
# every submodule except gRPC (only for Tari merge mining, turned off below), plus the
# BoringSSL copy inside gRPC that P2Pool's TLS support builds from
git submodule update --init --quiet external/src/RandomX external/src/rapidjson external/src/cppzmq \
  external/src/libuv external/src/libzmq external/src/robin-hood-hashing external/src/curl external/src/miniupnp
git submodule update --init --depth 1 --quiet external/src/grpc
git -C external/src/grpc submodule update --init --depth 1 --quiet third_party/boringssl-with-bazel
for p in "$here"/patches/*.patch; do
  git apply "$p"
  echo "applied $(basename "$p")"
done

cmake -S "$work/src" -B "$work/build" -DCMAKE_BUILD_TYPE=Release -DWITH_GRPC=OFF -DWITH_TLS=ON >/dev/null
cmake --build "$work/build" --target p2pool -j "$(nproc)"
mkdir -p "$here/bin"
install -m 755 "$work/build/p2pool" "$here/bin/p2pool"
"$here/bin/p2pool" --version | head -3
