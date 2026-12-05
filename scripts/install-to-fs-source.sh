#!/bin/sh
# Install the module sources and register them with the FreeSWITCH build.
set -eu
FS_SRC="${1:-}"
if [ -z "$FS_SRC" ]; then
	echo "usage: $0 /path/to/freeswitch-source" >&2
	exit 1
fi
if [ ! -d "$FS_SRC/src/mod" ] || { [ ! -f "$FS_SRC/modules.conf" ] && [ ! -f "$FS_SRC/build/modules.conf.in" ]; }; then
	echo "error: '$FS_SRC' does not look like a FreeSWITCH source tree" >&2
	exit 1
fi

REPO="$(cd "$(dirname "$0")/.." && pwd)"
DST="$FS_SRC/src/mod/applications/mod_ws_media"

mkdir -p "$DST/src" "$DST/conf/autoload_configs"
cp "$REPO/LICENSE" "$REPO/Makefile" "$REPO/mod_ws_media.c" "$DST/"
cp "$REPO"/src/*.c "$REPO"/src/*.h "$DST/src/"
cp "$REPO/conf/autoload_configs/ws_media.conf.xml" "$DST/conf/autoload_configs/"

CONF="$FS_SRC/modules.conf"
if [ ! -f "$CONF" ]; then
	cp "$FS_SRC/build/modules.conf.in" "$CONF"
	echo "created modules.conf from build/modules.conf.in"
fi
if grep -qE '^[[:space:]]*applications/mod_ws_media[[:space:]]*$' "$CONF"; then
	echo "modules.conf: already lists applications/mod_ws_media"
else
	printf '\napplications/mod_ws_media\n' >> "$CONF"
	echo "modules.conf: added applications/mod_ws_media"
fi

echo "Registered mod_ws_media. Build and install using the FreeSWITCH source tree."
