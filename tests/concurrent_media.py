"""Opt-in load fixture invoked by run-integration.sh inside its isolated FS instance."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
import json
import math
import ssl
import struct
import time

from websockets.asyncio.client import connect


async def response(ws, name, *, allow_pcm=False):
    deadline = time.monotonic() + 5
    while True:
        msg = await asyncio.wait_for(ws.recv(), deadline - time.monotonic())
        if isinstance(msg, str):
            event = json.loads(msg)
            assert event['event'] == name, event
            return event
        assert allow_pcm, f'unexpected PCM before {name}'


def tone_energy_fraction(pcm, rate, channels, hz):
    # Fixture tones are 20 Hz apart, so a 50 ms window separates adjacent legs.
    # Compare spectral energy; counting crossings over silence biases the pitch.
    samples = struct.unpack('<' + 'h' * (len(pcm) // 2), pcm)[channels-1::channels]
    samples = samples[::rate // 8000]
    window = 400
    coefficient = 2 * math.cos(2 * math.pi * hz / 8000)
    tone_energy = energy = 0
    for i in range(0, len(samples) - window + 1, window):
        s1 = s2 = 0
        for value in samples[i:i+window]:
            energy += value * value
            s1, s2 = value + coefficient * s1 - s2, s1
        tone_energy += 2 * (s1*s1 + s2*s2 - coefficient*s1*s2) / window
    return tone_energy / energy if energy else 0


async def capture(ws, u, rate, frequency, seconds):
    mode, channels = ('stereo', 2) if rate == 48000 else ('write', 1)
    stride = 2 * channels
    started = time.monotonic()
    await ws.send(json.dumps(dict(action='start', id='begin', leg_uuid=u, **{'in': mode})))
    opened = await response(ws, 'start')
    fmt = opened['media_format']
    assert (opened['leg_uuid'], fmt['sample_rate'], fmt['channels']) == (u, rate, channels), opened
    block = await asyncio.wait_for(ws.recv(), 5)
    first_at = time.monotonic()
    assert isinstance(block, bytes) and block and len(block) % stride == 0
    byte_count = len(block)
    sample = bytearray()
    while time.monotonic() - first_at < seconds:
        block = await asyncio.wait_for(ws.recv(), 3)
        assert isinstance(block, bytes) and block and len(block) % stride == 0
        byte_count += len(block)
        if byte_count > rate * stride // 2 and len(sample) < rate * stride // 5:
            sample.extend(block)
    elapsed = time.monotonic() - first_at
    # Each leg has its own tone on the write track, including after socket reuse.
    fraction = tone_energy_fraction(sample, rate, channels, frequency)
    assert fraction > .75, (u, 'expected tone', frequency, 'fraction of signal energy', fraction)
    ratio = byte_count / (rate * stride * elapsed)
    assert .90 <= ratio <= 1.10, (u, 'PCM duration / wall time', ratio)
    await ws.send(json.dumps(dict(action='stats', id='stats', leg_uuid=u)))
    stats = await response(ws, 'stats', allow_pcm=True)
    assert stats['uuid'] == u, stats
    await ws.send(json.dumps(dict(action='stop', id='end', leg_uuid=u)))
    stopped = await response(ws, 'stop', allow_pcm=True)
    assert (stopped['leg_uuid'], stopped['id'], stopped['reason']) == (u, 'end', 'requested'), stopped
    return (first_at - started) * 1000, byte_count, ratio, stats['frames_dropped']


async def measure(a, api, calls):
    tls = ssl.create_default_context(cafile=a.ca)
    count = len(calls)
    total_drops = 0
    async with AsyncExitStack() as stack:
        sockets = []
        for i in range(count):
            secure = i % 2 == 1
            ws = await stack.enter_async_context(connect(
                a.wss_url if secure else a.ws_url, ssl=tls if secure else None,
                subprotocols=['ws-media-v1'], additional_headers={'Authorization': f'Bearer {a.token}'}))
            await response(ws, 'ready')
            sockets.append(ws)
        for phase in range(2):
            results = await asyncio.gather(*(capture(ws, *calls[(i + phase) % count], a.load_seconds)
                                             for i, ws in enumerate(sockets)))
            latencies = sorted(item[0] for item in results)
            quantiles = [round(latencies[math.ceil(count * p) - 1], 1) for p in (.5, .95, .99)]
            drops = sum(item[3] for item in results)
            total_drops += drops
            print(f'Round {phase + 1}: {count} streams, first PCM p50/p95/p99 ms {quantiles}, '
                  f'PCM bytes {sum(item[1] for item in results)}, queue drop operations {drops}, '
                  f'min audio/wall {min(item[2] for item in results):.3f}', flush=True)
            connections = json.loads(api('ws_media connections'))
            assert len(connections) == count and all(c['state'] == 'idle' for c in connections), connections
    return total_drops


def run(a, api, ids):
    calls = [(u, 48000 if i % 2 else 8000, 400 + i * 20) for i, u in enumerate(ids)]
    duration_ms = (a.load_seconds * 2 + 120) * 1000

    def originate(call):
        u, rate, frequency = call
        codec = 'L16@48000h@10i' if rate == 48000 else 'PCMU@8000h@20i'
        result = api(f'originate {{origination_uuid={u},originate_timeout=8,timer_name=soft,'
                     f'absolute_codec_string={codec}}}sofia/media-test/4242@127.0.0.1:{a.sip_port} '
                     f'&playback(tone_stream://%({duration_ms},0,{frequency}))')
        assert result.startswith('+OK'), result

    with ThreadPoolExecutor(max_workers=min(len(ids), 8)) as setup:
        list(setup.map(originate, calls))
    print(f'LOAD {len(ids)} simultaneous SIP calls, two {a.load_seconds}s rounds', flush=True)
    total_drops = asyncio.run(measure(a, api, calls))
    deadline = time.monotonic() + 3
    while json.loads(api('ws_media connections')):
        assert time.monotonic() < deadline, 'connections survived close'
        time.sleep(.025)
    assert total_drops == 0, f"{total_drops} queue drop operations across both rounds"
