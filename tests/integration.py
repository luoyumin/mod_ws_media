#!/usr/bin/env python3
"""Opt-in integration suite against an ISOLATED FreeSWITCH instance.
Requires Python 3.10+, websockets>=14 and mod_loopback/mod_sndfile/mod_dptools.
Creates only its own loopback legs. --unload-test reloads the module, so never
point this suite at production. See tests/README.md.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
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
import tempfile
import threading
import time
import uuid
import wave
from pathlib import Path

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
p.add_argument('--cycles', type=int, default=30)
p.add_argument('--unload-test', action='store_true')
p.add_argument('--runtime-config', type=Path, help='Runner-owned isolated XML for failure tests')
a = p.parse_args()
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
    r = api(f'originate {{origination_uuid={u},originate_timeout=3,loopback_bowout=false}}loopback/app=playback:{tone} &echo()')
    check(r.startswith('+OK'), r)
    legs.add(u)
    return u


def kill(u):
    api(f'uuid_kill {u}')
    legs.discard(u)


def ws_open(url=None, token=None):
    url = url or a.ws_url
    extra = {'ssl': ssl.create_default_context(cafile=a.ca)} if url.startswith('wss:') else {}
    w = connect(url, subprotocols=['ws-media-v1'],
                additional_headers={'Authorization': f'Bearer {token or a.token}'},
                open_timeout=8, close_timeout=2, **extra)
    ready = json.loads(w.recv(timeout=3))
    check(ready['event'] == 'ready', ready)
    return w, ready['connection_id']


def request(w, action, u, ident='r1', **extra):
    w.send(json.dumps(dict(action=action, id=ident, leg_uuid=u, **extra)))


def event(w, name, timeout=3):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        msg = w.recv(timeout=max(.01, until-time.monotonic()))
        if isinstance(msg, str):
            j = json.loads(msg)
            check(j['event'] == name, j)
            return j
    raise AssertionError(name)


def audio(w, duration=.35):
    data = bytearray()
    end = time.monotonic() + duration
    while time.monotonic() < end:
        chunk = w.recv(timeout=2)
        check(isinstance(chunk, bytes), chunk)
        data.extend(chunk)
    return data


def quiet(w):
    try:
        v = w.recv(timeout=.08)
        raise AssertionError(f'data after stop: {v!r}')
    except TimeoutError:
        pass


with tempfile.TemporaryDirectory(prefix='ws-media-test-') as tmp:
    tone = Path(tmp) / 'tone.wav'
    with wave.open(str(tone), 'wb') as f:
        f.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        f.writeframes(b''.join(struct.pack('<h', int(10000 * math.sin(2*math.pi*440*n/8000)))
                             for n in range(8000)) * 120)
    try:
        check(api('module_exists mod_ws_media') == 'true', 'module not loaded')
        # Reject before any leg allocation.
        target = urllib.parse.urlparse(a.ws_url)
        with socket.create_connection((target.hostname, target.port), timeout=3) as sock:
            key = base64.b64encode(os.urandom(16)).decode()
            sock.sendall((f'GET {target.path} HTTP/1.1\r\nHost: {target.netloc}\r\n'
                          f'Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n'
                          'Sec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: ws-media-v1\r\n'
                          'Authorization: Bearer wrong-token\r\n\r\n').encode())
            status = sock.recv(2048).split(b'\r\n', 1)[0]
            check(b' 401 ' in status, status)
        with connect(a.ws_url, subprotocols=['ws-media-v1'],
                     additional_headers={'Authorization': f'Bearer {a.token}'}) as w:
            w.recv()
            w.send(['{"action":"sta', 'rt","id":"fragment","leg_uuid":"absent"}'])
            check(event(w, 'error')['code'] == 'no_such_leg', 'fragmented request')
            w.ping(b'health').wait(2)
            w.send('{invalid')
            check(event(w, 'error')['code'] == 'invalid_json', 'invalid JSON')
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
                    data = audio(w)
                    ch = start['media_format']['channels']
                    check(len(data) % (2*ch) == 0, 'sample alignment')
                    seconds = len(data)/(2*ch*start['media_format']['sample_rate'])
                    check(.2 < seconds < .7, f'not realtime: {seconds}')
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
                    request(w, 'stats', u)
                    check(event(w, 'stats')['frames_sent'] > 0, 'stats')
                    if mode in ('read', 'mixed'):
                        request(w, 'stop', u, 'stop')
                        check(event(w, 'stop')['id'] == 'stop', 'correlation')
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
                    if isinstance(m, str): got_stop |= json.loads(m)['event'] == 'stop'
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
        # Slow reader: other connections and administrative cleanup stay responsive.
        w, cid = ws_open(); u = leg(); request(w, 'start', u); event(w, 'start')
        w.socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
        time.sleep(1)
        healthy, _ = ws_open()
        with healthy:
            check(healthy.ping(b'alive').wait(2), 'slow reader stalled network thread')
        request(w, 'stats', u)
        stat = event(w, 'stats')
        check(stat['queued_bytes'] <= stat['max_queue_size'], 'unbounded PCM queue')
        api(f'ws_media close {cid}')
        eventually(lambda: 'no_such_connection' in api(f'ws_media stats {cid}'), timeout=3)
        w.close(); kill(u)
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
