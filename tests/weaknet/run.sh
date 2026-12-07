#!/bin/sh
# Run as root in a disposable Linux test VM with the SIP integration dependencies.
set -eu
repo=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
cd "$repo"
case ${1:-} in
  clean)   delay=0;  jitter=0;  loss=0 ;;
  metro)   delay=10; jitter=2;  loss=0 ;;
  wan)     delay=40; jitter=8;  loss=0 ;;
  lossy)   delay=40; jitter=8;  loss=0.5 ;;
  severe)  delay=75; jitter=15; loss=2 ;;
  *) echo 'Usage: sh tests/weaknet/run.sh clean|metro|wan|lossy|severe' >&2; exit 2 ;;
esac
out=$(mktemp -d "${TMPDIR:-/tmp}/ws-weaknet.XXXXXX")
echo "Weak-network trace and results: $out"
export WEAKNET_PROFILE=$1 WEAKNET_LOSS=$loss WEAKNET_TRACE="$out/capture.bin"
export MODULE_PATH="$out/mod_ws_media.so" LOAD_LEGS=${LOAD_LEGS:-64} LOAD_SECONDS=${LOAD_SECONDS:-30}
make TARGET="$MODULE_PATH" LDSHARED="-shared -Wl,--wrap=switch_core_media_bug_read tests/weaknet/capture.c"
# The new namespace has only lo. SIP, RTP and the management socket use the
# default band. Two egress filters shape WSS data and ACKs in opposite directions.
unshare --net sh -eu -c '
  ip link set lo mtu 1500 up
  ethtool -K lo tso off gso off gro off
  tc qdisc add dev lo root handle 1: prio bands 3 priomap 2 2 2 2 2 2 2 2 2 2 2 2 2 2 2 2
  band=1
  for field in sport dport; do
    tc filter add dev lo protocol ip parent 1: prio "$band" u32 match ip protocol 6 0xff \
      match ip "$field" 18443 0xffff flowid "1:$band"
    tc qdisc add dev lo parent "1:$band" handle "${band}0:" netem limit 20000 \
      delay "${1}ms" "${2}ms" loss random "${3}%" seed "$((${WEAKNET_SEED:-4200} + band))"
    tc qdisc add dev lo parent "${band}0:1" pfifo limit 20000
    band=$((band + 1))
  done
  exec sh tests/run-integration.sh
' sh "$delay" "$jitter" "$loss"
