"""Time-stamped, sample-identifiable RTP for the isolated pause/resume benchmark."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from copy import copy
import json
import math
import os
import re
import socket
import struct
import ssl
import time
import wave
from pathlib import Path
import uuid
from urllib.parse import urlsplit

from websockets.asyncio.client import connect


RATE = 48000
PACKET = 480  # 10 ms of mono L16. The tap exports read and write interleaved.
PAIRS = PACKET // 2
CLOCK = time.monotonic
LIVE = .050
STABLE = .500


class SipPeer(asyncio.DatagramProtocol):
    """Answer the runner's single loopback Sofia call and advertise our RTP port."""
    def __init__(self, rtp_port):
        self.rtp_port = rtp_port
        self.offer = asyncio.get_running_loop().create_future()

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, peer):
        method = data.split(b' ', 1)[0]
        if method not in (b'INVITE', b'BYE'):
            return
        headers, body = data.decode().split('\r\n\r\n', 1)
        fields = dict(line.split(':', 1) for line in headers.split('\r\n')[1:])
        response = ['SIP/2.0 200 OK']
        for name in ('Via', 'From', 'To', 'Call-ID', 'CSeq'):
            value = fields[name]
            if name == 'To' and ';tag=' not in value:
                value += ';tag=pause-test'
            response.append(f'{name}:{value}')
        sdp = ''
        if method == b'INVITE':
            pt = int(re.search(r'^a=rtpmap:(\d+) L16/48000(?:/1)?\s*$', body, re.M | re.I)[1])
            dest = int(re.search(r'^m=audio (\d+) ', body, re.M)[1])
            if not self.offer.done():
                self.offer.set_result((pt, dest))
            sdp = (f'v=0\r\no=fixture 1 1 IN IP4 127.0.0.1\r\ns=fixture\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n'
                   f'm=audio {self.rtp_port} RTP/AVP {pt}\r\na=rtpmap:{pt} L16/48000\r\na=ptime:10\r\na=sendrecv\r\n')
            port = self.transport.get_extra_info('sockname')[1]
            response.extend([f'Contact: <sip:fixture@127.0.0.1:{port}>', 'Content-Type: application/sdp'])
        response.append(f'Content-Length: {len(sdp)}')
        self.transport.sendto(('\r\n'.join(response) + '\r\n\r\n' + sdp).encode(), peer)


async def send_rtp(sock, offer, sent):
    pt, port = await offer
    dest = ('127.0.0.1', port)
    origin = CLOCK()
    n = 0
    while True:
        await asyncio.sleep(max(0, origin + n * PACKET / RATE - CLOCK()))
        # Every pair of samples identifies both its packet and its offset. Queue
        # trimming can split RTP packets and WS messages can contain several.
        payload = b''.join(struct.pack('!hh', 1000 + i, -1000 - n) for i in range(PAIRS))
        packet = struct.pack('!BBHII', 0x80, pt, n % 65536, n * PACKET, 0x56781234) + payload
        sent.append(CLOCK())
        sock.sendto(packet, dest)
        n += 1


class Timeline:
    def __init__(self, sent, observed=None, channels=2):
        self.pair_format = struct.Struct('<hh' if channels == 1 else '<h2xh2x')
        self.observed = observed
        self.sent = sent
        self.last = None
        self.missing = 0
        self.filler = 0

    def receive(self, pcm, now):
        assert isinstance(pcm, bytes) and pcm and len(pcm) % self.pair_format.size == 0, 'unexpected PCM sample pair'
        first = None
        for x, y in self.pair_format.iter_unpack(pcm):
            if (x, y) in ((0, 0), (-1, -1)):
                self.filler += 1
                continue
            offset, packet = x - 1000, -1000 - y
            assert 0 <= offset < PAIRS and 0 <= packet < len(self.sent), ('invalid marker', x, y)
            index = packet * PAIRS + offset
            if self.observed is not None:
                self.observed.add(index)
            if self.last is not None:
                assert index > self.last, ('reordered or duplicated source audio', self.last, index)
                self.missing += index - self.last - 1
            self.last = index
            if first is None:
                first = packet
        return None if first is None else now - self.sent[first]


async def read_audio(ws, timeline):
    deadline = CLOCK() + 3
    while True:
        msg = await asyncio.wait_for(ws.recv(), deadline - CLOCK())
        now = CLOCK()
        age = timeline.receive(msg, now)
        if age is not None:
            return now, age


def p95(values):
    return sorted(values)[math.ceil(.95 * len(values)) - 1]


