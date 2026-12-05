# Development validation

## Pre-merge verification — 2026-12-05

The release checks below used isolated instances and synthetic audio.

| Environment | Verified |
| --- | --- |
| Alpine 3.21 aarch64, FS 1.10.11, lws 4.3.3 | Build, queue test, staged source installation, SIP/RTP and WS/WSS integration |
| Alpine 3.22 aarch64, FS 1.10.12, lws 4.3.5 | Build, queue test, staged source installation, SIP/RTP and WS/WSS integration |
| macOS arm64, FS 1.10.13-dev, lws 4.3.5 | Out-of-tree build, FreeSWITCH module build dispatch, staged install and integration |
| macOS arm64, FS 1.11.4, lws 4.3.5 | Built FS from source, registered the module using the installer, ran top-level `make mod_ws_media` and `make mod_ws_media-install`, then ran SIP/RTP and WS/WSS integration with the installed module |

Each integration run requested 100 start/audio/stop cycles per listener. The
SIP profile negotiated PCMU 8 kHz/30 ms, L16 16 kHz/20 ms and L16 48 kHz/10 ms.
A native two-channel L16 call at 16 kHz/20 ms exercised all four export modes.
Incoming 660 Hz and outgoing 440 Hz tones checked direction, duration and pitch.
The slow-reader check observed real queue drops and probed another connection
while the first remained blocked. Other checks cover config precedence,
HTTP rejection statuses, idle handshake timeout, fragmented input limits and
legacy direct export with proxy environment variables set. The source installer
was run twice and its staged reinstall preserved the existing XML.

On macOS, one Apple Clang 21 ASan-instrumented bundle reload crashed in
`__asan_register_globals` called by `__asan_register_image_globals` during
module initialization. The ASan/UBSan suite passed including reload with
`-mllvm -asan-globals-live-support=0` to emit explicit global registration
and unregistration. The sanitizer options and limits described below still
apply. This was a local run; GitHub Actions results belong to the eventual PR.

## Earlier development checks — 2026-10-03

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

## Limits of the October run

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
