#!/usr/bin/env python3
"""Opt-in integration suite against an ISOLATED FreeSWITCH instance.
Requires Python 3.10+, websockets>=14 and mod_loopback/mod_sndfile/mod_dptools.
Creates only its own loopback legs. --unload-test reloads the module, so never
point this suite at production. See tests/README.md.
"""
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import json
import math
import queue
import ssl
import socket
import urllib.parse
import base64
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave
from pathlib import Path

from websockets.asyncio.client import connect as async_connect
from websockets.sync.client import connect
from websockets.sync.server import serve
from websockets.exceptions import ConnectionClosed, InvalidStatus

p = argparse.ArgumentParser(description=__doc__)
p.add_argument('--fs-cli', default='fs_cli')
p.add_argument('--esl-port', default=18021, type=int)
p.add_argument('--esl-password', default='ClueCon')
p.add_argument('--ws-url', default='ws://127.0.0.1:18080/media')
p.add_argument('--wss-url')
p.add_argument('--ca')
p.add_argument('--server-key', help='Test-only TLS key for a legacy peer')
p.add_argument('--token', required=True)
p.add_argument('--test-listener-limits', action='store_true', help='Runner has max-connections=4 and handshake-timeout=3')
p.add_argument('--sip-port', type=int, help='Runner-owned Sofia tone profile')
p.add_argument('--cadence-only', action='store_true', help='Run only the SIP/WSS numbered-sample probe')
p.add_argument('--weaknet', action='store_true', help='Measure marked captures over impaired WSS')
p.add_argument('--pause-latency', action='store_true', help='Measure a paused receiver with time-marked RTP')
p.add_argument('--load-legs', type=int, default=0, help='Run two concurrent SIP media rounds on an isolated runner')
p.add_argument('--load-seconds', type=int, default=30)
p.add_argument('--cycles', type=int, default=30)
p.add_argument('--unload-test', action='store_true')
p.add_argument('--runtime-config', type=Path, help='Runner-owned isolated XML for failure tests')
a = p.parse_args()
if a.cadence_only and not a.sip_port:
    p.error('--cadence-only requires --sip-port')
legs = set()
checks = 0
last_originate = 0.0


def check(value, detail):
    global checks
    assert value, detail
    checks += 1


def api(cmd):
    r = subprocess.run([a.fs_cli, '-H', '127.0.0.1', '-P', str(a.esl_port),
                        '-p', a.esl_password, '-x', cmd], capture_output=True,
                       text=True, timeout=10)
    check(r.returncode == 0, r.stderr)
    return r.stdout.strip()


