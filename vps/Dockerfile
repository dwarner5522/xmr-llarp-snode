# The xmr-llarp-snode .deb for VPSes: llarpd (patched), P2Pool (patched), cometbft,
# llarp-ledgerd and monero-wallet-rpc (the ledger's proof checker only), plus the service
# (vps/xmr_vps_node.py) and the xmr-snode command.
#
# Builds on Ubuntu 22.04 (glibc 2.35), and vps/build-deb.sh bundles every other library,
# so the package installs on Debian 12/13 and Ubuntu 22.04/24.04.
# From the xmr-llarp-snode directory:
#   docker buildx build -f vps/Dockerfile --build-arg VERSION=0.1.1 --target out --output type=local,dest=dist .

ARG BASE=ubuntu:22.04

# ---------------------------------------------------------------- llarpd (patched)
FROM ${BASE} AS llarpd
ARG DEBIAN_FRONTEND=noninteractive
ARG LLARP_REPO=https://github.com/majestrate/llarp.git
ARG LLARP_COMMIT=9540db2e76d2ff358c10c3e1da4a419d90122d92
RUN apt-get update -q \
 && apt-get install -y -q --no-install-recommends \
      build-essential g++-12 cmake ninja-build git pkg-config ca-certificates file \
      libuv1-dev libsodium-dev libjemalloc-dev libssl-dev libgeoip-dev \
 && rm -rf /var/lib/apt/lists/*
ENV CC=gcc-12 CXX=g++-12
WORKDIR /src
RUN git clone -q "$LLARP_REPO" llarp \
 && git -C llarp checkout -q "$LLARP_COMMIT" \
 && git -C llarp submodule update -q --init --recursive
COPY llarpd/patches /patches
RUN for p in /patches/*.patch; do git -C llarp apply "$p" && echo "applied $(basename "$p")"; done
RUN cmake -S llarp -B build -G Ninja \
      -DCMAKE_BUILD_TYPE=Release -DNATIVE_BUILD=OFF -DWITH_SETCAP=OFF -DWITH_SYSTEMD=OFF \
      -DWITH_TESTS=OFF -DBUILD_SHARED_LIBS=OFF \
      -DLLARP_VERSIONTAG="$(echo "$LLARP_COMMIT" | cut -c1-9)-xmrledger" \
 && ninja -C build llarpd \
 && install -m 755 build/daemon/llarpd /out-llarpd \
 && strip /out-llarpd && /out-llarpd --version

# ---------------------------------------------------------------- P2Pool (patched)
FROM ${BASE} AS p2pool
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update -q \
 && apt-get install -y -q --no-install-recommends \
      build-essential g++-12 cmake git pkg-config ca-certificates file \
      libuv1-dev libzmq3-dev libcurl4-openssl-dev \
 && rm -rf /var/lib/apt/lists/*
ENV CC=gcc-12 CXX=g++-12
COPY p2pool/build.sh /src/p2pool/build.sh
COPY p2pool/patches /src/p2pool/patches
RUN /src/p2pool/build.sh \
 && install -m 755 /src/p2pool/bin/p2pool /out-p2pool \
 && strip /out-p2pool && /out-p2pool --version | head -1

# ---------------------------------------------------------------- llarp-ledgerd, cometbft
FROM golang:1.27-bookworm AS go
ENV CGO_ENABLED=0
RUN go install github.com/cometbft/cometbft/cmd/cometbft@v0.38.26
WORKDIR /src/ledgerd
COPY ledgerd/go.mod ledgerd/go.sum ./
RUN go mod download
COPY ledgerd/ ./
RUN go test ./... && go build -trimpath -o /out/llarp-ledgerd ./cmd/llarp-ledgerd \
 && cp "$(go env GOPATH)/bin/cometbft" /out/cometbft

# ---------------------------------------------------------------- monero-wallet-rpc
# Checked like umbrel/Dockerfile: the archive's hash, from binaryFate's signed hashes.txt
FROM ${BASE} AS monero
ARG TARGETARCH
ARG DEBIAN_FRONTEND=noninteractive
ARG MONERO_VERSION=v0.18.5.4
ARG SHA256_AMD64=ba2928962c101b609434bf8c1b43ad59ebe96c5525977284ca599d8bf0f02d10
ARG SHA256_ARM64=d20d71e6522b41eb8e549c3425f7f4622c9c9a448fc7147525393fd0a6b59703
RUN apt-get update -q && apt-get install -y -q --no-install-recommends curl ca-certificates bzip2 \
 && rm -rf /var/lib/apt/lists/*
RUN case "$TARGETARCH" in \
      amd64) arch=linux-x64; sum=$SHA256_AMD64 ;; \
      arm64) arch=linux-armv8; sum=$SHA256_ARM64 ;; \
      *) echo "unsupported architecture $TARGETARCH" >&2; exit 1 ;; \
    esac \
 && f="monero-$arch-$MONERO_VERSION.tar.bz2" \
 && curl -sSfL -o "/tmp/$f" "https://downloads.getmonero.org/cli/$f" \
 && echo "$sum  /tmp/$f" | sha256sum -c - \
 && tar -xjf "/tmp/$f" -C /tmp \
 && install -m 755 /tmp/monero-*-"$MONERO_VERSION"/monero-wallet-rpc /out-monero-wallet-rpc \
 && rm -rf /tmp/monero-* && /out-monero-wallet-rpc --version

# ---------------------------------------------------------------- the .deb
FROM ${BASE} AS deb
ARG TARGETARCH
ARG VERSION=0.0.0
ARG DEBIAN_FRONTEND=noninteractive
# the build stages' runtime libraries, for build-deb.sh to bundle
RUN apt-get update -q \
 && apt-get install -y -q --no-install-recommends patchelf file python3 \
      libuv1 libsodium23 libjemalloc2 libssl3 libgeoip1 libzmq5 libcurl4 libstdc++6 \
 && rm -rf /var/lib/apt/lists/*
COPY --from=llarpd /out-llarpd /bins/llarpd
COPY --from=p2pool /out-p2pool /bins/p2pool
COPY --from=go /out/llarp-ledgerd /out/cometbft /bins/
COPY --from=monero /out-monero-wallet-rpc /bins/monero-wallet-rpc
WORKDIR /src
COPY LICENSE ./LICENSE
COPY xmrsnode ./xmrsnode
COPY bootstrap ./bootstrap
COPY vps ./vps
RUN vps/build-deb.sh /bins "$VERSION" "$TARGETARCH" /dist \
 && dpkg-deb -I /dist/*.deb | head -12

FROM scratch AS out
COPY --from=deb /dist/ /