async def trial(a, api, u, sent, pause, receive_buffer):
    url = urlsplit(a.ws_url)
    timeline = Timeline(sent)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if receive_buffer:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, receive_buffer)
        sock.setblocking(False)
        await asyncio.get_running_loop().sock_connect(sock, (url.hostname, url.port))
        async with connect(a.ws_url, sock=sock, subprotocols=['ws-media-v1'], max_queue=None,
                           compression=None, additional_headers={'Authorization': f'Bearer {a.token}'}) as ws:
            assert json.loads(await asyncio.wait_for(ws.recv(), 3))['event'] == 'ready'
            await ws.send(json.dumps(dict(action='start', id='start', leg_uuid=u, **{'in': 'stereo'})))
            start = json.loads(await asyncio.wait_for(ws.recv(), 3))
            assert start.get('event') == 'start', start
            fmt = start['media_format']
            assert (fmt['sample_rate'], fmt['channels'], fmt['ptime']) == (RATE, 2, 10), fmt

            def stats():
                raw = api(f'uuid_ws_media {u} stats')
                return dict(line.replace(' ', '').split(':', 1) for line in raw.splitlines())

            before = await asyncio.to_thread(stats)
            until = CLOCK() + .5
            while CLOCK() < until:
                await read_audio(ws, timeline)
            baseline_missing = timeline.missing
            baseline = []
            until = CLOCK() + 1
            while CLOCK() < until:
                _, age = await read_audio(ws, timeline)
                baseline.append(age)
            assert p95(baseline) < LIVE, ('baseline already outside live budget', p95(baseline))
            assert timeline.missing == baseline_missing, 'audio already missing during baseline'
            previous = timeline.last
            missing, filler = timeline.missing, timeline.filler
            # Plain WS on loopback: stop actual transport reads and application
            # consumption. The producer and its independent RTP clock keep running.
            ws.transport.pause_reading()
            sent_before_pause = len(sent)
            paused = CLOCK()
            await asyncio.sleep(pause)
            resumed = CLOCK()
            packets_during_pause = len(sent) - sent_before_pause
            ws.transport.resume_reading()
            now, first_age = await read_audio(ws, timeline)
            age, stable_since, last_time = first_age, None, now
            post = []
            while now - resumed < 15:
                if age > LIVE or now - last_time > LIVE:
                    stable_since = None
                    post.clear()
                if age <= LIVE:
                    if stable_since is None:
                        stable_since = now
                    post.append(age)
                    if now - stable_since >= STABLE:
                        break
                last_time = now
                now, age = await read_audio(ws, timeline)
            else:
                raise AssertionError('receiver did not recover within 15 seconds')
            assert timeline.last > previous and len(post) > 1
            assert abs(packets_during_pause * PACKET / RATE - (resumed - paused)) < .050, 'source stalled'
            after = await asyncio.to_thread(stats)
            await ws.send(json.dumps(dict(action='stop', id='stop', leg_uuid=u)))
            while True:
                msg = await asyncio.wait_for(ws.recv(), 3)
                if isinstance(msg, str):
                    assert json.loads(msg)['event'] == 'stop', msg
                    break
            return dict(queue_bytes=int(after['max_queue_size']), requested_s=pause,
                        socket_rcvbuf=sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF),
                        source_packets=packets_during_pause, paused_ms=round(1000 * (resumed-paused), 1),
                        before_p95_ms=round(1000 * p95(baseline), 1),
                        first_age_ms=round(1000 * first_age, 1),
                        catchup_ms=round(1000 * (stable_since-resumed), 1),
                        live_p95_ms=round(1000 * p95(post), 1),
                        missing_ms=round(2000 * (timeline.missing-missing) / RATE, 3),
                        filler_ms=round(2000 * (timeline.filler-filler) / RATE, 3),
                        drop_ops=int(after['frames_dropped'])-int(before['frames_dropped']))


@asynccontextmanager
async def marked_call(api, u):
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rtp:
        rtp.bind(('127.0.0.1', 0))
        sip, peer = await loop.create_datagram_endpoint(lambda: SipPeer(rtp.getsockname()[1]),
                                                      local_addr=('127.0.0.1', 0))
        sent = []
        source = asyncio.create_task(send_rtp(rtp, peer.offer, sent))
        try:
            port = sip.get_extra_info('sockname')[1]
            result = await asyncio.to_thread(api, f'originate {{origination_uuid={u},originate_timeout=6,'
                                             f'absolute_codec_string=L16@48000h@10i}}'
                                             f'sofia/media-test/fixture@127.0.0.1:{port} &echo()')
            assert result.startswith('+OK'), result
            await asyncio.sleep(.5)
            yield sent
        finally:
            try:
                await asyncio.to_thread(api, f'uuid_kill {u}')
            finally:
                source.cancel()
                with suppress(asyncio.CancelledError):
                    await source
                sip.close()


