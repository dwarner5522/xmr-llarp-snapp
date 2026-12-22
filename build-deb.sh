#!/usr/bin/env bash
# Assemble the .deb from built binaries:  ./build-deb.sh <bin dir> <version> <arch> <out dir>
# <bin dir> holds llarpd and xmr-llarp-miner. Like xmr-llarp-snode's VPS package, every
# shared library except glibc's comes along, so it runs wherever glibc is at least as new
# as the build's (Dockerfile: Ubuntu 22.04). Needs patchelf and dpkg-deb.
set -euo pipefail
bins="$1" version="$2" arch="$3" out="$4"
here="$(cd "$(dirname "$0")" && pwd)"
root="$(mktemp -d)"
trap 'rm -rf "$root"' EXIT
chmod 755 "$root"
umask 022
app="$root/usr/lib/xmr-llarp-snapp"
doc="$root/usr/share/doc/xmr-llarp-snapp"
mkdir -p "$app"/{bin,lib,xmrsnapp,xmrclient} "$root/usr/bin" "$root/lib/systemd/system" "$doc" "$root/DEBIAN"

for b in llarpd xmr-llarp-miner; do install -m 755 "$bins/$b" "$app/bin/$b"; done

copy_deps() {
  ldd "$1" | awk '/=> \// {print $3}' | while read -r lib; do
    name="$(basename "$lib")"
    case "$name" in
      ld-linux*|libc.so*|libm.so*|libpthread.so*|libdl.so*|librt.so*|libresolv.so*|libutil.so*|libanl.so*|libnsl.so*) continue ;;
    esac
    if [ ! -e "$app/lib/$name" ]; then
      install -m 644 "$(realpath "$lib")" "$app/lib/$name"
      copy_deps "$lib"
    fi
  done
}
for b in "$app"/bin/*; do copy_deps "$b"; done
for b in "$app"/bin/*; do patchelf --set-rpath '$ORIGIN/../lib' "$b"; done
for l in "$app"/lib/*; do patchelf --set-rpath '$ORIGIN' "$l"; done
if ldd "$app"/bin/* "$app"/lib/* | grep "not found"; then echo "missing libraries" >&2; exit 1; fi

install -m 644 "$here"/xmrsnapp/*.py "$app/xmrsnapp/"
install -m 644 "$here"/xmrclient/*.py "$app/xmrclient/"
install -m 755 "$here/xmr-snapp" "$here/debian/firewall.sh" "$app/"
ln -s ../lib/xmr-llarp-snapp/xmr-snapp "$root/usr/bin/xmr-snapp"
install -m 644 "$here/debian/xmr-llarp-snapp.service" "$root/lib/systemd/system/"
install -m 644 "$here/README.md" "$doc/README.md"
install -m 644 "$here/LICENSE" "$doc/copyright"
install -m 755 "$here"/debian/{postinst,prerm,postrm} "$root/DEBIAN/"
sed -e "s/@VERSION@/$version/" -e "s/@ARCH@/$arch/" "$here/debian/control.in" > "$root/DEBIAN/control"
echo "Installed-Size: $(du -sk --exclude=DEBIAN "$root" | cut -f1)" >> "$root/DEBIAN/control"
mkdir -p "$out"
deb="$out/xmr-llarp-snapp_${version}_${arch}.deb"
dpkg-deb --root-owner-group -Zxz --build "$root" "$deb" >/dev/null
echo "$deb"
