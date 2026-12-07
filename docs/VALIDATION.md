# Development validation

## v1.2.0 outbound upgrade comparison — 2026-12-07

Built tag `v1.2.0` and candidate `c569383` against the same FreeSWITCH 1.11.4
installation on macOS. Each ran in isolation with the v1.2.0 sample module
configuration, the same local SIP peer and the same WS receiver. Both sent a
version `"1"` start with object-valued metadata and stereo PCM. In both builds,
an explicit stop sent `call_ended` and Close 1000 while the SIP leg stayed up.

| Probe | v1.2.0 | v2.0.0 candidate |
|---|---|---|
| `ws_media_meta=["sales"]` | Receiver got the array and PCM | Start returned `invalid_meta` |
| Renegotiate 8 kHz to 16 kHz on a live leg | PCM continued on the same socket | Received `media_format_changed` and Close 1000 |
| `uuid_ws_media <uuid> STATS` | Returned counters | Returned `invalid_command` |
| Lowercase `stats` | Used and maximum bytes shared one line | Separate `queued_bytes` and `max_queue_size` fields |
| Change only `bypass-recovery-interval` to 172800 and boot | Module loaded | Module failed to load |

## PCM wakeup and queue loss — 2026-12-07

The release check on `25ef6ee` found 2,816 marked input samples in the native
FreeSWITCH WAV that never reached the WSS client (58.7 ms at 48 kHz). The
module recorded three queue trims on that single loopback connection after
call and connection churn. The trace used numbered RTP samples, verified TLS
and the default 8192-byte PCM queue with a 4096-byte trim target.

With the same build and normal 10 ms maintenance timer, a local macOS trace
caught the fifth 1920-byte stereo frame arriving about 1.5 ms after the first
frame of a burst. The queue had last drained 47.5 ms earlier. The first four
frames occupied 7680 bytes. The fifth triggered a trim before the next write,
and 896 input samples present in the native WAV were missing from WSS.
The old capture callback enqueued audio without waking the socket service.

Commit `bfaca81` wakes the service thread on the first newly ready stream.
It drains ready streams through socket writable callbacks. Across traced
empty-to-nonempty intervals, median time from the first enqueue to the first
queue drain was 4.79 ms before and 0.11 ms after the change on macOS. These
instrumented timings cover the module queue only.

To isolate the timer dependency, the Linux regression spaces module
maintenance ticks 60 ms apart while leaving RTP and socket readiness alone.
The same test module wrapper on the old revision lost 32,448 numbered
samples on Alpine. The fixed module delivered every marked sample in the
comparison window. A separate macOS run with the same timer delay changed
from 31,424 missing samples to zero. The ordinary integration suite also
measures one window before and two after connection and call churn.

A repeat hosted macOS run passed the stereo marker check and reported 1.340 s
of mono loopback tone against a 1.120 s native file. The client had already
been receiving before the blocking recorder-start command, and the recorder
used FreeSWITCH's default 25-frame prebuffer. Those durations alone could not
identify a duplicate. The tone test now disables recorder prebuffering and
brackets the native recording with received PCM. It compares an inner capture
against the WAV and the WAV's active tone against the surrounding capture.
A separate 48 kHz mono read test decodes the numbered input, fails on repeated
or reordered samples, and compares the same interval with the native WAV.
The marked tests also require zero module queue trims. In a local control,
adding 250 ms before the recorder-start command caused the former test to
count 1.820 s of PCM against 1.540 s in the WAV on the same module binary.
The bracketed test passed the WS and WSS tone checks with that delay.

A separate hosted SIP codec-matrix run counted 0.340 s of PCM against
0.460 s of inbound RTP for L16 at 48 kHz / 10 ms. All four numbered WSS
windows passed in the same job. The matrix had stopped collecting PCM before
the final blocking RTP query. It now counts the entire WS segment through
the stop event, including audio received during control queries, and compares
its duration with RTP counter intervals taken inside and outside that segment.
It checks the queue trim counter on each codec and capture mode.

