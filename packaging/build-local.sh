#!/bin/sh
# Build an installable Arch package from this working tree (no GitHub release needed).
# Usage: packaging/build-local.sh   then   sudo pacman -U packaging/local/guidrive-*.pkg.tar.zst
set -eu
root=$(cd "$(dirname "$0")/.." && pwd)
out="$root/packaging/local"
ver=$(sed -n 's/^version = "\(.*\)"/\1/p' "$root/pyproject.toml")
rm -rf "$out" && mkdir -p "$out"
tar -C "$root" --exclude=.venv --exclude=__pycache__ --exclude=.pytest_cache \
    --exclude='packaging/local' --exclude=build --exclude='*.egg-info' \
    --transform "s,^\.,GuiDrive-$ver," -czf "$out/guidrive-$ver.tar.gz" .
sed -e "s|^pkgver=.*|pkgver=$ver|" -e "s|^source=.*|source=(\"guidrive-\$pkgver.tar.gz\")|" -e "s|^sha256sums=.*|sha256sums=('SKIP')|" "$root/packaging/PKGBUILD" > "$out/PKGBUILD"
cd "$out" && makepkg -f --nocheck "$@"
