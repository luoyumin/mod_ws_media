"""Opt-in Linux WSS benchmark. Run through tests/weaknet/run.sh."""
import asyncio
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
import json
import math
import os
from pathlib import Path
import ssl
import subprocess
import time
import uuid

import numpy as np
from websockets.asyncio.client import connect


RATE = 16000
TRACE = np.dtype([('ns', '=u8'), ('leg', '=u4'), ('first', '=u4'), ('samples', '=u4'), ('reserved', '=u4')])
CLOCK = time.monotonic_ns


def link_counters():
    qdiscs = json.loads(subprocess.check_output(['tc', '-s', '-j', 'qdisc', 'show', 'dev', 'lo']))
    netem = {q['handle']: q for q in qdiscs if q['kind'] == 'netem'}
    assert set(netem) == {'10:', '20:'}, netem
    tcp = [s.split() for s in Path('/proc/net/snmp').read_text().splitlines() if s.startswith('Tcp:')]
    retrans = int(tcp[1][tcp[0].index('RetransSegs')])
    return netem, retrans


def quantiles(delays, counts):
    order = np.argsort(delays)
    cumulative = np.cumsum(counts[order])
    ranks = [math.ceil(p * cumulative[-1]) for p in (.95, .99)]
    selected = order[np.searchsorted(cumulative, ranks)]
    return [round(float(ns) / 1e6, 2) for ns in delays[selected]]


def summarize(frames, spans, start, end):
    # Each row in the ledger covers one successful capture. Count the entire
    # common capture window, including gaps at either edge and sub-frame gaps.
    assert np.all(np.diff(frames['ns'].astype(np.int64)) >= 0)
    assert np.array_equal(frames['first'][1:], (frames['first'] + frames['samples'])[:-1])
    window = frames[(frames['ns'] >= start) & (frames['ns'] < end)]
    assert len(window) and np.all(window['samples'] == 320)
    first = int(window['first'][0])
    stop = int(window['first'][-1] + window['samples'][-1])
    assert spans and spans[0][0] < first and spans[-1][1] > stop, 'window not bracketed at receiver'
    received = np.zeros(stop - first, dtype=np.int64)
    for lo, hi, ns in spans:
        lo, hi = max(lo, first), min(hi, stop)
        if lo < hi:
            received[lo-first:hi-first] = ns
    captured = np.repeat(window['ns'].astype(np.int64), window['samples'])
    ok = received != 0
    latency = received[ok] - captured[ok]
    assert len(latency) and np.all(latency >= 0)
    delays, weights = np.unique(latency, return_counts=True)
    edges = np.flatnonzero(np.diff(np.r_[False, ~ok, False]))
    longest = int(max(edges[1::2] - edges[::2], default=0))
    duration = (end - start) / 1e9
    assert .95 <= len(ok) / (RATE * duration) <= 1.05, 'capture clock stalled'
    row = dict(samples=len(ok), missing=int((~ok).sum()), longest_gap_ms=1000 * longest / RATE,
               p95_p99_ms=quantiles(delays, weights))
    return row, delays, weights


async def event(ws, name):
    msg = json.loads(await asyncio.wait_for(ws.recv(), 10))
    assert msg['event'] == name, msg
    return msg


async def receive(ws, leg, spans):
    previous = 0
    async for msg in ws:
        now = CLOCK()  # Immediately after a full, decrypted message reaches the application.
        if isinstance(msg, str):
            stopped = json.loads(msg)
            assert stopped['event'] == 'stop' and stopped['reason'] == 'requested', stopped
            return
        assert msg and len(msg) % 4 == 0
        marks = np.frombuffer(msg, dtype='<u4')
        assert np.all(marks >> 24 == leg), 'cross-leg or unmarked PCM'
        indices = (marks & 0xffffff).astype(np.int32)
        diff = np.diff(indices)
        assert indices[0] >= previous and np.all(diff > 0), 'duplicate or reordered PCM'
        i = 0
        for j in np.flatnonzero(diff != 1) + 1:
            spans.append((int(indices[i]), int(indices[j-1]) + 1, now))
            i = j
        previous = int(indices[-1]) + 1
        spans.append((int(indices[i]), previous, now))
    raise AssertionError('connection ended during capture')