The native macOS and Alpine runs exercised 100 binding/reuse cycles on each
listener. The macOS module also passed the lifecycle suite under ASan/UBSan
with the host FreeSWITCH uninstrumented, global registration instrumentation
disabled and leak detection off. Separately, 64 simultaneous SIP calls ran
two 30-second rounds over WS/WSS. Both had zero queue trims, the lowest audio
duration / wall time was 0.998, and all bindings and connections were released.

### 64 concurrent WSS subscriptions

Each row covers 30 seconds, 64 live SIP legs, 16 kHz stereo and the same
8192/4096-byte queue settings on Alpine 3.22. Netem used seed 4200, with the
listed loss applied separately in each direction. P95 and P99 pool received
samples across the legs, from the module capture hook to the WSS client.
Missing duration is summed across all legs.

| Revision | RTT / one-way jitter (ms) | Loss per direction | P95 (ms) | P99 (ms) | Missing audio (s) | Legs with gaps |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Before | 0 / 0 | 0% | 10.79 | 15.92 | 0 | 0 |
| Fixed | 0 / 0 | 0% | 0.25 | 0.57 | 0 | 0 |
| Fixed | 20 / 2 | 0% | 11.94 | 12.12 | 0 | 0 |
| Fixed | 80 / 8 | 0% | 47.58 | 58.78 | 0 | 0 |
| Fixed | 80 / 8 | 0.5% | 62.82 | 133.96 | 0 | 0 |
| Before | 150 / 15 | 2% | 691.47 | 1078.26 | 80.252 | 58 |
| Fixed | 150 / 15 | 2% | 674.51 | 1030.67 | 75.148 | 58 |

Each profile/revision pair was run once in this comparison. In the last
row, 3.91% of captured audio was missing. Waking on capture removes a
periodic scheduling delay. A stalled writer or a descheduled service thread
can still exhaust the bounded queue.

Repeating the 150 ms / 15 ms / 2% profile on the fixed build with a
32 KiB queue and 16 KiB trim target produced 30.392 s missing across 38
of 64 legs, with 135 trims, P95 957.85 ms and P99 1285.78 ms. Compared
with the 8 KiB run, it lost 44.756 s less audio (59.6% fewer missing
samples), while P95 increased by 283.34 ms and P99 by 255.11 ms.
Both queue sizes had one run on this build with this seed.

## Capture lifecycle regressions — 2026-12-05

- A live SIP re-INVITE changes PCMU 8 kHz to L16 16 kHz on the same leg.
  The old segment ends with `media_format_changed`. Starting again on the same
  socket returns the new negotiated format and the expected 660 Hz read tone.
- At 48 kHz/20 ms with a 1920-byte queue, stereo start returns
  `queue_too_small` and 3840 required bytes. The rejected export leaves the
  connection idle. Mono succeeds on the same leg and socket with an exact fit.
- Inbound WS and WSS distinguish client stop, FreeSWITCH stop and hangup.
  FreeSWITCH stop leaves the leg alive for immediate rebind. Outbound mode
  retains its prior reason and normal WebSocket close.

The complete integration suite passed on macOS arm64 FS 1.11.4 and Alpine
3.22 aarch64 FS 1.10.12, with 100 reuse cycles per WS and WSS listener.
On Alpine, Clang 20.1.8 AddressSanitizer and UndefinedBehaviorSanitizer also
passed the suite including module reload with ELF global instrumentation.

On macOS arm64 FS 1.10.13-dev, Apple Clang 21 ASan crashed in
`__asan_register_globals` inside the bundle constructor during the reload
after the invalid-certificate test, even with explicit global registration.
The full ASan/UBSan suite passed with `-mllvm -asan-globals=0` (module heap
and stack checks active, global redzones disabled on macOS). Both sanitizer
runs instrumented the module and disabled leak detection.

### Concurrent SIP media

