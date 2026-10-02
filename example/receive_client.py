#!/usr/bin/env python3
"""Receive successive legs on one persistent WS/WSS connection.
Set WS_MEDIA_TOKEN. Requires websockets>=14. Each leg is captured until it ends,
or --seconds elapses; recordings use the sample rate/channels in its start.
"""
import argparse
import json
import os
from pathlib import Path
import ssl
import time
import wave
from websockets.sync.client import connect

p = argparse.ArgumentParser(description=__doc__)
p.add_argument('url')
p.add_argument('legs', nargs='+')
p.add_argument('--capture', choices=['read', 'write', 'mixed', 'stereo'], default='stereo')
p.add_argument('--seconds', type=float, default=0)
p.add_argument('--ca', help='CA file for WSS; default is the system trust store')
p.add_argument('--output', type=Path, default=Path('ws_media_recordings'))
a = p.parse_args()
token = os.environ.get('WS_MEDIA_TOKEN')
if not token:
    p.error('set WS_MEDIA_TOKEN')
kw = {'ssl': ssl.create_default_context(cafile=a.ca)} if a.url.startswith('wss://') else {}
a.output.mkdir(parents=True, exist_ok=True)
with connect(a.url, subprotocols=['ws-media-v1'], additional_headers={'Authorization': f'Bearer {token}'}, **kw) as ws:
    print(ws.recv())
    for index, leg in enumerate(a.legs):
        ws.send(json.dumps({'action': 'start', 'id': f'start-{index}', 'leg_uuid': leg, 'in': a.capture}))
        start = json.loads(ws.recv())
        if start['event'] != 'start':
            print(start)
            continue
        fmt = start['media_format']
        filename = a.output / f'{index}-' / 'audio.wav'
        filename.parent.mkdir(exist_ok=True)
        deadline = time.monotonic() + a.seconds if a.seconds > 0 else float('inf')
        with wave.open(str(filename), 'wb') as wav:
            wav.setparams((fmt['channels'], 2, fmt['sample_rate'], 0, 'NONE', 'not compressed'))
            while True:
                if time.monotonic() >= deadline:
                    ws.send(json.dumps({'action': 'stop', 'id': f'stop-{index}', 'leg_uuid': leg}))
                    deadline = float('inf')
                try:
                    msg = ws.recv(timeout=.5)
                except TimeoutError:
                    continue
                if isinstance(msg, bytes):
                    wav.writeframes(msg)
                else:
                    event = json.loads(msg)
                    print(event)
                    if event['event'] == 'stop':
                        break
        print(filename)
