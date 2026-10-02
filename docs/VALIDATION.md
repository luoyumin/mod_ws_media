# Development validation — 2026-10-03

Baseline: `main` at `494585e` (v1.2.0). Implementation branch:
`feat/ws-server-connection-reuse`. These are development checks, not a release
certification or a capacity benchmark.

## Environment

- macOS arm64, Apple Clang (ASan runtime from Clang 21).
- FreeSWITCH 1.10.13-dev, git d22aec6 (local `fs_dev` installation).
- libwebsockets 4.3.5, OpenSSL backend, async DNS enabled.
- OpenSSL 3.6.1; Python 3.13 with websockets 16.0.
- Isolated FS config/module/database/log directories; loopback endpoints and a
  generated 8kHz 440Hz WAV source. No production installation was replaced.

## Passed

- Out-of-tree module build; exports only the three FreeSWITCH module entry points.
- Pure-C queue tests: hard cap, oversized frame rejection, sample alignment,
  newest-tail retention, including non-aligned configured caps/thresholds.
- WS and WSS listeners, trusted test-CA verification on the external WSS client,
  bad credentials, fragmented JSON, invalid JSON and escaped metadata.
- read/write/mixed/stereo PCM: sample alignment, duration/rate sanity, and tone
  frequency on each channel. This is signal validation, not a bit-identical
  comparison against uuid_record.
- Exclusive leg/connection binding; per-leg and connection stats.
- Stop and hangup followed by immediate connection reuse. Extended runs completed
  100 start/audio/stop cycles on the same socket for each of WS and WSS.
- Legacy outbound client modes, start/PCM/stop/Close, WSS, URL query preservation,
  no added client wire subprotocol, peer-Close bypass and recovery, unreachable
  endpoint hangup without waiting through a full retry sequence.
- Abrupt disconnect detaches capture without hanging up the call; administrative
  close; a slow reader does not prevent another connection responding to Ping.
- Ten rounds of concurrent stop/hangup/close/stats converge without live bindings.
- Module unload with active capture, reload, missing-certificate rejection and
  successful load after restoring configuration.
- Clang static analysis: no module findings; one dead-store warning in the
  existing FreeSWITCH `switch_core.h` inline code (reported once per C unit).
- git diff whitespace check and Python syntax checks.

## Sanitizer scope and caveats

The module was built with AddressSanitizer and UndefinedBehaviorSanitizer and
loaded into the same isolated FS runtime. Extended 100-cycle-per-listener runs,
including concurrent lifecycle and certificate failure/recovery tests, passed
without memory-access or undefined-behavior reports.

FreeSWITCH and libwebsockets were not sanitizer-instrumented. Leak detection was
disabled; these runs do not establish absence of leaks. On repeated macOS bundle
unload/load, ASan's default ODR mode reported duplicate registration of the
same-sized `mod_ws_media_module_interface` export. The complete reload/failure
suite used `detect_odr_violation=1` (size-mismatched duplicate globals remain
checked), `detect_leaks=0`, `abort_on_error=1`, and UBSan `halt_on_error=1`.
This adjustment does not disable heap/stack bounds or use-after-free checks.

An instrumented run also exceeded the original test client's 3-second opening
handshake timeout; the harness now allows 8 seconds, longer than the server's
configured 5-second handshake budget. The subsequent extended run passed.

## Not established

- Linux / Alpine and FreeSWITCH 1.11 runtime results: CI jobs are updated but have
  not been executed remotely for this branch.
- In-tree autotools build execution; its source/dependency declarations are updated.
- SIP/RTP codec matrix, production traffic, long-duration soak, throughput/RSS/FD
  capacity curves, lossless delivery, or comparison with other WS libraries.
- A hard global latency bound: FS operations and non-async-DNS lws builds can
  block the service thread. Use async DNS and validate the deployment.
- Tenant isolation, mTLS, live certificate reload, input audio, pause/resume and
  concurrent multiplexing are outside this version's scope.

Reproduce using `make test` and `tests/run-integration.sh`; see tests/README.md.
The scripts leave runtime logs in their reported temporary directory.
