#!/bin/sh
# Isolated local/CI runtime. Never installs over an existing FreeSWITCH module.
set -eu
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
fs_bin=${FS_BIN:-freeswitch}
fs_cli=${FS_CLI:-fs_cli}
fs_modules=${FS_MODULES:-$(pkg-config --variable=modulesdir freeswitch)}
python=${PYTHON:-python3}
sip_media_test=${SIP_MEDIA_TEST:-0}
if [ "${CADENCE_ONLY:-0}" = 1 ]; then sip_media_test=1; fi
load_legs=${LOAD_LEGS:-0}
pause_test=${PAUSE_LATENCY_TEST:-0}
if [ "$load_legs" != 0 ] || [ "$pause_test" = 1 ]; then sip_media_test=1; fi
openssl=${OPENSSL:-openssl}
esl_password=$("$openssl" rand -hex 16)
run=$(mktemp -d "${TMPDIR:-/tmp}/ws-media-integration.XXXXXX")
fs_pid=
cleanup() {
 if [ -n "$fs_pid" ]; then
  kill -TERM "$fs_pid" 2>/dev/null || true
  wait "$fs_pid" || true
 fi
 echo "Integration logs and config: $run"
}
trap cleanup EXIT
trap 'exit 1' INT TERM
mkdir -p "$run/conf" "$run/mod" "$run/log" "$run/db" "$run/run" "$run/certs" "$run/tmp"
# Fail before starting if reserved test ports are occupied.
"$python" - <<'PY'
import socket
for port in (18021, 18080, 18443):
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(('127.0.0.1', port))
        sock.listen()
