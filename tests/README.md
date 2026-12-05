# Integration tests

Use an isolated FreeSWITCH instance, never production. Tests create loopback
calls and can unload the module. The runner creates its own config, database,
module directory and test certificate; it does not overwrite an installed module.
Ports 18021, 18080 and 18443 must be available. Temporary logs are retained and
the runner prints their directory.

Requirements: built `mod_ws_media.so`, FreeSWITCH with mod_loopback, mod_sndfile,
mod_dptools, mod_commands and mod_event_socket; OpenSSL CLI; Python 3.10+ with
`websockets>=14` (`python3 -m pip install 'websockets>=14,<17'`).

```sh
make && make test
sh tests/run-integration.sh
```

For a custom install:

```sh
FS_BIN=/prefix/bin/freeswitch FS_CLI=/prefix/bin/fs_cli \
FS_MODULES=/prefix/lib/freeswitch/mod PYTHON=python3 \
sh tests/run-integration.sh
```

The suite checks WS/WSS authentication, fragmented controls, JSON escaping,
invalid requests, all capture modes, PCM alignment/rate/440Hz tone integrity,
exclusive binding, stats, stop/hangup without closing the transport, immediate
rebind after stop, administrative close, abrupt disconnect cleanup, legacy
client protocol and teardown, client WSS and bypass recovery, unreachable-peer
hangup, slow-reader isolation, concurrent stop/hangup/close, invalid-certificate
configuration rejection, and unloading with an
active export followed by reload. The slow-reader test requires an observed
queue drop while a separate connection remains responsive. `CYCLES=100` increases reuse churn.

This is correctness testing, not a production capacity benchmark. Frequency
checks use a known source, not a byte-identical timing-sensitive recording.
There is no claim that a loopback test covers every codec or SIP topology.

Set `SIP_MEDIA_TEST=1` with mod_sofia, mod_dialplan_xml and mod_tone_stream
installed to add local SIP/RTP calls. The test negotiates PCMU and L16 at
8/16/48 kHz and 10/20/30 ms, including native stereo. A SIP re-INVITE changes the rate on a live leg and verifies the stop boundary
and the new format after reuse. A 660 Hz incoming tone
and a 440 Hz outgoing tone verify the content of the exported tracks.

An optional concurrent load run uses the same isolated runner and Sofia modules:

```sh
LOAD_LEGS=64 LOAD_SECONDS=30 sh tests/run-integration.sh
```

This runs two rounds on the same connection pool. Each active SIP call is
captured on its own socket. Half use WS and half WSS. Calls alternate PCMU
8 kHz mono write and L16 48 kHz stereo export. Round two rotates sockets
between legs. Each client checks its leg-specific tone, media duration, stats
and stop. Output includes start-to-first-PCM latency on ready sockets, received
PCM bytes and the minimum ratio of media duration to wall time. The harness
accepts 2–128 legs and checks that the module's queues report zero drops.
`LOAD_QUEUE_BYTES` sets the per-leg PCM queue only for a load run (default 8192
bytes, trim threshold half the capacity).

Run `sh tests/test-source-install.sh` with the FreeSWITCH, OpenSSL and
libwebsockets pkg-config files available to check the source installer and a
staged reinstall over an existing configuration.