On a 10-core Apple M4, macOS arm64, FS 1.11.4 and libwebsockets 4.3.5, the
isolated runner originated 64 SIP calls to its own Sofia profile over loopback.
32 calls exported PCMU 8 kHz mono write audio and 32 exported L16 48 kHz
stereo audio. The client maintained 32 WS and 32 WSS connections. In round
two every connection captured a different leg. Each round ran for 30 seconds.
Each leg had its own write-track tone. Timings start on ready sockets at the
start request and end on receipt of the first binary PCM.

| Queue / trim per leg | Round | First PCM p50 / p95 / p99 (ms) | Received PCM bytes | Queue drop operations | Min PCM duration / wall time |
| --- | --- | --- | ---: | ---: | ---: |
| 8192 / 4096 B | 1 | 21.1 / 21.5 / 200.7 | 199801600 | 0 | 0.999 |
| 8192 / 4096 B | 2 | 18.4 / 26.4 / 26.5 | 198475904 | 24 | 0.991 |
| 32768 / 16384 B | 1 | 27.6 / 28.2 / 130.7 | 199722880 | 0 | 0.999 |
| 32768 / 16384 B | 2 | 19.0 / 33.0 / 33.2 | 199819200 | 0 | 1.000 |

The default queue failed the zero-drop check. All 128 captures in the 32 KiB
run passed the tone, duration, stop and reuse checks. After close the runner
verified that all bindings and connections had been released. For the 32 KiB
run, roughly one-second samples of the entire FS process showed a median CPU
of 113.9% (100% is one core), a peak RSS of 1446 MiB and a peak of 222 open
file descriptors. The process handled both SIP endpoints of every test call.

To reproduce, run `LOAD_LEGS=64 LOAD_SECONDS=30 sh tests/run-integration.sh`
and repeat with `LOAD_QUEUE_BYTES=32768`. Queue pressure and latency depend
on host scheduling, media format and workload. This is a short local run.

### Receiver pause and resume

After an 8 s read pause the first audio delivered to the client was about
8 s old with either PCM queue. With the OS-default TCP receive setting, all
single-leg 2 s pauses preserved the source audio. All 8 s pauses produced
gaps. Increasing the module queue from 8 to 32 KiB reduced the number of
queue trims more than it reduced the amount of missing audio.

The test ran against commit `46efaee` on the same Apple M4 and FS 1.11.4 as
the concurrent SIP test. A local SIP peer sent one numbered L16 RTP packet
every 10 ms. The module exported 48 kHz stereo over plain WS. The client stopped
socket transport reads and application consumption together, then drained as
fast as it could. The RTP sender continued throughout each pause.

- **First audio age** is the elapsed monotonic time from RTP send to the return
  of the first resumed WS receive, using the oldest marked samples in that
  message. Both endpoints used the same host clock.
- **Catch-up** runs from resuming reads to the first message whose oldest
  audio is at most 50 ms old, sustained for 500 ms with at most 50 ms between
  deliveries. The reported time excludes the 500 ms confirmation period.
- **Missing audio** comes from gaps in the numbered read-track sample pairs
  between the last pre-pause sample and the end of confirmation, including
  gaps inside WS messages. **Queue drop operations** are the module's per-export
  counter delta. A single operation can discard multiple media frames.

Each row below summarizes three fresh subscriptions. Each of the four
configurations also ran a zero-pause control. All four controls had zero
missing samples and zero queue drops. The one-second pre-pause P95 age across
the 40 single-leg trials was 10.1–11.6 ms. The 8192 B TCP setting was a
client socket request. macOS can adjust TCP buffers after connection setup.