async def check_cadence(a, api, directory, mode='stereo'):
    channels = 1 if mode == 'read' else 2
    u = str(uuid.uuid4())
    url = a.wss_url or a.ws_url
    tls = {'ssl': ssl.create_default_context(cafile=a.ca)} if url.startswith('wss:') else {}
    async with marked_call(api, u) as sent, connect(
            url, subprotocols=['ws-media-v1'], compression=None,
            additional_headers={'Authorization': f'Bearer {a.token}'}, **tls) as ws:
        assert json.loads(await asyncio.wait_for(ws.recv(), 3))['event'] == 'ready'
        reference = Path(directory) / f'{u}.wav'
        assert '+OK' in await asyncio.to_thread(api, f'uuid_setvar_multi {u} RECORD_STEREO=true;RECORD_MIN_SEC=0')
        assert '+OK' in await asyncio.to_thread(api, f'uuid_record {u} start {reference}')
        await ws.send(json.dumps(dict(action='start', id='clock', leg_uuid=u, **{'in': mode})))
        start = json.loads(await asyncio.wait_for(ws.recv(), 3))
        assert start['event'] == 'start', start
        fmt = start['media_format']
        assert (fmt['sample_rate'], fmt['channels'], fmt['ptime']) == (RATE, channels, 10), fmt
        observed = set()
        timeline = Timeline(sent, observed, channels)
        warmup = CLOCK() + .5
        while CLOCK() < warmup:
            await read_audio(ws, timeline)
        first, missing = timeline.last, timeline.missing
        started = CLOCK()
        while CLOCK() - started < 2:
            await read_audio(ws, timeline)
        elapsed = CLOCK() - started
        gaps = timeline.missing - missing
        received = (timeline.last - first - gaps) * 2 / RATE
        await asyncio.sleep(.1)  # include the end of the measured window in the native WAV
        assert '+OK' in await asyncio.to_thread(api, f'uuid_record {u} stop {reference}')
        stats = await asyncio.to_thread(api, f'uuid_ws_media {u} stats')
        native_marks = set()
        with wave.open(str(reference), 'rb') as wav:
            assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (RATE, 2, 2), wav.getparams()
            Timeline(sent, native_marks).receive(wav.readframes(wav.getnframes()), CLOCK())
        assert min(native_marks) <= first and max(native_marks) >= timeline.last, 'native WAV did not bracket capture'
        reference_marks = {i for i in native_marks if first < i <= timeline.last}
        native_gaps = timeline.last - first - len(reference_marks)
        extra_gaps = len(reference_marks - observed)
        print(f'Independent RTP clock ({mode}): received={received:.3f}s in {elapsed:.3f}s, '
              f'missing={gaps * 2} source samples, native missing={native_gaps * 2}, '
              f'native samples absent from WSS={extra_gaps * 2}', flush=True)
        print(stats, flush=True)
        counters = dict(line.replace(' ', '').split(':', 1) for line in stats.splitlines())
        assert int(counters['frames_dropped']) == 0, 'module trimmed the loopback PCM queue'
        assert .75 < received / elapsed < 1.25, 'marked RTP capture cadence'
        assert extra_gaps == 0, 'WSS omitted marked RTP samples present in the native FreeSWITCH recording'



async def measure(a, api, u):
    async with marked_call(api, u) as sent:
        receive_buffer = int(os.environ.get('PAUSE_RCVBUF', '0'))
        rounds = ((2, 8),) if a.load_legs else ((0, .25, 2, 8), (.25, 2, 8), (.25, 2, 8))
        for trial_no, pauses in enumerate(rounds, 1):
            for pause in pauses:
                row = await trial(a, api, u, sent, pause, receive_buffer)
                print('PAUSE ' + json.dumps(dict(trial=trial_no, **row)), flush=True)


def run(a, api):
    u = str(uuid.uuid4())
    if not a.load_legs:
        asyncio.run(measure(a, api, u))
        return

    from concurrent_media import run as run_background
    others = {str(uuid.uuid4()) for _ in range(a.load_legs - 1)}
    background_args = copy(a)
    background_args.load_seconds = max(30, a.load_seconds)  # Both pauses fit before the pool rotates.

    def streaming():
        return {c['leg_uuid']: c['frames_sent'] for c in json.loads(api('ws_media connections'))
                if c.get('leg_uuid') in others and c['state'] == 'bound' and c['frames_sent']}

    try:
        with ThreadPoolExecutor(1) as pool:
            background = pool.submit(run_background, background_args, api, sorted(others))
            deadline = CLOCK() + 40
            while len(before := streaming()) != len(others):
                if background.done():
                    background.result()
                    raise AssertionError('background capture ended before probe')
                assert CLOCK() < deadline, 'background legs never became active'
                time.sleep(.05)
            asyncio.run(measure(a, api, u))
            after = streaming()
            assert after.keys() == before.keys() and all(after[k] > before[k] for k in others), after
            print(f'PASS {len(others)} other active legs continued streaming over the two pauses', flush=True)
            background.result()
    finally:
        for leg in others:
            api(f'uuid_kill {leg}')
