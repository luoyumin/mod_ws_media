#!/bin/sh
# Exercise the installed source layout and its FreeSWITCH modules.conf entry.
set -eu
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
tree="$root/fs"
mkdir -p "$tree/build/standalone_module" "$tree/src/mod"
echo 'applications/mod_dptools' > "$tree/build/modules.conf.in"
fs_pc="$(pkg-config --variable=pcfiledir freeswitch)/freeswitch.pc"
# Model the paths supplied by a configured FreeSWITCH tree and make them
# distinct from the global .pc file so fallback to a global prefix fails.
sed -e 's|^modulesdir=.*|modulesdir=/test/mod|' -e 's|^confdir=.*|confdir=/test/conf|' \
    "$fs_pc" > "$tree/build/standalone_module/freeswitch.pc"
"$repo/scripts/install-to-fs-source.sh" "$tree"
"$repo/scripts/install-to-fs-source.sh" "$tree"
test "$(grep -cx applications/mod_ws_media "$tree/modules.conf")" = 1
grep -qx applications/mod_dptools "$tree/modules.conf"
dir="$tree/src/mod/applications/mod_ws_media"
make -C "$dir" BASE="$tree" all
make -C "$dir" BASE="$tree" DESTDIR="$root/stage" install
test -s "$root/stage/test/mod/mod_ws_media.so"
installed_conf="$root/stage/test/conf/autoload_configs/ws_media.conf.xml"
cmp "$installed_conf" "$repo/conf/autoload_configs/ws_media.conf.xml"
echo '<!-- locally configured -->' >> "$installed_conf"
make -C "$dir" BASE="$tree" DESTDIR="$root/stage" install
grep -q 'locally configured' "$installed_conf"
