#!/bin/sh
# Isolated local/CI runtime. Never installs over an existing FreeSWITCH module.
set -eu
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
fs_bin=${FS_BIN:-freeswitch}
fs_cli=${FS_CLI:-fs_cli}
fs_modules=${FS_MODULES:-$(pkg-config --variable=modulesdir freeswitch)}
python=${PYTHON:-python3}
openssl=${OPENSSL:-openssl}
run=$(mktemp -d "${TMPDIR:-/tmp}/ws-media-integration.XXXXXX")
fs_pid=
cleanup() {
 if [ -n "$fs_pid" ]; then
  "$fs_cli" -H 127.0.0.1 -P 18021 -p IntegrationOnly -x 'fsctl shutdown asap' >/dev/null 2>&1 || true
  wait "$fs_pid" || true
 fi
 echo "Integration logs and config: $run"
}
trap cleanup EXIT INT TERM
mkdir -p "$run/conf" "$run/mod" "$run/log" "$run/db" "$run/run" "$run/certs" "$run/tmp"
# Fail before starting if reserved test ports are occupied.
"$python" - <<'PY'
import socket
for port in (18021, 18080, 18443):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', port))
PY
for m in "$fs_modules"/*.so; do ln -s "$m" "$run/mod/$(basename "$m")"; done
rm -f "$run/mod/mod_ws_media.so"
cp "${MODULE_PATH:-$repo/mod_ws_media.so}" "$run/mod/mod_ws_media.so"
"$openssl" req -x509 -newkey rsa:2048 -nodes -keyout "$run/certs/server.key" \
 -out "$run/certs/server.crt" -days 2 -subj /CN=localhost \
 -addext 'subjectAltName=DNS:localhost,IP:127.0.0.1' >"$run/certs/generate.log" 2>&1
"$python" - "$repo" "$run" <<'PY'
from pathlib import Path
import sys
repo, run = map(Path, sys.argv[1:])
x = (repo / '.github/ci/freeswitch.xml').read_text()
x = x.replace('/var/log/freeswitch/freeswitch.log', str(run/'log/freeswitch.log'))
x = x.replace('8021', '18021').replace('ClueCon', 'IntegrationOnly')
x = x.replace('<param name="sessions-per-second" value="10"/>', '<param name="sessions-per-second" value="100"/>')
x = x.replace('<load module="mod_dptools"/>', '<load module="mod_dptools"/><load module="mod_loopback"/><load module="mod_sndfile"/>')
x = x.replace('<X-PRE-PROCESS cmd="include" data="autoload_configs/ws_media.conf.xml"/>', f'''
<configuration name="ws_media.conf"><settings>
 <param name="server-ws-port" value="18080"/>
 <param name="server-wss-port" value="18443"/>
 <param name="server-auth-token" value="integration-test-token"/>
 <param name="server-cert-file" value="{run}/certs/server.crt"/>
 <param name="server-key-file" value="{run}/certs/server.key"/>
 <param name="reconnect-interval" value="1"/>
 <param name="bypass-recovery-interval" value="2"/>
</settings></configuration>''')
(run/'conf/freeswitch.xml').write_text(x)
PY
"$fs_bin" -nf -np -nonat -nocal -conf "$run/conf" -log "$run/log" -run "$run/run" \
 -db "$run/db" -mod "$run/mod" -temp "$run/tmp" -certs "$run/certs" >"$run/stdout.log" 2>&1 &
fs_pid=$!
n=0
until "$fs_cli" -H 127.0.0.1 -P 18021 -p IntegrationOnly -x status >/dev/null 2>&1; do
 n=$((n + 1)); [ "$n" -lt 40 ] || { cat "$run/stdout.log"; exit 1; }
 sleep 1
done
"$python" "$repo/tests/integration.py" --fs-cli "$fs_cli" --esl-password IntegrationOnly \
 --token integration-test-token --wss-url wss://localhost:18443/media \
 --runtime-config "$run/conf/freeswitch.xml" --ca "$run/certs/server.crt" --server-key "$run/certs/server.key" --cycles "${CYCLES:-30}" --unload-test
