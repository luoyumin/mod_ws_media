# Media export architecture

This module exports decoded FreeSWITCH audio through outbound WebSocket
connections and inbound WS/WSS subscriptions.

## Responsibilities

- `mod_ws_media.c`: immutable load-time configuration, API/dialplan registration,
  administrative commands, module load/shutdown.
- `src/ws_media_session.c`: FreeSWITCH media bugs, per-leg effective settings,
  bounded PCM queues, metadata encoding and statistics/events.
- `src/ws_media_transport.c`: libwebsockets client/server vhosts, authentication,
  persistent connections, request decoding, writes, retries and service loop.
- `src/ws_media.h`: private shared types and boundaries; not a public ABI.

No generic transport plugin framework, media router or custom WS frame codec is
introduced. Both modes use the same write path and media protocol encoder.

## Ownership and lock order

One service thread owns all lws connections and the stream/connection registries.
It also serializes start/stop/control commands, so two starts cannot attach the
same leg. API/dialplan threads enqueue commands and wait for completion; they do
not manipulate sockets or retain bug pointers. When PCM arrives on an empty
queue, the capture callback puts the stream on a shared ready list. The first
entry wakes the service thread, which requests socket writability for each
listed stream. A write drains up to 16 KiB and
requests another writable callback after a full chunk. A separate 10 ms
timer handles commands, retries, stop deadlines and collection.

A stream is heap-owned, independently of a FreeSWITCH session pool. It stores
UUID and copied metadata, never a persistent session or media-bug pointer. The
media callback has a reference until CLOSE. CLOSE marks the stream closed under
the runtime mutex; the service thread frees it only after CLOSE and connection
detachment. FS attach/remove operations locate the session by UUID and release
the session read lock when done. Registry serialization and FS's locked
remove-by-function avoid using a stale media-bug pointer on the hangup path.

The runtime mutex protects captured PCM, active/closed/connected flags, counters
and the API command queue. It is never held while adding/removing a media bug or
doing network I/O. In particular the callback already runs under FS locks, so
holding the runtime mutex across FS operations would invert lock order.

Module shutdown stops accepting jobs, retires all media bugs, closes connections,
waits for callbacks to relinquish streams, joins the service thread, and only
then destroys the mutex. A forced unload of code that is still executing is not
supported. An FS core deadlock cannot be made safe by freeing its live callbacks.

## Media and connection states

Server: handshake -> idle -> starting -> exporting -> stopping -> idle. Close
may begin in any state. Start metadata precedes PCM. Stop follows already-written
PCM, drops the application queue, and releases the binding. The stream-end
boundary must be written successfully before reuse; otherwise close the socket.
Each new binding resolves all metadata again, including native rate/channels.

Client: connecting -> exporting -> reconnecting -> bypass -> connecting.
The first attempt is followed by up to max-retry-count retries at the configured
interval. A peer Close enters bypass immediately. Recovery interval zero means
no further connection attempts. Normal stop sends stop then Close. Authentication
and TLS verification settings retain the client-facing configuration names.

Disconnected callbacks still drain at most one media frame per callback and
throw it away so stale media is not replayed. Write-only capture consumes WRITE;
other modes consume READ. The queue hard cap and trimming preserve PCM sample
boundaries. Overflow favors recent audio; counters record drop operations. The
queue is not a recording or retransmission buffer.

See [SERVER_PROTOCOL.md](SERVER_PROTOCOL.md) for the external contract.

## Limits and tradeoffs

libwebsockets 4.3.x must provide client, server and OpenSSL support. Building lws
with `LWS_WITH_SYS_ASYNC_DNS=ON` is recommended: a build that falls back to blocking
system DNS can stall the shared service thread during resolution. TCP/TLS
handshakes and writes otherwise use the event loop. This version does not promise
a hard deadline across OS DNS or FreeSWITCH internal lock acquisition.

There is one network service thread. It simplifies connection ownership but is
not a measured high-concurrency claim. Measure CPU, memory, FDs, drops and end to
end latency for the intended rates/channel counts before setting capacity.
There is no tenant authorization, automatic certificate reload, media injection,
pause/resume, resampling or concurrent multiplexing. Shared credentials authorize
trusted backends to select any media-ready leg.

Configuration is strict and immutable for one load. Invalid values fail load;
there is no partially applied live reload. WS/WSS listeners default off. Existing
client commands and wire metadata are retained, but stricter validation and
stats formatting differences are documented in CHANGELOG.md.