def eventually(fn, timeout=3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return
        time.sleep(.025)
    raise AssertionError('condition did not converge')


def leg():
    global last_originate
    time.sleep(max(0, .3 - (time.monotonic() - last_originate)))
    last_originate = time.monotonic()
    u = str(uuid.uuid4())
    legs.add(u)
    # Independently clock playback on both ends. Echo can only return frames
    # that have already arrived from the other end of the loopback.
    r = api(f'originate {{origination_uuid={u},originate_timeout=3,loopback_bowout=false,'
            f'timer_name=soft,loopback_export=timer_name}}loopback/app=playback:{tone} &playback({tone})')
    check(r.startswith('+OK'), r)
    legs.add(u)
    return u


def kill(u):
    api(f'uuid_kill {u}')
    legs.discard(u)


class WssTestClient:
    """Drive TLS reads and writes on one event loop from the synchronous test cases."""
    def __init__(self, url, **options):
        async def open_socket():
            return await async_connect(url, **options)

        self.ws = tls_loop.run_until_complete(open_socket())

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        tls_loop.run_until_complete(self.ws.close())

    def recv(self, timeout):
        return tls_loop.run_until_complete(asyncio.wait_for(self.ws.recv(), timeout))

    def send(self, message):
        tls_loop.run_until_complete(self.ws.send(message))

    def check_pong(self):
        pong = tls_loop.run_until_complete(self.ws.ping())
        tls_loop.run_until_complete(asyncio.wait_for(pong, 2))


def ws_open(url=None, token=None, **options):
    url = url or a.ws_url
    options.update(subprotocols=['ws-media-v1'], additional_headers={'Authorization': f'Bearer {token or a.token}'},
                   open_timeout=8, close_timeout=2)
    if url.startswith('wss:'):
        w = WssTestClient(url, ssl=ssl.create_default_context(cafile=a.ca), **options)
    else:
        w = connect(url, **options)
    ready = json.loads(w.recv(timeout=3))
    check(ready['event'] == 'ready', ready)
    return w, ready['connection_id']


def request(w, action, u, ident='r1', **extra):
    w.send(json.dumps(dict(action=action, id=ident, leg_uuid=u, **extra)))


def event(w, name, timeout=3, pcm=None):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        msg = w.recv(timeout=max(.01, until-time.monotonic()))
        if isinstance(msg, str):
            j = json.loads(msg)
            check(j['event'] == name, j)
            return j
        if pcm is not None:
            pcm.extend(msg)
    raise AssertionError(name)


def audio(w, duration=.35):
    data = bytearray()
    end = time.monotonic() + duration
    while time.monotonic() < end:
        chunk = w.recv(timeout=2)
        check(isinstance(chunk, bytes), chunk)
        data.extend(chunk)
    return data


def rtp_media_packets(u, mode):
    direction = 'out' if mode == 'write' else 'in'
    check('+OK' in api(f'uuid_set_media_stats {u}'), 'refresh RTP counters')
    return int(api(f'uuid_getvar {u} rtp_audio_{direction}_media_packet_count'))


def active_tone_seconds(pcm, fmt):
    bytes_per_second = 2 * fmt['channels'] * fmt['sample_rate']
    packet_bytes = bytes_per_second * fmt['ptime'] // 1000
    active = 0
    for offset in range(0, len(pcm), packet_bytes):
        packet = pcm[offset:offset + packet_bytes]
        if any(abs(sample) > 1000 for sample, in struct.iter_unpack('<h', packet)):
            active += len(packet)
    return active / bytes_per_second


def tone_amplitude(samples, rate, hz):
    # Goertzel on 100 ms windows (whole periods for both fixture tones).
    n = rate // 10
    coefficient = 2 * math.cos(2 * math.pi * hz / rate)
    amplitudes = []
    for i in range(0, len(samples) - n + 1, n):
        s1 = s2 = 0.0
        for value in samples[i:i+n]:
            s1, s2 = value + coefficient * s1 - s2, s1
        amplitudes.append(2 * math.sqrt(max(0, s1*s1 + s2*s2 - coefficient*s1*s2)) / n)
    return sum(amplitudes) / len(amplitudes)


def quiet(w):
    try:
        v = w.recv(timeout=.08)
        raise AssertionError(f'data after stop: {v!r}')
    except (TimeoutError, asyncio.TimeoutError):
        pass


with tempfile.TemporaryDirectory(prefix='ws-media-test-') as tmp, closing(asyncio.new_event_loop()) as tls_loop:
    tone = Path(tmp) / 'tone.wav'
    with wave.open(str(tone), 'wb') as f:
        f.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        f.writeframes(b''.join(struct.pack('<h', int(10000 * math.sin(2*math.pi*440*n/8000)))
                             for n in range(8000)) * 120)
    try:
        check(api('module_exists mod_ws_media') == 'true', 'module not loaded')
        if a.weaknet:
            from weaknet.measure import run
            run(a, api)
            raise SystemExit(0)
        if a.pause_latency:
            from pause_latency import run
            run(a, api)
            raise SystemExit(0)
        if a.load_legs:
            from concurrent_media import run
            call_ids = [str(uuid.uuid4()) for _ in range(a.load_legs)]
            legs.update(call_ids)
            run(a, api, call_ids)
            for u in call_ids:
                check('not_running' in api(f'uuid_ws_media {u} stats'), 'binding survived close')
                kill(u)
            print('PASS all connections and bindings released', flush=True)
            raise SystemExit(0)
        if a.sip_port:
            eventually(lambda: any('media-test' in line and 'RUNNING' in line
                                   for line in api('sofia status').splitlines()), timeout=10)
            from pause_latency import check_cadence
            asyncio.run(check_cadence(a, api, tmp))
            if a.cadence_only:
                raise SystemExit(0)
            asyncio.run(check_cadence(a, api, tmp, 'read'))

        # Reject before any leg allocation.
        target = urllib.parse.urlparse(a.ws_url)
        def upgrade_status(path, protocol, token):
            with socket.create_connection((target.hostname, target.port), timeout=3) as sock:
                key = base64.b64encode(os.urandom(16)).decode()
                sub = f'Sec-WebSocket-Protocol: {protocol}\r\n' if protocol else ''
                sock.sendall((f'GET {path} HTTP/1.1\r\nHost: {target.netloc}\r\n'
                              f'Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n'
                              f'Sec-WebSocket-Version: 13\r\n{sub}Authorization: Bearer {token}\r\n\r\n').encode())
                with sock.makefile('rb') as response:
                    return response.readline(4096).split()[1]

        check(upgrade_status(target.path, 'ws-media-v1', 'wrong-token') == b'401', 'credentials')
        check(upgrade_status('/unknown', 'ws-media-v1', a.token) == b'404', 'path')
        for sub in ['', 'other', 'other, ws-media-v1']:
            check(upgrade_status(target.path, sub, a.token) == b'400', f'subprotocol {sub!r}')
        if a.test_listener_limits:
            with ExitStack() as stack:
                for _ in range(4):
                    ws, _ = ws_open()
                    stack.enter_context(ws)
                check(upgrade_status(target.path, 'ws-media-v1', a.token) == b'503', 'listener limit')
            with socket.create_connection((target.hostname, target.port), timeout=8) as sock:
                sock.sendall(b'GET /media HTTP/1.1\r\n')
                check(sock.recv(1) == b'', 'incomplete handshake was not closed')

        for message, code in [(b'audio', 1003), ([' ' * 4096, ' ' * 4097], 1009)]:
            w, _ = ws_open()
            with w:
                w.send(message)
                try:
                    w.recv(timeout=3)
                    raise AssertionError(f'expected close {code}')
                except ConnectionClosed as e:
                    check(e.rcvd is not None and e.rcvd.code == code, e)

        with connect(a.ws_url, subprotocols=['ws-media-v1'],
                     additional_headers={'Authorization': f'Bearer {a.token}'}) as w:
            w.recv()
            w.send(['{"action":"sta', 'rt","id":"fragment","leg_uuid":"absent"}'])
            check(event(w, 'error')['code'] == 'no_such_leg', 'fragmented request')
            w.ping(b'health').wait(2)
            w.send('{invalid')
            check(event(w, 'error')['code'] == 'invalid_json', 'invalid JSON')
        if a.wss_url:
            # Reuse tests on one open socket do not cover new TLS handshakes.
            for _ in range(16):
                probe, _ = ws_open(a.wss_url)
                with probe:
                    probe.check_pong()

        for url in filter(None, [a.ws_url, a.wss_url]):
            w, cid = ws_open(url)
            with w:
                for mode in ['read', 'write', 'mixed', 'stereo']:
                    u = leg()
                    print(f'TEST {url} {mode} {u}', flush=True)
                    request(w, 'start', u, **{'in': mode, 'role': 'agent"quoted', 'call_id': 'business"id', 'meta': {'test': True}})
                    start = event(w, 'start')
                    check(start['capture']['mode'] == mode, start)
                    check(start['call_id'] == 'business"id', start)
                    reference = Path(tmp) / f'{u}.wav'
                    record_vars = {'read': 'RECORD_READ_ONLY=true', 'write': 'RECORD_WRITE_ONLY=true',
                                   'stereo': 'RECORD_STEREO=true'}
                    settings = ';'.join(filter(None, ('RECORD_MIN_SEC=0', 'RECORD_PRE_BUFFER_FRAMES=0',
                                                      record_vars.get(mode))))
                    check('+OK' in api(f'uuid_setvar_multi {u} {settings}'), settings)
                    audio(w, .5)  # let both playback timers settle
                    check('+OK' in api(f'uuid_record {u} start {reference}'), 'reference recorder start')
                    # Include audio queued during both blocking recorder commands in
                    # the outer window. Only the inner window must fit inside the WAV.
                    leading = audio(w, .15)
                    started = time.monotonic()
                    data = audio(w, 1.5)
                    elapsed = time.monotonic() - started
                    check('+OK' in api(f'uuid_record {u} stop {reference}'), 'reference recorder stop')
                    trailing = audio(w, .15)
                    ch = start['media_format']['channels']
                    check(len(data) % (2*ch) == 0, 'sample alignment')
                    seconds = len(data)/(2*ch*start['media_format']['sample_rate'])
                    with wave.open(str(reference), 'rb') as native:
                        check((native.getnchannels(), native.getframerate()) ==
                              (ch, start['media_format']['sample_rate']), native.getparams())
                        native_seconds = native.getnframes() / native.getframerate()
                        native_pcm = native.readframes(native.getnframes())
                    request(w, 'stats', u)
                    stats = event(w, 'stats')
                    check(stats['frames_sent'] > 0 and stats['frames_dropped'] == 0, stats)
                    print(f'PCM {mode}: received={seconds:.3f}s native={native_seconds:.3f}s '
                          f'elapsed={elapsed:.3f}s', flush=True)
                    # The native recorder drains on READ_PING even for write-only
                    # capture. Its WAV can be shorter than the delivered write stream.
                    # READ_PING may pad missing input with silence. Count the
                    # 440 Hz tone in each 20 ms packet independently on both taps.
                    native_tone = active_tone_seconds(native_pcm, start['media_format'])
                    received_tone = active_tone_seconds(leading + data + trailing, start['media_format'])
                    print(f'Active tone {mode}: surrounding capture={received_tone:.3f}s native={native_tone:.3f}s', flush=True)
                    packet_seconds = start['media_format']['ptime'] / 1000
                    check(received_tone >= native_tone - packet_seconds, 'less source tone than native recording')
                    if mode != 'write':
                        check(seconds <= native_seconds + packet_seconds, 'PCM longer than native recording')
                    check(.5 < seconds < 1.25 * elapsed, 'unexpected loopback PCM duration')
                    samples = struct.unpack('<'+'h'*(len(data)//2), data)
                    check(max(samples)-min(samples) > 5000, 'missing test tone')
                    for track in range(ch):
                        x = samples[track::ch]
                        crossings = sum(x[k] <= 0 < x[k+1] for k in range(len(x)-1))
                        hz = crossings / seconds
                        check(350 < hz < 530, f'corrupt track {track}: {hz} Hz')
                    request(w, 'start', u, 'duplicate')
                    check(event(w, 'error')['code'] == 'connection_busy', 'busy connection')
                    other, _ = ws_open(url)
                    with other:
                        request(other, 'start', u)
                        check(event(other, 'error')['code'] == 'leg_busy', 'leg exclusivity')
                    if mode in ('read', 'mixed'):
                        if mode == 'read':
                            check(api(f'uuid_ws_media {u} stop') == '+OK', 'admin stop')
                            stopped = event(w, 'stop')
                            check(stopped['reason'] == 'admin_stop' and 'id' not in stopped, stopped)
                            request(w, 'start', u)
                            event(w, 'start')
                            check(isinstance(w.recv(timeout=2), bytes), 'admin stop prevented reuse')
                        request(w, 'stop', u, 'stop')
                        stopped = event(w, 'stop')
                        check((stopped['id'], stopped['reason']) == ('stop', 'requested'), stopped)
                        check(api(f'uuid_exists {u}') == 'true', 'stop hung up call')
                        kill(u)
                    else:
                        kill(u)
                        check(event(w, 'stop')['reason'] == 'call_ended', 'hangup reason')
                    quiet(w)
                c = json.loads(api(f'ws_media stats {cid}'))
                check(c['state'] == 'idle', c)
                print(f'PASS server modes, tone integrity, serial reuse: {url}')
                # Churn on the same socket, same live leg, no close per stop.
                u = leg()
                for n in range(a.cycles):
                    request(w, 'start', u, str(n))
                    event(w, 'start'); check(isinstance(w.recv(timeout=2), bytes), 'no audio')
                    request(w, 'stop', u, 'end'); event(w, 'stop')
                kill(u)
                check(json.loads(api(f'ws_media stats {cid}'))['state'] == 'idle', 'not idle')
                api(f'ws_media close {cid}')
                try:
                    w.recv(timeout=3)
                    raise AssertionError('close did not close')
                except ConnectionClosed as e:
                    check(e.rcvd is not None and e.rcvd.code == 1000, e)
        if a.wss_url:
            # Exercise the published command line, certificate verification,
            # timed stops and the WAV header for each successive leg.
            example_legs = [leg(), leg()]
            output = Path(tmp) / 'example'
            example = Path(__file__).resolve().parents[1] / 'example' / 'receive_client.py'
            args = [sys.executable, str(example), a.wss_url, *example_legs, '--seconds', '.5',
                    '--capture', 'stereo', '--output', str(output)]
            if a.ca:
                args.extend(['--ca', a.ca])
            subprocess.run(args, env={**os.environ, 'WS_MEDIA_TOKEN': a.token}, check=True, timeout=15)
            for index, u in enumerate(example_legs):
                with wave.open(str(output / f'{index}-' / 'audio.wav'), 'rb') as wav:
                    check((wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (2, 2, 8000),
                          wav.getparams())
                    check(wav.getnframes() > 800, wav.getparams())
                check(api(f'uuid_exists {u}') == 'true', 'example hung up the leg')
                kill(u)
            print('PASS WSS example recording two live legs')
        # Only the effective source is validated. A bad fallback must still
        # be reported when the caller doesn't override it.
        w, _ = ws_open()
        with w:
            u = leg()
            api(f'uuid_setvar {u} ws_media_in stale')
            request(w, 'start', u)
            check(event(w, 'error')['code'] == 'invalid_capture', 'invalid fallback accepted')
            request(w, 'start', u, **{'in': 'stereo'})
            check(event(w, 'start')['capture']['mode'] == 'stereo', 'override ignored')
            request(w, 'stop', u); event(w, 'stop')
            api(f'uuid_setvar {u} ws_media_in read')
            request(w, 'start', u, **{'in': 'invalid'})
            check(event(w, 'error')['code'] == 'invalid_capture', 'invalid override accepted')
            request(w, 'start', u)
            check(event(w, 'start')['capture']['mode'] == 'read', 'valid fallback ignored')
            kill(u); event(w, 'stop')

        # Abrupt loss detaches the tap, not the call.
        w, cid = ws_open(); u = leg(); request(w, 'start', u); event(w, 'start')
        w.socket.shutdown(2); w.close()
        eventually(lambda: 'not_running' in api(f'uuid_ws_media {u} stats'))
        check(api(f'uuid_exists {u}') == 'true', 'disconnect hung up call'); kill(u)
        # Legacy client mode: no subprotocol change, start/PCM/stop/Close.
        messages = queue.Queue()
        def receiver(w):
            try:
                for msg in w:
                    messages.put(msg)
            finally:
                messages.put(('closed', w.close_code))
        with serve(receiver, '127.0.0.1', 0) as server:
            th = threading.Thread(target=server.serve_forever, daemon=True); th.start()
            port = server.socket.getsockname()[1]
            for mode in ['read', 'write', 'mixed', 'stereo']:
                u = leg()
                api(f'uuid_setvar {u} ws_media_url stale')
                api(f'uuid_setvar {u} ws_media_in stale')
                check(api(f'uuid_ws_media {u} start ws://127.0.0.1:{port}/media in={mode}').startswith('+OK'), 'client start')
                first = json.loads(messages.get(timeout=4)); check(first['event'] == 'start', first)
                check(first['capture']['mode'] == mode, first)
                check(isinstance(messages.get(timeout=3), bytes), 'client audio')
                api(f'uuid_ws_media {u} stop')
                got_stop = False
                while True:
                    m = messages.get(timeout=4)
                    if isinstance(m, tuple):
                        check(got_stop and m[1] == 1000, m); break
                    if isinstance(m, str):
                        stopped = json.loads(m)
                        check(stopped['event'] == 'stop' and stopped['reason'] == 'call_ended', stopped)
                        got_stop = True
                kill(u)
            server.shutdown(); th.join(timeout=3)
        print('PASS legacy client modes and graceful close')
        # Server-driven Close must enter bypass and reconnect the same export.
        seen = queue.Queue()
        peer_count = [0]
        def draining_peer(w):
            first = json.loads(w.recv(timeout=3))
            seen.put(first)
            peer_count[0] += 1
            if peer_count[0] == 1:
                w.close(1000, 'drain')
                return
            try:
                for message in w:
                    if isinstance(message, str):
                        seen.put(json.loads(message))
            except ConnectionClosed:
                pass
        with serve(draining_peer, '127.0.0.1', 0) as server:
            th = threading.Thread(target=server.serve_forever, daemon=True); th.start()
            u = leg(); port = server.socket.getsockname()[1]
            api(f'uuid_ws_media {u} start ws://127.0.0.1:{port}/media')
            check(seen.get(timeout=3)['event'] == 'start', 'first connect')
            eventually(lambda: 'bypass' in api(f'uuid_ws_media {u} stats'))
            check(seen.get(timeout=5)['event'] == 'start', 'bypass recovery')
            api(f'uuid_ws_media {u} stop')
            check(seen.get(timeout=3)['event'] == 'stop', 'reconnected stop')
            kill(u); server.shutdown(); th.join(timeout=3)
        print('PASS client peer-close bypass and recovery')
        if a.ca and a.server_key:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(a.ca, a.server_key)
            tls_messages = queue.Queue()
            def tls_peer(w):
                tls_messages.put(w.request.path)
                tls_messages.put(w.subprotocol)
                try:
                    for message in w: tls_messages.put(message)
                finally: tls_messages.put(('closed', w.close_code))
            with serve(tls_peer, '127.0.0.1', 0, ssl=tls) as server:
                th = threading.Thread(target=server.serve_forever, daemon=True); th.start()
                u = leg(); port = server.socket.getsockname()[1]
                api(f'uuid_ws_media {u} start wss://localhost:{port}/media?tag=test in=stereo')
                check(tls_messages.get(timeout=4) == '/media?tag=test', 'TLS path/query')
                check(tls_messages.get(timeout=3) is None, 'legacy subprotocol changed')
                check(json.loads(tls_messages.get(timeout=3))['event'] == 'start', 'TLS start')
                check(isinstance(tls_messages.get(timeout=3), bytes), 'TLS audio')
                kill(u)
                saw_stop = False
                while True:
                    message = tls_messages.get(timeout=3)
                    if isinstance(message, tuple):
                        check(saw_stop and message[1] == 1000, 'TLS close'); break
                    if isinstance(message, str): saw_stop |= json.loads(message)['event'] == 'stop'
                server.shutdown(); th.join(timeout=3)
            print('PASS client WSS, URL query and legacy subprotocol')
        # Outage / backoff must not delay leg teardown by reconnect interval.
        u = leg(); api(f'uuid_ws_media {u} start ws://127.0.0.1:1/media')
        time.sleep(.1); t = time.monotonic(); kill(u)
        eventually(lambda: 'not_running' in api(f'uuid_ws_media {u} stats'))
        check(time.monotonic()-t < 2, 'hangup stalled in connect/backoff')
        eventually(lambda: json.loads(api('ws_media connections')) == [])
        if a.sip_port:
            # Repeat the marked probe after connection and call churn.
            for _ in range(2):
                asyncio.run(check_cadence(a, api, tmp))
            for codec, rate, ptime, channels in [('PCMU', 8000, 30, 1), ('PCMU', 8000, 20, 1),
                                                  ('L16', 16000, 20, 1),
                                                  ('L16', 48000, 10, 1), ('L16', 16000, 20, 2)]:
                u = str(uuid.uuid4()); legs.add(u)
                prefs = f'{codec}@{rate}h@{ptime}i@{channels}c'
                result = api(f'originate {{origination_uuid={u},originate_timeout=5,timer_name=soft,absolute_codec_string={prefs}}}'
                             f'sofia/media-test/4242@127.0.0.1:{a.sip_port} &playback({tone})')
                check(result.startswith('+OK'), (prefs, result))
                check(api(f'uuid_getvar {u} rtp_use_codec_channels') == str(channels), f'{prefs} channels')
                time.sleep(.2)  # let RTP and playback settle before opening the measured segment
                w, _ = ws_open()
                with w:
                    modes = ('read', 'write', 'mixed', 'stereo') if channels == 2 else ('stereo',)
                    for mode in modes:
                        tracks = 2 if mode == 'stereo' else 1
                        outer_start = rtp_media_packets(u, mode)
                        request(w, 'start', u, **{'in': mode})
                        fmt = event(w, 'start')['media_format']
                        check((fmt['sample_rate'], fmt['ptime'], fmt['channels']) == (rate, ptime, tracks), fmt)
                        # The RTP snapshots and WS events travel on different sockets.
                        # Bound the complete WS segment with both an inner and an
                        # outer packet interval, including PCM queued during ESL calls.
                        inner_start = rtp_media_packets(u, mode)
                        data = audio(w, 1)
                        inner_end = rtp_media_packets(u, mode)
                        request(w, 'stats', u)
                        stats = event(w, 'stats', pcm=data)
                        check(stats['frames_dropped'] == 0, (prefs, mode, stats))
                        request(w, 'stop', u)
                        event(w, 'stop', pcm=data)
                        outer_end = rtp_media_packets(u, mode)
                        samples = struct.unpack('<' + 'h' * (len(data)//2), data)
                        seconds = len(data) / (rate * 2 * tracks)
                        inner = (inner_end - inner_start) * ptime / 1000
                        outer = (outer_end - outer_start) * ptime / 1000
                        print(f'SIP {prefs} {mode}: PCM={seconds:.3f}s, '
                              f'RTP inner={inner:.3f}s outer={outer:.3f}s, '
                              f"queue trims={stats['frames_dropped']}", flush=True)
                        check(outer_start <= inner_start < inner_end <= outer_end and
                              inner - max(.1, .25 * inner) <= seconds <= outer + max(.1, .25 * outer),
                              (prefs, mode, 'PCM seconds', seconds, 'RTP bounds', inner, outer))
                        for offset in range(tracks):
                            track = samples[offset::tracks]
                            read = tone_amplitude(track, rate, 660)
                            write = tone_amplitude(track, rate, 440)
                            if mode == 'read' or (mode == 'stereo' and offset == 0):
                                check(read > max(500, write * 3), (prefs, mode, read, write))
                            elif mode == 'write' or mode == 'stereo':
                                check(write > max(500, read * 3), (prefs, mode, read, write))
                            else:
                                check(min(read, write) > 500, (prefs, mode, read, write))
                    if codec == 'PCMU' and ptime == 20:
                        request(w, 'start', u, **{'in': 'read'})
                        fmt = event(w, 'start')['media_format']
                        check(fmt['sample_rate'] == 8000, fmt)
                        audio(w, .2)
                        check('+OK' in api(f'uuid_media_reneg {u} =L16@16000h@20i'), 'SIP re-INVITE')
                        # Check every complete 20 ms of the old segment. A leaked
                        # 16 kHz 660 Hz tone would decode at 330 Hz under this start.
                        tail = bytearray()
                        deadline = time.monotonic() + 5
                        while True:
                            msg = w.recv(timeout=max(.01, deadline - time.monotonic()))
                            if isinstance(msg, str):
                                stopped = json.loads(msg)
                                break
                            tail.extend(msg)
                            check(time.monotonic() < deadline, 'old segment never stopped')
                        check(stopped['event'] == 'stop' and stopped['reason'] == 'media_format_changed'
                              and stopped['leg_uuid'] == u and 'id' not in stopped, stopped)
                        for offset in range(0, len(tail) - 319, 320):
                            samples = struct.unpack_from('<160h', tail, offset)
                            if max(samples) - min(samples) > 4000:
                                crossings = sum(x <= 0 < y for x, y in zip(samples, samples[1:]))
                                check(9 <= crossings <= 17, ('unexpected old-segment tone', crossings))
                        quiet(w)
                        request(w, 'start', u, **{'in': 'read'})
                        fmt = event(w, 'start')['media_format']
                        negotiated_ptime = int(api(f'uuid_getvar {u} rtp_use_codec_ptime'))
                        check((fmt['sample_rate'], fmt['ptime']) == (16000, negotiated_ptime), fmt)
                        audio(w, .2)
                        data = audio(w, .4)
                        samples = struct.unpack('<' + 'h' * (len(data)//2), data)
                        check(tone_amplitude(samples, 16000, 660) > 500, 'wrong pitch after rebind')
                        request(w, 'stop', u)
                        check(event(w, 'stop')['reason'] == 'requested', 'stop after re-INVITE')
                        print('PASS SIP format change, PCM boundary and same-connection rebind')
                kill(u)
                print(f'PASS SIP/RTP export {prefs}', flush=True)
        # A high-rate stream fills the socket much faster than an 8 kHz tap.
        # Observe actual queue drops while the client is paused.
        u = str(uuid.uuid4()); legs.add(u)
        check(api(f'originate {{origination_uuid={u},rate=48000}}null/load &playback({tone})').startswith('+OK'), '48k leg')
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048)
            sock.connect((target.hostname, target.port))
            w, cid = ws_open(sock=sock, max_queue=1, compression=None)
            with w:
                request(w, 'start', u, **{'in': 'stereo'})
                fmt = event(w, 'start')['media_format']
                check(fmt['sample_rate'] == 48000 and fmt['channels'] == 2, fmt)
                check(isinstance(w.recv(timeout=2), bytes), '48k stream silent')
                def drops_observed():
                    lines = api(f'uuid_ws_media {u} stats').splitlines()
                    stats = dict(line.replace(' ', '').split(':', 1) for line in lines)
                    check(int(stats['queued_bytes']) <= int(stats['max_queue_size']), stats)
                    return int(stats['frames_dropped']) > 0
                eventually(drops_observed, timeout=40)
                healthy, _ = ws_open()
                with healthy:
                    check(healthy.ping(b'alive').wait(2), 'slow reader stalled network thread')
                api(f'ws_media close {cid}')
                eventually(lambda: 'no_such_connection' in api(f'ws_media stats {cid}'), timeout=4)
        kill(u)
        # Concurrent API stop / hangup / connection close / stats must converge.
        for n in range(10):
            w, cid = ws_open(); u = leg(); request(w, 'start', u); event(w, 'start')
            with ThreadPoolExecutor(max_workers=4) as pool:
                commands = [f'uuid_ws_media {u} stop', f'uuid_kill {u}',
                            f'ws_media close {cid}', f'uuid_ws_media {u} stats']
                list(pool.map(api, commands))
            legs.discard(u)
            eventually(lambda: 'not_running' in api(f'uuid_ws_media {u} stats'))
            eventually(lambda: 'no_such_connection' in api(f'ws_media stats {cid}'))
            w.close()
        print('PASS slow-reader isolation and concurrent lifecycle operations')
        if a.unload_test:
            w, cid = ws_open(); u = leg(); request(w, 'start', u); event(w, 'start')
            check('+OK' in api('unload mod_ws_media'), 'unload')
            try:
                while True: w.recv(timeout=3)
            except ConnectionClosed:
                pass
            check(api(f'uuid_exists {u}') == 'true', 'unload hung up call'); kill(u)
            check('+OK' in api('load mod_ws_media'), 'reload')
            w, _ = ws_open(); w.close()
            print('PASS unload with active media and reload')
        if a.runtime_config:
            original = a.runtime_config.read_text()
            try:
                check('+OK' in api('unload mod_ws_media'), 'unload for queue sizing')
                a.runtime_config.write_text(original.replace('<param name="max-connections"',
                    '<param name="max-queue-size" value="1920"/><param name="drop-threshold" value="960"/>'
                    '<param name="max-connections"', 1))
                check('+OK' in api('load mod_ws_media'), 'load small queue')
                u = str(uuid.uuid4())
                legs.add(u)
                check(api(f'originate {{origination_uuid={u},rate=48000}}null/load &playback({tone})')
                      .startswith('+OK'), '48 kHz leg for queue sizing')
                w, cid = ws_open()
                with w:
                    request(w, 'start', u, 'too-big', **{'in': 'stereo'})
                    err = event(w, 'error')
                    check((err['id'], err['code'], err['required_queue_bytes']) ==
                          ('too-big', 'queue_too_small', 3840), err)
                    check(json.loads(api(f'ws_media stats {cid}'))['state'] == 'idle', 'binding leaked')
                    result = api(f'uuid_ws_media {u} start in=stereo')
                    check(result == '-ERR queue_too_small required_queue_bytes=3840', result)
                    check('not_running' in api(f'uuid_ws_media {u} stats'), 'failed start attached')
                    request(w, 'start', u, **{'in': 'write'})
                    fmt = event(w, 'start')['media_format']
                    check((fmt['sample_rate'], fmt['channels']) == (48000, 1), fmt)
                    check(len(w.recv(timeout=2)) == 1920, 'exactly one frame must fit')
                    request(w, 'stop', u)
                    event(w, 'stop')
                kill(u)
                print('PASS undersized queue, exact fit and reuse after rejection')
                check('+OK' in api('unload mod_ws_media'), 'unload for invalid config')
                a.runtime_config.write_text(original.replace('server.crt', 'missing.crt'))
                result = api('load mod_ws_media')
                check(api('module_exists mod_ws_media') == 'false', f'missing certificate accepted: {result}')
                check(api('module_exists mod_ws_media') == 'false', 'partial load survived')
            finally:
                a.runtime_config.write_text(original)
                check('+OK' in api('load mod_ws_media'), 'restore config')
            w, _ = ws_open(); w.close()
            print('PASS missing-certificate rejection and recovery')
        print(f'PASS {checks} checks, {a.cycles} reuse cycles per listener')
    finally:
        for u in tuple(legs):
            try: kill(u)
            except Exception: pass