| Client TCP receive setting | Module queue | Pause (s) | First audio age (ms), median | Catch-up (ms), median [range] | Missing audio (ms), range | Queue drop operations, range |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| OS default | 8 KiB | 0.25 | 251.0 | 3.7 [3.2–4.9] | 0.0 | 0 |
| OS default | 8 KiB | 2 | 1999.6 | 29.3 [22.0–29.7] | 0.0 | 0 |
| OS default | 8 KiB | 8 | 8003.4 | 52.4 [52.0–57.2] | 3897.3–3917.3 | 195–196 |
| OS default | 32 KiB | 0.25 | 251.1 | 2.8 [2.5–3.8] | 0.0 | 0 |
| OS default | 32 KiB | 2 | 1995.0 | 27.5 [27.2–289.5] | 0.0 | 0 |
| OS default | 32 KiB | 8 | 8000.6 | 51.0 [48.2–55.8] | 3764.7–3844.7 | 47–48 |
| 8192 B requested | 8 KiB | 0.25 | 245.9 | 3.8 [3.5–4.4] | 0.0 | 0 |
| 8192 B requested | 8 KiB | 2 | 1996.2 | 28.6 [28.0–29.0] | 0.0 | 0 |
| 8192 B requested | 8 KiB | 8 | 7995.6 | 38.3 [37.0–39.1] | 5637.3–5677.3 | 282–284 |
| 8192 B requested | 32 KiB | 0.25 | 250.1 | 4.1 [3.5–4.4] | 0.0 | 0 |
| 8192 B requested | 32 KiB | 2 | 1997.3 | 27.5 [22.8–28.7] | 0.0 | 0 |
| 8192 B requested | 32 KiB | 8 | 7997.6 | 32.3 [29.0–32.7] | 5529.3 | 69 |

For the 2 s / 32 KiB / OS-default case, recovery took 27.2, 27.5 and 289.5 ms
across the three trials, all with zero missing samples. Fast draining measures
delivery to the test application. Playback
or ASR can build an additional backlog. The module queue bounds PCM bytes
inside FreeSWITCH. Older audio may already be buffered farther along the
connection when the client resumes.

**64 concurrent legs.** One marked WS leg paused while 63 other SIP legs
streamed on independent WS/WSS connections, with an OS-default TCP receive
setting on the probe and 32 KiB module queues. One trial ran per pause.
The same 63 legs were bound and their sent counters advanced across the probes.
The background consumers passed both rounds with zero module queue drops.

| Pause (s) | First audio age (ms) | Catch-up (ms) | Missing audio (ms) | Queue drop operations |
| ---: | ---: | ---: | ---: | ---: |
| 2 | 1998.5 | 22.0 | 0.0 | 0 |
| 8 | 7999.9 | 44.7 | 3764.7 | 47 |

