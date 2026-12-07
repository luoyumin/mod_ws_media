# Integration tests

Use an isolated FreeSWITCH instance, never production. Tests create loopback
calls and can unload the module. The runner creates its own config, database,
module directory and test certificate; it does not overwrite an installed module.
Ports 18021, 18080 and 18443 must be available. Temporary logs are retained and
the runner prints their directory.

Run the integration and load suites from a Git checkout. Release source
archives include the standalone queue test (`make test`). To inspect the
files selected for a release, run `git archive --format=tar HEAD | tar -tf -`.
The archive manifest is defined in the repository's `.gitattributes`.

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
checks use a known tone. The loopback tests compare an inner interval of
received PCM with a native FreeSWITCH recording of the same leg, and compare
the WAV's active tone with the surrounding capture. With `SIP_MEDIA_TEST=1`,
an independent RTP sender supplies numbered samples on a monotonic clock.
The client checks delivery rate, sample order and queue trims in three
two-second stereo windows and one mono read window. Comparing the same
sample IDs in the native WAV and WSS capture isolates loss during export.
There is no claim that a loopback test covers every codec or SIP topology.

The Alpine CI wakeup regression links a test wrapper that spaces module
maintenance ticks at least 60 ms apart. One 48 kHz stereo leg sends numbered
10 ms frames through WSS with the default 8 KiB queue. The native WAV and
received sample numbers must still match. Set `CADENCE_ONLY=1` to run this
probe with a separately built module supplied via `MODULE_PATH`.

Set `SIP_MEDIA_TEST=1` with mod_sofia, mod_dialplan_xml and mod_tone_stream
installed to add local SIP/RTP calls. The test negotiates PCMU and L16 at
8/16/48 kHz and 10/20/30 ms, including native stereo. Inner and outer RTP
packet snapshots bracket the complete WS segment through its stop event.
Each capture checks the queue trim counter. A SIP re-INVITE changes the rate
on a live leg and verifies the stop boundary and the new format after reuse.
A 660 Hz incoming tone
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
`LOAD_QUEUE_BYTES` sets the per-leg PCM queue for the concurrent and pause/resume runs (default 8192
bytes, trim threshold half the capacity).

### Pause and resume latency

```sh
for tcp_buffer in 0 8192; do
  for pcm_queue in 8192 32768; do
    PAUSE_LATENCY_TEST=1 PAUSE_RCVBUF="$tcp_buffer" LOAD_QUEUE_BYTES="$pcm_queue" sh tests/run-integration.sh
  done
done
```

This opt-in benchmark requires the same Sofia modules as the SIP integration
suite. It uses a single local WS receiver and a synthetic loopback SIP peer.
The RTP source sends numbered sample pairs every 10 ms. Source and receiver
use the same monotonic clock. Each single-leg invocation runs a zero-pause control and
three trials each at 250 ms, 2 s and 8 s. `PAUSE_RCVBUF=0` leaves the TCP
receive buffer at the OS setting. A positive value requests that many bytes on
the client socket. `LOAD_QUEUE_BYTES` sets the module's per-leg PCM queue.

The client explicitly pauses transport reads, then drains as fast as it can.
Each `PAUSE` JSON line reports the first resumed audio's age, recovery time,
missing source audio in milliseconds, and module queue-drop operations.
Recovery starts at the first message within the 50 ms age budget followed by
500 ms continuously within budget, with at most 50 ms between deliveries.
See the [pause/resume measurements](../docs/VALIDATION.md#receiver-pause-and-resume)
for the observed ranges and measurement boundaries.

To pause one receiver while 63 other SIP legs continue streaming, run:

```sh
PAUSE_LATENCY_TEST=1 PAUSE_RCVBUF=0 LOAD_LEGS=64 LOAD_QUEUE_BYTES=32768 sh tests/run-integration.sh
```

The concurrent probe pauses for 2 s and 8 s during the first background round.
It checks that every other leg continues sending. The background pool also
runs its usual tone, duration, queue and reuse checks.

### Capture-to-client latency under impaired WSS

On a disposable little-endian Linux VM, install the SIP suite dependencies,
NumPy, GNU-compatible linker wrapping, util-linux (`unshare`), iproute2
(`ip`, `tc` with netem, prio and u32 support) and `ethtool`. Run as root
inside the VM. Each invocation creates a fresh network namespace, builds a
test-only module into a temporary directory and starts its own FreeSWITCH.

```sh
for profile in clean metro wan lossy severe; do
  sh tests/weaknet/run.sh "$profile" || exit 1
done
```

The default is 64 simultaneous authenticated WSS subscriptions, 16 kHz stereo
PCM, 20 ms frames, the shipping 8 KiB queue and a common 30-second capture
window. All clients read continuously. `LOAD_LEGS`, `LOAD_SECONDS` (4–180),
`LOAD_QUEUE_BYTES` and `WEAKNET_SEED` (default 4200) override those settings.
If using a Python venv, set `PYTHON` to its interpreter. Run
`python3 tests/weaknet/test_measure.py` to check partial-frame gaps, capture
window edges and sample-weighted quantiles against known inputs.

The fixture marks each stereo sample with its leg and sequence in the test
build and logs each frame's monotonic capture timestamp. The receiver records
when each decrypted binary message returns. The printed directory contains
the capture ledger and `results.json` with sample-weighted latency percentiles,
missing samples, longest gaps, per-leg results and traffic control counters.
For profiles and measured values see the
[weak-network validation](../docs/VALIDATION.md#64-concurrent-wss-streams-under-network-impairment).

Run `sh tests/test-source-install.sh` with the FreeSWITCH, OpenSSL and
libwebsockets pkg-config files available to check the source installer and a
staged reinstall over an existing configuration.
