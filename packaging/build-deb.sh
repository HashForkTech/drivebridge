#!/bin/sh
set -eu
umask 022

project=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
version=$(sed -n 's/^Version: //p' "$project/packaging/control")
output=${1:-"$project/dist/drivebridge_${version}_all.deb"}
export SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH:-0}

if [ ! -f "$project/src/drivebridge/__main__.py" ]; then
    printf '%s\n' 'Drive Bridge application source is missing.' >&2
    exit 1
fi

staging=$(mktemp -d)
temporary_package=
cleanup() {
    rm -rf -- "$staging"
    if [ -n "$temporary_package" ]; then
        rm -f -- "$temporary_package"
    fi
}
trap cleanup EXIT

install -d -m 0755 "$staging/DEBIAN" "$staging/usr/bin" \
    "$staging/usr/lib/drivebridge/drivebridge" "$staging/usr/lib/systemd/user" \
    "$staging/usr/share/applications" "$staging/usr/share/doc/drivebridge"
install -m 0644 "$project/packaging/control" "$staging/DEBIAN/control"
install -m 0755 "$project/packaging/drivebridge" "$staging/usr/bin/drivebridge"
install -m 0644 "$project"/src/drivebridge/*.py "$staging/usr/lib/drivebridge/drivebridge/"
install -m 0644 "$project"/packaging/*.service "$project"/packaging/*.timer "$staging/usr/lib/systemd/user/"
install -m 0644 "$project/packaging/io.github.drivebridge.App.desktop" "$staging/usr/share/applications/"
install -m 0644 "$project/README.md" "$staging/usr/share/doc/drivebridge/README.md"
install -m 0644 "$project/LICENSE" "$staging/usr/share/doc/drivebridge/copyright"

chmod 0755 "$staging"
find "$staging" -exec touch -h -d "@$SOURCE_DATE_EPOCH" -- {} +
mkdir -p -- "$(dirname -- "$output")"
temporary_package=$(mktemp -- "${output}.XXXXXX")
dpkg-deb --root-owner-group --threads-max=1 -Zxz --build "$staging" "$temporary_package"
chmod 0644 "$temporary_package"
mv -fT -- "$temporary_package" "$output"
printf '%s\n' "$output"
installer="$(dirname -- "$output")/setup-drivebridge-$version"
install -m 0755 "$project/packaging/setup-drivebridge" "$installer"
printf '%s\n' "$installer"