The [test commands](../tests/README.md#pause-and-resume-latency) reproduce the
single-leg matrix and concurrent probe. These measurements cover loopback
delivery through the application receive call. WAN transport, playback pacing
and downstream processing were outside the timed path.

### 64 concurrent WSS streams under network impairment

Each of 64 concurrent SIP calls exported 16 kHz, signed 16-bit stereo PCM
in 20 ms frames over its own authenticated, certificate-verified WSS connection.
All receivers read continuously. Each run used the shipping 8192 B PCM queue
and 4096 B trim threshold. This format generates 64,000 PCM bytes/s per leg,
or 32.768 Mbit/s across the 64 streams before overhead. All legs shared the
same 30-second capture window after setup and warm-up.

| Run | Nominal RTT / one-way jitter (ms) | Random loss per direction | WSS ping RTT P50 (ms) | Capture → receive P95 (ms) | P99 (ms) | Worst leg P99 (ms) | Missing audio, all legs (ms) | Legs with gaps |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| clean | 0 / 0 | 0% | 0.38 | 11.16 | 11.93 | 13.01 | 0 | 0/64 |
| metro | 20 / 2 | 0% | 20.62 | 20.37 | 21.54 | 21.84 | 0 | 0/64 |
| wan | 80 / 8 | 0% | 82.09 | 54.10 | 56.38 | 56.89 | 0 | 0/64 |
| lossy | 80 / 8 | 0.5% | 82.48 | 69.85 | 144.62 | 530.84 | 168 | 2/64 |
| severe | 150 / 15 | 2% | 214.85 | 644.44 | 1014.29 | 1767.57 | 71572 | 58/64 |
| severe-repeat | 150 / 15 | 2% | 252.03 | 696.44 | 1017.34 | 2082.93 | 70476 | 61/64 |

At 80 ms nominal RTT with 8 ms one-way jitter, adding 0.5% loss raised the
pooled P99 from 56.38 to 144.62 ms. Two legs lost 168 ms combined (0.0088%
of captured audio). An earlier run of that same profile had no missing
samples and a 149.50 ms P99. At 150 ms RTT and 2% loss, both seeds produced
a pooled P99 just over a second and lost 3.67–3.73% of captured audio.
The longest gap on one leg reached 1.376 s. Every leg with missing samples
also recorded module queue trims. TCP recovered many dropped packets, while
the finite PCM queue could discard captured audio before TCP accepted it.
These short runs characterize continuously reading clients on the specified
link profiles. Deployments requiring complete audio or a tight tail-latency
target under heavy loss need a separate acceptance criterion and test.

Both directions had a separate Linux netem queue scoped to the IPv4 WSS
port. Delay jitter was uniform with a FIFO child to preserve packet order.
The link MTU was 1500 B, with TSO, GSO and GRO disabled, and no explicit
bandwidth cap. SIP, RTP and the FreeSWITCH control socket used the unshaped
band. WSS Ping/Pong on rotating, streaming connections checked the effective
RTT. Packet and TCP counter snapshots bracket the measurement window. TCP
retransmissions come from the isolated namespace. Packet drops include data or ACKs and are
counted separately from missing PCM. The module's per-leg trim counters cover
subscription start through a management snapshot after the window drained.
One trim can discard multiple frames.

| Run | Captured stereo sample instants | Missing instants | Longest single gap (ms) | Dropped packets, server → client | Dropped packets, client → server | TCP retransmitted segments | Queue trims to post-window snapshot |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| clean | 30,720,000 | 0 | 0 | 0 | 0 | 0 | 0 |
| metro | 30,649,600 | 0 | 0 | 0 | 0 | 2 | 0 |
| wan | 30,720,000 | 0 | 0 | 0 | 0 | 4 | 0 |
| lossy | 30,714,240 | 2,688 | 56 | 520 | 314 | 616 | 3 |
| severe | 30,720,000 | 1,145,152 | 596 | 1,532 | 1,387 | 2,151 | 1,343 |
| severe-repeat | 30,720,000 | 1,127,616 | 1376 | 1,558 | 1,380 | 2,174 | 1,323 |

**Measurement boundary.** A benchmark-only linker wrapper timestamped each
successful media-bug read with `CLOCK_MONOTONIC` and marked the PCM with its
leg and absolute sample index before queue admission. A stereo sample instant
contains one sample per track. All instants in a capture frame share its
timestamp. Marking and writing the capture ledger are included in the timing.
The receiver timestamped each decrypted WebSocket message as
`recv` returned, before decoding the marks. P95 and P99 are nearest ranks
over received sample instants pooled across all 64 legs. The worst-leg column
takes the maximum of the 64 per-leg P99s. Packetization before the capture
callback, playback and ASR processing are outside this interval.

The sender ledger defines the denominator, including captures at both window
edges. Each receiver had to pass the end of its own window before shutdown.
The comparison checks every marked sample, including partial-frame gaps,
duplicates, out-of-order samples and cross-leg delivery. All subscriptions
had to acknowledge stop and disappear from the connection registry.

The runs used Alpine 3.22.8 aarch64, Linux 6.12.115, six guest vCPUs,
FreeSWITCH 1.10.12, libwebsockets 4.3.5 and Python websockets 16.1.1.
The module sources were at `46efaee`. Only the isolated benchmark binary
had the capture wrapper. The five profiles used base seed 4200, with 5300
for the severe repeat. Each direction added its band number to that seed.
The ordinary module build then passed the SIP/WS/WSS integration suite
(2,030 checks, 100 reuse cycles per listener). The PCM queue tests and both
capture-window accounting controls also passed.
Reproduce with the [weak-network runner](../tests/README.md#capture-to-client-latency-under-impaired-wss).

#### Comparing the 8 KiB and 32 KiB PCM queues

The 32 KiB runs used the same 64 continuously reading WSS clients, six-vCPU VM,
16 kHz stereo PCM and 30-second window as the 8 KiB results above. The queue
cap and trim target changed together from 8192/4096 to 32768/16384 bytes.
Each profile used the same per-direction netem options and seeds as its reference.
All 64 live subscriptions reported the requested queue capacity.
The module and benchmark sources were from `5ecb538`.

The following deltas subtract the earlier 8 KiB result from the new 32 KiB
result. A positive latency delta means later delivery. Saved audio is the
reduction in missing duration, summed across all legs.

| Run | Missing audio 8 → 32 KiB (s) | Audio saved (s) | 32 KiB P95 (Δ ms) | 32 KiB P99 (Δ ms) | Legs with gaps 8 → 32 KiB | Worst leg P99 8 → 32 KiB (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| clean | 0.000 → 0.000 | 0.000 | 11.20 (+0.04) | 12.23 (+0.30) | 0 → 0 | 13.01 → 12.91 |
| metro | 0.000 → 0.000 | 0.000 | 20.32 (-0.05) | 21.52 (-0.02) | 0 → 0 | 21.84 → 21.76 |
| wan | 0.000 → 0.000 | 0.000 | 54.18 (+0.08) | 56.40 (+0.02) | 0 → 0 | 56.89 → 56.85 |
| lossy | 0.168 → 0.000 | 0.168 | 70.55 (+0.70) | 148.37 (+3.75) | 2 → 0 | 530.84 → 791.89 |
| severe | 71.572 → 31.636 | 39.936 | 946.33 (+301.89) | 1329.64 (+315.35) | 58 → 37 | 1767.57 → 2184.46 |
| severe-repeat | 70.476 → 40.880 | 29.596 | 976.05 (+279.61) | 1511.01 (+493.67) | 61 → 33 | 2082.93 → 3020.19 |

For the three lossy runs, an additional 8 KiB control ran on the same VM
boot as the 32 KiB case. Runs were serial. The order of the two sizes was
reversed between the two severe seeds. Identical seeds configure the same
impairment process, while TCP timing changes which packets it affects.

| Run | Fresh 8 KiB loss (s) | Audio saved by 32 KiB (s) | Relative loss reduction | Fresh 8 KiB P95 / P99 (ms) | 32 KiB ΔP95 / ΔP99 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| lossy | 0.000 | 0.000 | n/a | 72.11 / 150.03 | -1.56 / -1.66 |
| severe | 62.148 | 30.512 | 49.10% | 672.90 / 970.42 | +273.43 / +359.22 |
| severe-repeat | 74.300 | 33.420 | 44.98% | 753.04 / 1056.75 | +223.01 / +454.26 |

Keep the release default at 8192/4096 bytes for real-time subscriptions.
The loss-free profiles delivered complete captured audio at both settings.
In the lossy 80 ms profile, the fresh 8 KiB control and 32 KiB run both
delivered all captured samples. The earlier 8 KiB run had lost 168 ms.

In the two severe runs, 1.65% and 2.13% of captured audio was still
missing with 32 KiB. The worst single leg's P99 reached 3.02 s.

For deployments that prioritize transcription completeness and can accept
later delivery, 32768/16384 bytes is a useful override. Under severe loss
the larger queue preserved more audio, but gaps remained and the received
audio had a longer latency tail. Percentiles include only delivered samples.
The 32 KiB queue can deliver older audio that the smaller queue discards.

At this PCM rate, the two caps hold 128 ms and 512 ms of audio respectively.
They bound module queue capacity. Actual delivery delay also includes TCP
and client buffering. At 8 kHz mono, the same caps hold 512 ms and 2.048 s.
Increasing the cap allocates an additional 24 KiB per active leg, or 1.5 MiB
across 64 active legs.

To reproduce the 32 KiB series, set `LOAD_QUEUE_BYTES=32768` for each of the
five profiles in the weak-network runner. Repeat `severe` with
`WEAKNET_SEED=5300`. Set `LOAD_QUEUE_BYTES=8192` for a matching control.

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
