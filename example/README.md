# Examples

## `echo_server.py`

A minimal, **zero-dependency** WebSocket server (pure Python stdlib, no
`websockets` package) to try `mod_ws_media` end to end without wiring up an ASR
backend. It completes the RFC 6455 handshake, prints the JSON `start` frame the
module sends, and writes the streamed L16 PCM to a playable WAV when the connection closes.

```bash
python3 example/echo_server.py [port]     # default 8080
```

Point the module at it:

```bash
uuid_ws_media <uuid> start ws://127.0.0.1:8080/media in=stereo role=agent
```

Recordings are written to `./ws_media_recordings/`. For `stereo` capture the WAV
has left = read (self), right = write (peer).

> Illustrative only — a minimal reference sink, not production code.

## Persistent inbound mode

`receive_client.py` connects to the module's server and records successive legs
on the same connection. Requires Python 3.10+ and `websockets>=14`.

```sh
export WS_MEDIA_TOKEN='your-configured-token'
python3 example/receive_client.py wss://fs.example:8443/media LEG_UUID_A LEG_UUID_B --seconds 10
```

Configure the listener and credentials first (see
[server protocol](../docs/SERVER_PROTOCOL.md)). Both legs must be live when
selected. Without `--seconds`, the client records each leg until its capture
ends, including on hangup or a media format change. Use `--ca` for a private
CA. Certificate verification stays enabled. This
client does not start, answer or terminate calls.
