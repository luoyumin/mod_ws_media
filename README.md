# mod_ws_media

[![CI](https://github.com/luoyumin/mod_ws_media/actions/workflows/ci.yml/badge.svg)](https://github.com/luoyumin/mod_ws_media/actions/workflows/ci.yml)

A FreeSWITCH module that **taps a call leg's audio and streams it to an external
service over a WebSocket** in real time. The audio is decoded **L16 PCM**, so the
server never deals with the RTP codec. Built for real-time ASR / transcription,
recording, and audio analytics.

**Development branch:** client and server transports use libwebsockets + OpenSSL.
Existing outbound capture remains tap-only. New inbound WS/WSS listeners allow a
trusted client to select a leg, receive its audio, and reuse the same connection
for another leg after the first stops. One active leg per connection; no audio
injection, pause/resume or multiplexing.

See [server protocol](docs/SERVER_PROTOCOL.md), [architecture](docs/DESIGN.md)
and [integration tests](tests/README.md). See [validation scope](docs/VALIDATION.md)
for measured checks and remaining limits. This branch has not been released.

---

## Features

- **Fork/copy a leg's audio out** over one WebSocket connection per leg —
  completely non-intrusive to the call.
- **Per-call configuration** — target URL, capture mode, role and metadata are
  set per call (command args / channel variables); the global config is only
  defaults.
- **Capture modes** (`in=`):
  - `read` — this leg's own party (its mic; what it *says*) — mono, "self"
  - `write` — the far party (what this leg *hears*) — mono, "peer"
  - `mixed` — both parties summed into one mono channel
  - `stereo` — both parties separated: **left = read (self), right = write
    (peer)** — natural speaker separation
- **Codec-agnostic** — media-bug audio is always decoded L16, so it works the
  same for PCMU/PCMA/G.722/Opus. Sample rate is the channel's native rate.
- **Graceful degradation** — automatic reconnect in client mode, and a recoverable *bypass*
  mode (the call continues untouched when the backend is unreachable).
- **TLS** (`wss://`) with optional certificate verification and SNI.
- **Observability** — FreeSWITCH CUSTOM events for start/stop/connect/error.

## How it works

The module attaches a FreeSWITCH media bug (stream tap) to the leg. In the
`READ` callback (`WRITE` for a write-only tap) it pulls decoded, already-synchronized L16 frames via
`switch_core_media_bug_read` and streams them to the WebSocket server. Direction
semantics (fixed by FreeSWITCH, verified by live test):

- **READ** = the party on this leg (its microphone) — what the leg *says* → "self".
- **WRITE** = the far party (what the leg *hears*) → "peer".
- In `stereo`: **left = read (self), right = write (peer)**.

Routing is intentionally kept out of the module: it is a faithful per-leg pipe.

## Requirements

- FreeSWITCH **1.10.x** (headers to build against).
- OpenSSL (libssl + libcrypto).
- libwebsockets **4.3.x** development headers/library, built with client, server
  and OpenSSL support; async DNS is recommended (see architecture limitations).
- A C compiler + `make`; `pkg-config` recommended.

The channel must have a **real media path** — the media bug cannot attach to a
channel in `bypass_media`/`proxy_media` mode or one that is only `park`ed. Use
`echo`, `playback`, `bridge`, etc.

## Build & install

### Out-of-tree, against an installed FreeSWITCH (recommended)

```bash
make
sudo make install          # mod_ws_media.so -> module dir; ws_media.conf.xml -> autoload_configs (if absent)
```

Point at a specific FreeSWITCH prefix if pkg-config isn't set up:

```bash
make              FREESWITCH_PATH=/usr/local/freeswitch
sudo make install FREESWITCH_PATH=/usr/local/freeswitch
```

On **macOS** with Homebrew OpenSSL:

```bash
export PKG_CONFIG_PATH="$(brew --prefix openssl@3)/lib/pkgconfig:$PKG_CONFIG_PATH"
make
```

### In-tree, like the bundled modules

```bash
scripts/install-to-fs-source.sh /path/to/freeswitch
cd /path/to/freeswitch
# Configure and build FreeSWITCH as usual. On an already built tree:
make mod_ws_media
sudo make mod_ws_media-install
```

The script registers the module in `modules.conf` and copies its sources,
Makefile and sample configuration. The build uses the configured FreeSWITCH
tree's headers and installation paths. OpenSSL and libwebsockets development
files must be discoverable via pkg-config.

## Load

```bash
fs_cli -x "load mod_ws_media"        # or: reload mod_ws_media
fs_cli -x "module_exists mod_ws_media"   # -> true
```

## Try it locally

A zero-dependency example server lives in [`example/echo_server.py`](example/echo_server.py)
(pure stdlib — no `pip install`). It accepts the tap, prints the `start` frame,
and writes the streamed audio to a playable WAV:

```bash
python3 example/echo_server.py            # listens on ws://0.0.0.0:8080/
```

Then point a live call at it (needs a real media path — see Requirements):

```bash
uuid_ws_media <uuid> start ws://127.0.0.1:8080/media in=stereo role=agent
# ...talk, then hang up...
# -> ws_media_recordings/<call_id>_<port>.wav  (stereo: left=self, right=peer)
```

## Usage

### Dialplan app

```xml
<action application="ws_media_start" data="ws://127.0.0.1:8080/media in=stereo role=agent"/>
<!-- ... call proceeds ... -->
<action application="ws_media_stop"/>
```

### API (on a live call)

```bash
uuid_ws_media <uuid> start ws://127.0.0.1:8080/media in=stereo role=agent call_id=abc123
uuid_ws_media <uuid> stop
uuid_ws_media <uuid> stats
```

`stats` prints the live counters for that leg. `frames_dropped` is the one to
watch: it grows when queued audio must be trimmed or a captured frame cannot
fit the configured queue. It counts drop operations, not exact lost 20ms frames.

```
state          : connected        # connected | reconnecting | bypass
uptime_sec     : 42
retry_count    : 0
frames_sent    : 2100
frames_dropped : 0
bytes_sent     : 33600000
queued_bytes   : 640
max_queue_size : 8192
```

### Channel variables (dialplan-friendly)

```
uuid_setvar <uuid> ws_media_url     ws://127.0.0.1:8080/media
uuid_setvar <uuid> ws_media_in      stereo
uuid_setvar <uuid> ws_media_role    agent
uuid_setvar <uuid> ws_media_call_id abc123
uuid_setvar <uuid> ws_media_meta    {"tenant":"t1"}
uuid_ws_media <uuid> start
```

### Parameters

| Command arg | Channel variable | Meaning | Default |
|---|---|---|---|
| `ws://…` / `wss://…` | `ws_media_url` | Target URL (host/port/path) | conf `ws-host/port/path` |
| `in=read\|write\|mixed\|stereo` | `ws_media_in` | Capture mode | `read` |
| `role=…` | `ws_media_role` | Role label of this leg (into the `start` frame) | `self` |
| `call_id=…` | `ws_media_call_id` | Your business id (into the `start` frame) | the leg's FS uuid |
| — | `ws_media_meta` | Arbitrary JSON passed through to the server | `{}` |

## Wire protocol

On connect the module sends one JSON **text** frame, then streams **binary** L16
PCM. (Full/target protocol incl. injection is specified in
[`docs/DESIGN.md`](docs/DESIGN.md).)

```json
{
  "event": "start",
  "version": "1",
  "call_id": "abc123",
  "leg_uuid": "<freeswitch channel uuid>",
  "attach_mode": "tap",
  "media_format": { "encoding": "L16", "sample_rate": 8000, "channels": 2, "ptime": 20 },
  "capture": {
    "mode": "stereo",
    "tracks": [
      { "ch": 0, "source": "read",  "role": "agent" },
      { "ch": 1, "source": "write", "role": "peer" }
    ]
  },
  "custom": { "tenant": "t1" }
}
```

In outbound mode the module ends a capture with a matching `stop` and then a WebSocket
**Close** frame with status `1000`:

```json
{ "event": "stop", "version": "1", "call_id": "abc123", "leg_uuid": "…", "reason": "call_ended" }
```

A normal stop ends this export. Outbound mode retains `call_ended` for both
hangup and an explicit FreeSWITCH stop. A media format change ends the export
with `media_format_changed`. An application can start a new export for the
still-live leg. An abrupt loss of the connection leaves the capture incomplete.
A server may
also close first — send a Close frame and the module will echo it, stop sending,
and stay off that backend for `bypass-recovery-interval` seconds, which is how
you drain a backend for redeployment.

Binary frames: raw signed 16-bit little-endian PCM.
- `sample_rate` = the channel's native rate (e.g. G.722 → 16000, Opus → 48000).
- channels: `read`/`write`/`mixed` = 1; `stereo` = 2 (interleaved `[L R L R …]`,
  left = read/self, right = write/peer).
- A binary message is **not** guaranteed to be exactly one 20 ms frame; treat it
  as a byte stream.

## Events

CUSTOM events, subclass prefix `ws_media::`:
`start`, `stop`, `connected`, `disconnected`, `error`.

```
fs_cli> /events plain CUSTOM ws_media::start ws_media::stop ws_media::error
```

Every event carries `Unique-ID`, `Call-ID`, and the counters `Frames-Sent`,
`Frames-Dropped`, `Bytes-Sent` — so a consumer can reconcile a stream without
polling: on `stop` they are the final tally, and on `disconnected` they say how
much got through before the drop.

## Configuration (`autoload_configs/ws_media.conf.xml`)

| Param | Default | Meaning |
|---|---|---|
| `ws-host` / `ws-port` / `ws-path` | `localhost` / `8080` / `/media` | Default target |
| `ws-ssl` | `false` | Use TLS (`wss://`) |
| `ws-ssl-verify` | `false` | Verify server certificate when TLS is on |
| `ws-auth-user` / `ws-auth-pass` | – | HTTP Basic auth (optional) |
| `ws-query-params` | – | Extra query string on the handshake URL |
| `max-queue-size` | `8192` | Per-buffer byte cap before dropping oldest |
| `drop-threshold` | `4096` | Target size to trim back to when dropping |
| `reconnect-interval` | `5` | Seconds between client retries (also client connect timeout) |
| `max-retry-count` | `3` | Reconnect attempts before bypass |
| `bypass-recovery-interval` | `30` | Seconds in bypass before retrying (`0` = never) |

Per-call values (URL, capture mode, role, call_id, metadata) come from the
command / channel variables above and override these defaults.

### Choosing a PCM queue size

For **real-time monitoring**, keep the default 8 KiB per leg
(`max-queue-size=8192`, `drop-threshold=4096`). When delivery stalls, the
smaller queue starts discarding older audio sooner.

For **transcription that prioritizes completeness** and can tolerate later
delivery, use a 32 KiB queue. Set both values in the module's `<settings>`
section. They apply to every leg captured by that module instance.

```xml
<param name="max-queue-size" value="32768"/>
<param name="drop-threshold" value="16384"/>
```

In two 64-stream WSS tests at 150 ms RTT and 2% random packet loss per
direction, the 32 KiB queue reduced missing audio by 45–49% relative to
8 KiB. Capture-to-client P99 latency increased by 359–454 ms, and both
runs still had audio gaps. [Queue comparison and test conditions](docs/VALIDATION.md#comparing-the-8-kib-and-32-kib-pcm-queues).

## Inbound server mode

Listeners are disabled by default. Set `server-ws-port` and/or `server-wss-port`
to distinct ports, set `server-auth-token`, and configure the listen address.
WSS additionally requires `server-cert-file` (PEM chain) and `server-key-file`.
The default bind address is loopback. Use WS only on a trusted network or behind
a TLS proxy. Neither listener shares the existing FreeSWITCH 7443 socket.

Connect with subprotocol `ws-media-v1` and header `Authorization: Bearer <token>`.
After `ready`, send `{"action":"start","id":"1","leg_uuid":"...","in":"stereo"}`.
The module sends `start`, binary PCM, then `stop`. In server mode **stop leaves
the connection open**; wait for stop before binding the next leg.

```text
ws_media connections
ws_media stats <connection_id>
ws_media close <connection_id>
uuid_ws_media <uuid> stop
uuid_ws_media <uuid> stats
```

See [SERVER_PROTOCOL.md](docs/SERVER_PROTOCOL.md) for authentication, responses,
errors, cleanup and the example client.

## Roadmap

- **v1.x — fork only** (this line): `v1.0` tap (read/write/mixed/stereo) ✅;
  `v1.1` graceful teardown ✅; `v1.2` capture/teardown correctness + `stats` ✅;
  optional capture resampling (default native) — planned, low priority.
- **v2.x — injection & routing**: inject the server's processed audio back into
  a chosen leg (same-leg, then cross-leg / cross-call). Enables real-time
  translation, prompts, agent whisper.
- **v3.x**: pause/resume, framed media header, auth extensions (Bearer/mTLS),
  multiplexing, optional gRPC transport.

Design and target protocol: [`docs/DESIGN.md`](docs/DESIGN.md).

## License

[MPL 1.1](LICENSE) — the same license as FreeSWITCH.
