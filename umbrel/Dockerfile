# XMR LLARP Snode for Umbrel: llarpd (relay, with the M6 ledger-whitelist patch),
# cometbft, llarp-ledgerd and monero-wallet-rpc (only the ledger's proof checker: an empty
# wallet, no funds), run by umbrel/xmr_umbrel_node.py. No snode wallet: operators use the
# XMR LLARP Wallet.
# Build from the xmr-llarp-snode directory:  docker build -f umbrel/Dockerfile .
# Builds for linux/amd64 and linux/arm64.

# ---------------------------------------------------------------- llarpd (patched)
FROM debian:trixie-slim AS llarpd

ARG LLARP_REPO=https://github.com/majestrate/llarp.git
ARG LLARP_COMMIT=9540db2e76d2ff358c10c3e1da4a419d90122d92

RUN apt-get update -q \
 && apt-get install -y -q --no-install-recommends \
      build-essential cmake ninja-build git pkg-config ca-certificates file \
      libuv1-dev libsodium-dev libjemalloc-dev libssl-dev libgeoip-dev \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN git clone -q "$LLARP_REPO" llarp \
 && git -C llarp checkout -q "$LLARP_COMMIT" \
 && git -C llarp submodule update -q --init --recursive
COPY llarpd/patches /patches
RUN for p in /patches/*.patch; do git -C llarp apply "$p" && echo "applied $(basename "$p")"; done

# NATIVE_BUILD=OFF: the image must run on any CPU of its architecture
RUN cmake -S llarp -B build -G Ninja \
      -DCMAKE_BUILD_TYPE=Release -DNATIVE_BUILD=OFF -DWITH_SETCAP=OFF -DWITH_SYSTEMD=OFF \
      -DWITH_TESTS=OFF -DBUILD_SHARED_LIBS=OFF \
      -DLLARP_VERSIONTAG="$(echo "$LLARP_COMMIT" | cut -c1-9)-xmrledger" \
 && ninja -C build llarpd \
 && install -m 755 build/daemon/llarpd /usr/local/bin/llarpd \
 && strip /usr/local/bin/llarpd \
 && /usr/local/bin/llarpd --version

# the Debian packages providing llarpd's shared libraries, for the runtime image
RUN ldd /usr/local/bin/llarpd | awk '/=> \// {print $3}' | xargs -r realpath \
      | while read -r lib; do dpkg -S "$lib" 2>/dev/null || dpkg -S "${lib#/usr}"; done \
      | cut -d: -f1 | sort -u > /llarpd-deps.txt \
 && cat /llarpd-deps.txt

# ---------------------------------------------------------------- llarp-ledgerd, cometbft
FROM golang:1.27-trixie AS go
ENV CGO_ENABLED=0
RUN go install github.com/cometbft/cometbft/cmd/cometbft@v0.38.26
WORKDIR /src/ledgerd
COPY ledgerd/go.mod ledgerd/go.sum ./
RUN go mod download
COPY ledgerd/ ./
RUN go test ./... && go build -trimpath -o /out/llarp-ledgerd ./cmd/llarp-ledgerd \
 && cp "$(go env GOPATH)/bin/cometbft" /out/cometbft

# ---------------------------------------------------------------- monero-wallet-rpc
# Checked like tools/fetch-monero.sh: hashes.txt signed by binaryFate, and the archive's
# hash pinned here too (hashes.txt only lists the newest release).
FROM debian:trixie-slim AS monero
ARG TARGETARCH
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
 && install -m 755 /tmp/monero-*-"$MONERO_VERSION"/monero-wallet-rpc /usr/local/bin/monero-wallet-rpc \
 && rm -rf /tmp/monero-* \
 && /usr/local/bin/monero-wallet-rpc --version

# ---------------------------------------------------------------- runtime
FROM debian:trixie-slim

COPY --from=llarpd /llarpd-deps.txt /tmp/llarpd-deps.txt
# geoip-database: llarpd segfaults picking path hops without /usr/share/GeoIP/GeoIP.dat
RUN apt-get update -q \
 && apt-get install -y -q --no-install-recommends \
      $(cat /tmp/llarpd-deps.txt) geoip-database python3 procps ca-certificates \
 && rm -rf /var/lib/apt/lists/* /tmp/llarpd-deps.txt

COPY --from=llarpd /usr/local/bin/llarpd /usr/local/bin/llarpd
COPY --from=go /out/llarp-ledgerd /out/cometbft /usr/local/bin/
COPY --from=monero /usr/local/bin/monero-wallet-rpc /usr/local/bin/monero-wallet-rpc
RUN ! ldd /usr/local/bin/llarpd | grep "not found" \
 && llarpd --version && cometbft version && llarp-ledgerd 2>&1 | head -1; monero-wallet-rpc --version

COPY xmrsnode /app/xmrsnode
COPY bootstrap /app/bootstrap
COPY umbrel/xmr_umbrel_node.py umbrel/umbrel_bridge.py /app/umbrel/
COPY umbrel/web /app/umbrel/web

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 XMR_DATA=/data \
    LLARPD=/usr/local/bin/llarpd MONERO_WALLET_RPC=/usr/local/bin/monero-wallet-rpc \
    COMETBFT=/usr/local/bin/cometbft LEDGERD=/usr/local/bin/llarp-ledgerd
LABEL org.opencontainers.image.source="https://github.com/dwarner5522/xmr-llarp-snode" \
      org.opencontainers.image.description="XMR LLARP Snode for Umbrel: an XMR LLARP service node (relay and snode-ledger node)" \
      org.opencontainers.image.licenses="GPL-3.0-only"
VOLUME /data
ENTRYPOINT ["python3"]
CMD ["/app/umbrel/xmr_umbrel_node.py"]
