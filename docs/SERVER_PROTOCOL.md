# Persistent server connections — protocol 1

Inbound clients subscribe to a live FreeSWITCH leg. In outbound client mode,
the module connects to its peer and sends start / PCM / stop / Close.
Server connections remain open across successive legs. There is no concurrent
multiplexing, input audio, pause/resume or call-control API.

## Handshake and trust

Connect to the configured `server-path` (default `/media`) on a WS or WSS
listener. Offer exactly `Sec-WebSocket-Protocol: ws-media-v1` and provide
`Authorization: Bearer <server-auth-token>`. Credentials are required on both
listeners and are never copied into module logs / stats. A credential grants
access to any existing, media-ready leg on this FreeSWITCH instance: this is a
trusted backend interface, not tenant-level authorization. Browser clients that
cannot supply Authorization are not supported by this version. Use WSS outside
a trusted network. WS may sit behind a TLS reverse proxy.

Responses to rejected upgrades: 401 invalid credentials, 404 wrong path, 400
missing / different subprotocol, 503 shutdown or connection limit. An HTTP
error response may use HTTP/1.0 (libwebsockets); client libraries may report it
as a generic handshake failure. No media bug is attached on handshake failure.

After upgrade:

```json
{"event":"ready","version":"1","connection_id":"42"}
```

Connection IDs are opaque decimal strings, unique within a module load. They
are administrative handles, not authentication secrets. They reset on reload.
Listeners do not enumerate calls; UUID discovery belongs to the control system.

## Start

```json
{"action":"start","id":"request-1","leg_uuid":"FS-UUID","in":"stereo","role":"agent","call_id":"business-id","meta":{"tenant":"example"}}
```

`id` is a nonempty string up to 128 bytes. It correlates a response, not an
idempotency key; duplicate operations are checked against current state.
`leg_uuid` is required. Optional `in`, `role`, `call_id`, `meta` override channel
variables, then existing defaults. `meta` must be an object. `in` is one of
read/write/mixed/stereo. Role is at most 128 bytes, call_id 512 bytes, serialized
metadata 4096 bytes. Control messages are at most 8192 bytes across all fragments.

Success is a `start` event using the existing media protocol, plus the request
`id`. Its `media_format` describes signed 16-bit little-endian PCM at the leg's
native sample rate. Read/write/mixed are mono; stereo is interleaved left=read
(self), right=write (peer). For a multichannel codec, the module averages the native channels in each
direction before export. Each binary message is sample-aligned but may contain
multiple media frames. No per-packet stream header is added.

`start` always precedes binary audio. A leg must already have a real media path;
the module never answers, bridges, creates or hangs up a call for a request.
One leg can have only one export (client or server), and one connection can
hold only one leg. A second start returns `connection_busy` or `leg_busy` and
the existing capture continues. If the PCM queue cannot hold one decoded export
frame, start returns `queue_too_small` with `required_queue_bytes`. For example,
48 kHz stereo at 20 ms needs at least 3840 bytes. The client can retry a
queue-size rejection on the same idle connection.

## Stop and serial reuse

```json
{"action":"stop","id":"request-2","leg_uuid":"FS-UUID"}
```

The server removes capture, discards queued PCM and sends:

```json
{"event":"stop","version":"1","id":"request-2","call_id":"business-id","leg_uuid":"FS-UUID","reason":"requested"}
```

A hangup produces `call_ended`. FreeSWITCH's `uuid_ws_media <uuid> stop` and
dialplan `ws_media_stop` produce `admin_stop` and leave the call alive. A
change in decoded sample rate or packet duration produces `media_format_changed`
before any audio in the new format is exported. The client can send a new
start on this socket to obtain the current format. These server-initiated stops
omit the request id.
A transport/admin close uses `connection_closed`; unloading uses
`module_shutdown`. Stop does not guarantee that every captured sample was
exported. Audio already written to the transport precedes stop; no old-leg PCM
may follow it. The next start can be sent immediately after receiving stop,
including for the same still-live leg. The client can also close the idle socket.

If a stop cannot be sent within `close-timeout-ms`, the transport is closed
instead of becoming reusable with an ambiguous stream boundary. A vanished
connection without stop means the current capture was interrupted.

## Stats and errors

```json
{"action":"stats","id":"request-3","leg_uuid":"FS-UUID"}
```

Returns `event: stats`, version/id, leg identity, capture, state, queue size,
frames_sent, frames_dropped, bytes_sent, retry_count and uptime_sec. Counts are
cumulative per export instance, not per call. Frames-sent counts binary WS
messages, not 20ms frames. Frames-dropped counts queue overflow/drop operations;
bytes-sent includes application text (including control replies while bound)
and PCM, but excludes WS/TLS headers and library-managed Ping/Pong. Connection stats remain cumulative
across reused legs. Stats are observational, not delivery acknowledgments.

```json
{"event":"error","version":"1","id":"request-1","code":"leg_busy"}
```

Codes: `invalid_json`, `invalid_request`, `unknown_action`, `invalid_uuid`,
`no_such_leg`, `media_not_ready`, `leg_busy`, `connection_busy`, `not_bound`,
`stream_closing`, `invalid_capture`, `invalid_role`, `invalid_call_id`,
`invalid_meta`, `metadata_too_large`, `invalid_url`, `invalid_argument`,
`queue_too_small`, `unsupported_media_format`, `attach_failed`, `out_of_memory`.
Invalid requests without a valid id omit id.
Errors do not discard another active binding. Binary input is unsupported and
closes with 1003. Oversized input closes with 1009. Fragmented text is accepted;
standard WebSocket Ping/Pong and Close are handled by libwebsockets.

## Connections and operational limits

```text
ws_media connections
ws_media stats 42
ws_media close 42
uuid_ws_media <uuid> stop
uuid_ws_media <uuid> stats
```

The first two return JSON. Close returns `+OK closing`; it asynchronously ends
capture, attempts stop and normal Close, then enforces the close deadline. It
does not revoke credentials or prevent reconnect. An abrupt connection loss
removes its capture; the call itself continues. Reconnect starts idle and
requires a new start request. No historical replay or automatic rebind occurs.

Idle connections are retained. libwebsockets checks validity with Ping/Pong
(30-second ping / 60-second hangup policy). Defaults: 256 authenticated inbound
connections, 8192 control bytes, 16 queued control replies, 8192 queued PCM bytes
per leg, 5-second handshake timeout and 1000ms close deadline. Pending unauthenticated
sockets are also bounded by the lws context FD budget and header pool. Excess
control replies close the connection. At 48 kHz stereo, PCM arrives at 192000 bytes/s. The default 8192-byte
queue holds about 43 ms of audio on that leg. Size `max-queue-size` for the
stream's data rate and the scheduling delay the deployment must absorb. See
the [PCM queue settings](../README.md#choosing-a-pcm-queue-size) for monitoring and transcription.

WS and WSS use separate configured ports. Certificate and key paths are
explicit, e.g. `$${certs_dir}/ws_media.crt` and `$${certs_dir}/ws_media.key`.
The module does not modify certificates, share Sofia's 7443 socket or monitor
certificate files. Reload is required to load changed settings/certificates and
closes active exports/connections. Test deployment changes before rolling out.