PY
for m in "$fs_modules"/*.so; do ln -s "$m" "$run/mod/$(basename "$m")"; done
rm -f "$run/mod/mod_ws_media.so"
cp "${MODULE_PATH:-$repo/mod_ws_media.so}" "$run/mod/mod_ws_media.so"
"$openssl" req -x509 -newkey rsa:2048 -nodes -keyout "$run/certs/server.key" \
 -out "$run/certs/server.crt" -days 2 -subj /CN=localhost \
 -addext 'subjectAltName=DNS:localhost,IP:127.0.0.1' >"$run/certs/generate.log" 2>&1
"$python" - "$repo" "$run" "$sip_media_test" "$load_legs" "${LOAD_SECONDS:-30}" "${LOAD_QUEUE_BYTES:-8192}" "$pause_test" "$esl_password" <<'PY'
from pathlib import Path
import sys
repo, run = map(Path, sys.argv[1:3])
x = (repo / '.github/ci/freeswitch.xml').read_text()
x = x.replace('/var/log/freeswitch/freeswitch.log', str(run/'log/freeswitch.log'))
x = x.replace('8021', '18021').replace('ClueCon', sys.argv[8])
x = x.replace('<param name="sessions-per-second" value="10"/>', '<param name="sessions-per-second" value="100"/>')
x = x.replace('<load module="mod_dptools"/>', '<load module="mod_dptools"/><load module="mod_loopback"/><load module="mod_sndfile"/>')
x = x.replace('<X-PRE-PROCESS cmd="include" data="autoload_configs/ws_media.conf.xml"/>', f'''
<configuration name="ws_media.conf"><settings>
 <param name="server-ws-port" value="18080"/>
 <param name="server-wss-port" value="18443"/>
 <param name="server-auth-token" value="integration-test-token"/>
 <param name="server-cert-file" value="{run}/certs/server.crt"/>
 <param name="server-key-file" value="{run}/certs/server.key"/>
 <param name="max-connections" value="4"/>
 <param name="handshake-timeout" value="3"/>
 <param name="reconnect-interval" value="1"/>
 <param name="bypass-recovery-interval" value="2"/>
</settings></configuration>''')
load_legs, seconds = map(int, sys.argv[4:6])
if load_legs or sys.argv[7] == '1':
    queue_bytes = int(sys.argv[6])
    x = x.replace('<param name="max-connections"', f'<param name="max-queue-size" value="{queue_bytes}"/>'
                  f'<param name="drop-threshold" value="{queue_bytes // 2}"/><param name="max-connections"')
if load_legs:
    if not 2 <= load_legs <= 128 or seconds < 2:
        raise ValueError("tone fixture supports 2..128 legs and at least two seconds per round")
    x = x.replace('max-connections" value="4"', f'max-connections" value="{load_legs}"')
    x = x.replace('max-sessions" value="20"', f'max-sessions" value="{4 * load_legs}"')
    x = x.replace('sessions-per-second" value="100"', f'sessions-per-second" value="{max(100, 4 * load_legs)}"')
    x = x.replace('rtp-end-port" value="26100"', f'rtp-end-port" value="{26000 + 8 * load_legs}"')
if sys.argv[3] == '1':
    import socket
    # A single loopback-only profile originates a SIP call to its own tone extension.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(('127.0.0.1', 0))
        sip_port = sock.getsockname()[1]
    (run/'sip-port').write_text(str(sip_port))
    x = x.replace('<load module="mod_ws_media"/>',
                  '<load module="mod_dialplan_xml"/><load module="mod_tone_stream"/><load module="mod_sofia"/><load module="mod_ws_media"/>')
    x = x.replace('</section>', f'''<configuration name="sofia.conf"><profiles>
      <profile name="media-test"><settings>
        <param name="sip-ip" value="127.0.0.1"/><param name="rtp-ip" value="127.0.0.1"/>
        <param name="sip-port" value="{sip_port}"/><param name="disable-register" value="true"/>
        <param name="auth-calls" value="false"/><param name="context" value="media-test"/>
        <param name="codec-prefs" value="PCMU,L16@16000h,L16@48000h,L16@16000h@20i@2c"/>
      </settings></profile></profiles></configuration></section>''')
    x = x.replace('</document>', '''<section name="dialplan"><context name="media-test">
      <extension name="tone"><condition field="destination_number" expression="^4242$">
        <action application="answer"/><action application="set" data="timer_name=soft"/>
        <action application="playback" data="tone_stream://%(30000,0,660)"/>
      </condition></extension></context></section></document>''')
if load_legs:
    x = x.replace('%(30000,0,660)', f'%({(seconds * 2 + 120) * 1000},0,660)')
(run/'conf/freeswitch.xml').write_text(x)
PY
# The legacy exporter must dial its configured peer even in a proxied shell.
http_proxy=http://127.0.0.1:1 socks_proxy=127.0.0.1:1 "$fs_bin" -nc -nf -np -nonat -nocal -conf "$run/conf" -log "$run/log" -run "$run/run" \
 -db "$run/db" -mod "$run/mod" -temp "$run/tmp" -certs "$run/certs" >"$run/stdout.log" 2>&1 &
fs_pid=$!
n=0
until [ "$("$fs_cli" -H 127.0.0.1 -P 18021 -p "$esl_password" -x 'global_getvar conf_dir' 2>/dev/null)" = "$run/conf" ]; do
 kill -0 "$fs_pid" 2>/dev/null || { cat "$run/stdout.log"; exit 1; }
 n=$((n + 1)); [ "$n" -lt 40 ] || { cat "$run/stdout.log"; exit 1; }
 sleep 1
done
set --
if [ "$sip_media_test" = 1 ]; then
 set -- --sip-port "$(cat "$run/sip-port")"
fi
if [ "${CADENCE_ONLY:-0}" = 1 ]; then set -- "$@" --cadence-only; fi
if [ "$pause_test" = 1 ]; then set -- "$@" --pause-latency; fi
if [ -n "${WEAKNET_TRACE:-}" ]; then set -- "$@" --weaknet; fi
"$python" "$repo/tests/integration.py" "$@" --load-legs "$load_legs" --load-seconds "${LOAD_SECONDS:-30}" --fs-cli "$fs_cli" --esl-password "$esl_password" \
 --token integration-test-token --wss-url wss://localhost:18443/media \
 --runtime-config "$run/conf/freeswitch.xml" --ca "$run/certs/server.crt" --server-key "$run/certs/server.key" --cycles "${CYCLES:-30}" --unload-test --test-listener-limits
