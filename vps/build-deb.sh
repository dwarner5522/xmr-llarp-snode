#!/usr/bin/env bash
# Assemble the xmr-llarp-snode .deb (the VPS package) from built binaries.
#
#   vps/build-deb.sh <bin dir> <version> <arch> <out dir>
#
# <bin dir> holds llarpd, p2pool, cometbft, llarp-ledgerd and monero-wallet-rpc. Every
# shared library they need except glibc's own is copied into /usr/lib/xmr-llarp-snode/lib
# and found through RUNPATH, so one package runs on any distribution with glibc at least
# as new as the build's (vps/Dockerfile builds on Ubuntu 22.04: glibc 2.35).
# Needs patchelf and dpkg-deb. Run from the xmr-llarp-snode directory.
set -euo pipefail

bins="$1" version="$2" arch="$3" out="$4"
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(dirname "$here")"
root="$(mktemp -d)"
trap 'rm -rf "$root"' EXIT
app="$root/usr/lib/xmr-llarp-snode"
mkdir -p "$app/bin" "$app/lib" "$app/vps" "$root/usr/bin" "$root/lib/systemd/system" "$root/etc/default" \
         "$root/usr/share/doc/xmr-llarp-snode" "$root/DEBIAN"

for b in llarpd p2pool cometbft llarp-ledgerd monero-wallet-rpc; do
  install -m 755 "$bins/$b" "$app/bin/$b"
done

# glibc's libraries stay the system's; everything else comes along
is_glibc() {
  case "$(basename "$1")" in
    ld-linux*|libc.so*|libm.so*|libpthread.so*|libdl.so*|librt.so*|libresolv.so*|libutil.so*|libanl.so*|libnsl.so*) return 0 ;;
  esac
  return 1
}
copy_deps() {
  ldd "$1" 2>/dev/null | awk '/=> \// {print $3}' | while read -r lib; do
    is_glibc "$lib" && continue
    name="$(basename "$lib")"
    if [ ! -e "$app/lib/$name" ]; then
      install -m 644 "$(realpath "$lib")" "$app/lib/$name"
      copy_deps "$lib"
    fi
  done
}
for b in "$app"/bin/*; do
  if ldd "$b" >/dev/null 2>&1; then copy_deps "$b"; fi
done
for b in "$app"/bin/*; do
  if ldd "$b" 2>/dev/null | grep -q "=>"; then patchelf --set-rpath '$ORIGIN/../lib' "$b"; fi
done
for l in "$app"/lib/*; do
  [ -e "$l" ] && patchelf --set-rpath '$ORIGIN' "$l"
done
if LD_LIBRARY_PATH= ldd "$app"/bin/* "$app"/lib/* 2>/dev/null | grep "not found"; then
  echo "missing libraries" >&2
  exit 1
fi

cp -r "$repo/xmrsnode" "$app/xmrsnode"
cp -r "$repo/bootstrap" "$app/bootstrap"
find "$app" -name __pycache__ -prune -exec rm -rf {} +
install -m 755 "$here/xmr_vps_node.py" "$here/xmr-snode" "$here/debian/firewall.sh" "$app/vps/"
cat > "$root/usr/bin/xmr-snode" <<'EOF'
#!/bin/sh
exec /usr/bin/python3 /usr/lib/xmr-llarp-snode/vps/xmr-snode "$@"
EOF
chmod 755 "$root/usr/bin/xmr-snode"
install -m 644 "$here/debian/xmr-llarp-snode.service" "$root/lib/systemd/system/"
install -m 644 "$here/debian/default" "$root/etc/default/xmr-llarp-snode"
install -m 644 "$here/README.md" "$root/usr/share/doc/xmr-llarp-snode/README.md"
install -m 644 "$repo/LICENSE" "$root/usr/share/doc/xmr-llarp-snode/copyright"
install -m 755 "$here/debian/postinst" "$here/debian/prerm" "$here/debian/postrm" "$root/DEBIAN/"
install -m 644 "$here/debian/conffiles" "$root/DEBIAN/"
size=$(du -sk --exclude=DEBIAN "$root" | cut -f1)
sed -e "s/@VERSION@/$version/" -e "s/@ARCH@/$arch/" "$here/debian/control.in" > "$root/DEBIAN/control"
echo "Installed-Size: $size" >> "$root/DEBIAN/control"

mkdir -p "$out"
deb="$out/xmr-llarp-snode_${version}_${arch}.deb"
dpkg-deb --root-owner-group -Zxz --build "$root" "$deb" >/dev/null
echo "$deb"