async def measure(a, api, calls):
    tls = ssl.create_default_context(cafile=a.ca)
    spans = defaultdict(list)
    trace = Path(os.environ['WEAKNET_TRACE'])
    async with AsyncExitStack() as stack:
        sockets, readers = [], []
        async def open_socket():
            ws = await stack.enter_async_context(connect(
                a.wss_url, host='127.0.0.1', port=18443, ssl=tls, compression=None,
                subprotocols=['ws-media-v1'], additional_headers={'Authorization': f'Bearer {a.token}'}))
            await event(ws, 'ready')
            return ws

        for batch in range(0, len(calls), 8):
            sockets.extend(await asyncio.gather(*(open_socket() for _ in calls[batch:batch+8])))

        async def start_capture(leg, ws, call):
            await ws.send(json.dumps(dict(action='start', id='start', leg_uuid=call, **{'in': 'stereo'})))
            opened = await event(ws, 'start')
            fmt = opened['media_format']
            assert opened['leg_uuid'] == call and (fmt['sample_rate'], fmt['channels'], fmt['ptime']) == (RATE, 2, 20)
            readers.append(asyncio.create_task(receive(ws, leg, spans[leg])))

        await asyncio.gather(*(start_capture(i, ws, u) for i, (ws, u) in enumerate(zip(sockets, calls), 1)))
        try:
            await asyncio.sleep(4)
            assert all(spans[i] for i in range(1, len(calls) + 1)), 'warm-up missing a leg'
            before, retrans_before = link_counters()
            start = CLOCK()
            end = start + int(a.load_seconds * 1e9)
            rtts = []

            async def ping(ws):
                pong = await ws.ping()
                return 1000 * await asyncio.wait_for(pong, 10)

            # Sample application RTT on rotating active sockets during the fixed window.
            n = 0
            while CLOCK() + 2_000_000_000 < end:
                rtts.extend(await asyncio.gather(*(ping(sockets[(n+i) % len(calls)])
                                                   for i in range(min(8, len(calls))))))
                n += 8
                await asyncio.sleep(1)
            await asyncio.sleep(max(0, (end - CLOCK()) / 1e9))
            after, retrans_after = link_counters()
            # Keep receiving until every leg has crossed the final source index
            # of the window. A fixed drain time would bias slow TCP streams.
            await asyncio.sleep(.1)
            ledger = np.fromfile(trace, dtype=TRACE)
            window = ledger[(ledger['ns'] >= start) & (ledger['ns'] < end)]
            targets = {leg: int(max(window['first'][window['leg'] == leg])) + 320 for leg in spans}
            deadline = time.monotonic() + 30
            while any(spans[leg][-1][1] <= target for leg, target in targets.items()):
                for task in readers:
                    if task.done():
                        task.result()
                        raise AssertionError('stream ended while draining')
                assert time.monotonic() < deadline, '30 s drain expired with undelivered window'
                await asyncio.sleep(.05)
            # Snapshot after the window, through the unshaped management socket.
            # Queue trims are operation counts over the subscription's lifetime.
            def queue_stats(call):
                lines = api(f'uuid_ws_media {call} stats').splitlines()
                stats = dict(line.replace(' ', '').split(':', 1) for line in lines)
                return int(stats['frames_dropped']), int(stats['max_queue_size'])

            stats = await asyncio.gather(*(asyncio.to_thread(queue_stats, u) for u in calls))
            await asyncio.gather(*(ws.send(json.dumps(dict(action='stop', id='stop', leg_uuid=u))) for ws, u in zip(sockets, calls)))
            await asyncio.wait_for(asyncio.gather(*readers), 15)
            await asyncio.gather(*(ws.close() for ws in sockets))
        finally:
            for task in readers:
                task.cancel()
            await asyncio.gather(*readers, return_exceptions=True)

    deadline = time.monotonic() + 10
    while connections := json.loads(await asyncio.to_thread(api, 'ws_media connections')):
        assert time.monotonic() < deadline, ('connections survived close', connections)
        await asyncio.sleep(.05)
    frames = np.fromfile(trace, dtype=TRACE)
    legs, delays, weights = {}, [], []
    for leg in range(1, len(calls) + 1):
        row, values, counts = summarize(frames[frames['leg'] == leg], spans[leg], start, end)
        row['queue_trim_ops'] = stats[leg - 1][0]
        legs[leg] = row
        delays.append(values)
        weights.append(counts)
    total = sum(r['samples'] for r in legs.values())
    missing = sum(r['missing'] for r in legs.values())
    link = {k: {field: after[k][field] - q[field] for field in ('packets', 'drops')}
            for k, q in before.items()}
    loss = float(os.environ['WEAKNET_LOSS'])
    for counters in link.values():
        assert counters['packets'] > 0 and (counters['drops'] > 0) == (loss > 0), counters
    profile = os.environ['WEAKNET_PROFILE']
    if profile == 'clean':
        assert missing == 0, f'{missing} samples missing on clean control'
    rtt = np.percentile(rtts, [50, 95]).round(2).tolist()
    nominal_rtt = 2000 * before['10:']['options'].get('delay', {}).get('delay', 0)
    assert rtt[0] >= nominal_rtt * .65, (rtt, nominal_rtt)
    queue_bytes = int(os.environ.get('LOAD_QUEUE_BYTES', '8192'))
    assert all(cap == queue_bytes for _, cap in stats), stats
    result = dict(
        profile=profile, legs=len(calls), seconds=a.load_seconds,
        queue_bytes=queue_bytes, queue_trim_ops=sum(n for n, _ in stats),
        samples=total, missing=missing, affected_legs=sum(r['missing'] > 0 for r in legs.values()),
        longest_gap_ms=max(r['longest_gap_ms'] for r in legs.values()),
        p95_p99_ms=quantiles(np.concatenate(delays), np.concatenate(weights)),
        worst_leg_p99_ms=max(r['p95_p99_ms'][1] for r in legs.values()),
        rtt_p50_p95_ms=rtt, link=link, tcp_retrans=retrans_after - retrans_before,
    )
    print('WEAKNET ' + json.dumps(result), flush=True)
    (trace.parent / 'results.json').write_text(json.dumps(dict(**result, per_leg=legs, qdisc=before), indent=2) + '\n')


def run(a, api):
    assert 4 <= a.load_seconds <= 180, 'use a 4..180 s window'
    calls = [str(uuid.uuid4()) for _ in range(a.load_legs)]

    def originate(args):
        leg, call = args
        answer = api(f'originate {{origination_uuid={call},weaknet_leg={leg},originate_timeout=8,'
                     f'absolute_codec_string=L16@16000h@20i}}sofia/media-test/4242@127.0.0.1:{a.sip_port} &echo()')
        assert answer.startswith('+OK'), answer

    with ThreadPoolExecutor(max_workers=8) as pool:
        try:
            list(pool.map(originate, enumerate(calls, 1)))
            asyncio.run(measure(a, api, calls))
        finally:
            list(pool.map(lambda u: api(f'uuid_kill {u}'), calls))
