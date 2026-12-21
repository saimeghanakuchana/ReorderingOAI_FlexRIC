#!/usr/bin/env bash
# run_rack.sh -- single TCP connection (RACK) with per-packet round-robin spraying over both paths.
#
# Usage: sudo ./run_rack.sh [-a spray|pin1] [-t sec] [-n reps] [-o omit] [-p]
#   -a spray   (default) uplink ACKs are sprayed over both paths as well
#   -a pin1    uplink ACKs stay on path 1 (as in real dual connectivity); downlink still sprayed
#   -t/-n/-o   duration, repetitions, omitted slow-start seconds (defaults in config.sh)
#   -p         also capture packet headers at the merge point (veth-main1/2)
#
# The congestion control / RACK settings used are those of the ext-dn sender (recorded in meta.txt).

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"
require_root

ACK=spray; PCAP=""
while [ $# -gt 0 ]; do
  case "$1" in
    -a) ACK=$2; shift 2 ;;
    -t) DURATION=$2; shift 2 ;;
    -n) REPS=$2; shift 2 ;;
    -o) OMIT=$2; shift 2 ;;
    -p) PCAP=pcap; shift ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) die "unknown option $1" ;;
  esac
done
[[ "$ACK" == spray || "$ACK" == pin1 ]] || die "-a must be spray or pin1"

discover; check_tunnels; set_gso
new_run_dir "rack_rr_ack-${ACK}"

for rep in $(seq 1 "$REPS"); do
  d=$(printf "%s/rep%02d" "$RUN_DIR" "$rep"); mkdir -p "$d"
  log "RACK round-robin (ACKs: $ACK), rep $rep/$REPS"
  set_paths rr "$ACK"
  write_meta "$d" config="rack_rr" mode=gre ack="$ACK" rep="$rep"
  one_run "$d" root "$SRV_IP" "$CLI_IP" "$CLI_IP" "$SRV_IP" "" "$PCAP"
  [ "$rep" -lt "$REPS" ] && sleep "$PAUSE"
done
set_paths path1
log "done: $RUN_DIR   (summary: python3 $SCRIPT_DIR/summarize.py $RUN_DIR)"
