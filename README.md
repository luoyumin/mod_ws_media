# mod_ws_media

[![CI](https://github.com/luoyumin/mod_ws_media/actions/workflows/ci.yml/badge.svg)](https://github.com/luoyumin/mod_ws_media/actions/workflows/ci.yml)

A FreeSWITCH module that **taps a call leg's audio and streams it to an external
service over a WebSocket** in real time. The audio is decoded **L16 PCM**, so the
server never deals with the RTP codec. Built for real-time ASR / transcription,
recording, and audio analytics.

In outbound mode the module connects to the service that consumes the audio.
In server mode a trusted client connects to a WS or WSS listener, selects a
live leg by UUID, and receives its audio. After capture ends, the client can
use the same connection for another leg. Each connection exports one leg at a time.
In v2.0.0 both modes provide read-only capture and use media protocol version `"1"`.

See the [server protocol](docs/SERVER_PROTOCOL.md) and [module architecture](docs/DESIGN.md).

---

## Upgrading from v1.2.0

- **Build and runtime.** Install libwebsockets 4.3.x with client, server and
  OpenSSL support, including the development files on the build host. Outbound-only
  deployments also need this library. Inbound listeners default to disabled.
- **Configuration.** Check the ranges in the [configuration table](#configuration-autoload_configsws_mediaconfxml)
  before reloading. An out-of-range setting prevents the module from loading.
  For example, `bypass-recovery-interval=172800` worked in v1.2.0. In v2.0.0
  the maximum is 86400 seconds, and 0 disables recovery.
- **Metadata.** Supply a JSON object in `ws_media_meta`. If a caller previously
  sent `["sales"]`, it can send `{"groups":["sales"]}` and read `custom.groups`
  in the receiving application. A top-level array or scalar returns `invalid_meta`.
- **Capture lifecycle.** A change in decoded sample rate or packet duration
  ends the export with `stop.reason = "media_format_changed"`. To continue
  recording a live leg, issue a fresh `uuid_ws_media <uuid> start` with the
  original options and use the new `start.media_format` for the next segment.
  Outbound `stop` followed by Close 1000 marks the end of a capture. An explicit
  FreeSWITCH stop can also produce `call_ended` while the leg is still live.

For monitoring scripts, use lowercase `start`, `stop` and `stats` subcommands.
Parse `queued_bytes` and `max_queue_size` as separate byte counts. v1.2.0
returned both values on the `queued_bytes` line.

## Features

- **Fork/copy a leg's audio out** over one WebSocket connection per leg —
  completely non-intrusive to the call.
- **Per-call configuration** — target URL, capture mode, role and metadata are
  set per call (command args / channel variables); the global config is only
  defaults.
- **Capture modes on the selected leg** — `read` or `write` captures one
  direction in mono. `mixed` combines both directions in mono. `stereo` keeps
  them separate, with `read` on the left and `write` on the right.
- **Codec-agnostic** — media-bug audio is always decoded L16, so it works the
  same for PCMU/PCMA/G.722/Opus. Sample rate is the channel's native rate.
- **Graceful degradation** — automatic reconnect in client mode, and a recoverable *bypass*
  mode (the call continues untouched when the backend is unreachable).
- **TLS** (`wss://`) with optional certificate verification and SNI.
- **Observability** — FreeSWITCH CUSTOM events for start/stop/connect/error.

## How it works

**The UUID selects the leg. The `in` option selects what to capture on that leg.**
Every leg has two media directions, named from the point of view of FreeSWITCH.

- **`read` (leg → FreeSWITCH)** is audio FreeSWITCH receives from the selected leg.
- **`write` (FreeSWITCH → leg)** is audio FreeSWITCH sends to the selected leg.

In a bridged call between A and B, each speaker's audio passes through both legs.

| Audio path | If you select A's UUID | If you select B's UUID |
|---|---|---|
| A speaks to B (A → FreeSWITCH → B) | `read` | `write` |
| B speaks to A (B → FreeSWITCH → A) | `write` | `read` |

If FreeSWITCH plays **music on hold to A**, that music is on A's `write` track.
If A's endpoint sends music into the call, that music is on A's `read` track.
With A's UUID and `in=stereo`, both tracks arrive over one WebSocket connection.

The module attaches a FreeSWITCH media bug (stream tap) to the selected leg.
It reads decoded L16 frames with `switch_core_media_bug_read` in the `READ`
callback (`WRITE` for write-only capture) and streams a copy over WebSocket.

## Requirements

- FreeSWITCH development headers matching the runtime (tested with 1.10.x and 1.11.4).
- OpenSSL (libssl + libcrypto).
- libwebsockets **4.3.x** development headers/library, built with client, server
  and OpenSSL support; async DNS is recommended (see architecture limitations).
- A C compiler, `make` and `pkg-config`.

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
# -> ws_media_recordings/<call_id>_<port>.wav  (left=read, right=write)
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
| `role=…` | `ws_media_role` | Label for the `read` track in the `start` frame | `self` |
| `call_id=…` | `ws_media_call_id` | Your business id (into the `start` frame) | the leg's FS uuid |
| — | `ws_media_meta` | JSON object sent as `start.custom` (up to 4096 bytes) | `{}` |

## Outbound wire protocol

On connect the module sends a JSON **text** frame describing the capture, then
streams **binary** L16 PCM.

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

In `capture.tracks`, `source` identifies the media direction for each stereo
channel. The `write` track carries the role label `peer` even when FreeSWITCH
is playing music to the leg.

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
- `read`, `write` and `mixed` use one channel. `stereo` interleaves two
  channels (`[L R L R …]`), with `read` on the left and `write` on the right.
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
| `ws-host` / `ws-port` / `ws-path` | `localhost` / `8080` / `/media` | Default target (port 1–65535) |
| `ws-ssl` | `false` | Use TLS (`wss://`) |
| `ws-ssl-verify` | `false` | Verify server certificate when TLS is on |
| `ws-auth-user` / `ws-auth-pass` | – | HTTP Basic auth (optional) |
| `ws-query-params` | – | Extra query string on the handshake URL |
| `max-queue-size` | `8192` | Per-leg queue cap in bytes, 1024–16777216 |
| `drop-threshold` | `4096` | Trim target in bytes, 1 to `max-queue-size - 1` |
| `reconnect-interval` | `5` | Seconds between client retries and client connect timeout, 1–3600 |
| `max-retry-count` | `3` | Reconnect attempts before bypass, 1–100000 |
| `bypass-recovery-interval` | `30` | Seconds in bypass before retrying, 0–86400 (`0` = never) |

Per-call values (URL, capture mode, role, call_id, metadata) come from the
command / channel variables above and override these defaults.

### Choosing a PCM queue size

For **real-time monitoring**, keep the default 8 KiB per leg
(`max-queue-size=8192`, `drop-threshold=4096`). When delivery stalls, the
smaller queue starts discarding older audio sooner. At 16 kHz stereo, 8 KiB
holds 128 ms of 16-bit PCM. At 48 kHz stereo it holds about 43 ms. These
durations describe how much audio can accumulate while writes are stalled.

For **transcription that prioritizes completeness** and can tolerate later
delivery, use a 32 KiB queue. Set both values in the module's `<settings>`
section. They apply to every leg captured by that module instance.

```xml
<param name="max-queue-size" value="32768"/>
<param name="drop-threshold" value="16384"/>
```

In a 30-second test per queue size with 64 concurrent 16 kHz stereo WSS
streams, 150 ms RTT, 15 ms one-way jitter and 2% loss per direction, the
8 KiB queue lost 75.15 seconds out of 1,920 seconds of captured audio.
The 32 KiB queue lost 30.39 seconds under the same profile. Capture-to-client
P99 latency rose from 1.03 to 1.29 seconds. Both configurations had gaps.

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

## License

[MPL 1.1](LICENSE) — the same license as FreeSWITCH.
