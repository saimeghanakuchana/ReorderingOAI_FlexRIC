#!/usr/bin/env bash
# run_mptcp.sh -- MPTCP baseline: one subflow per path (40.0.1.1 and 40.0.2.1 -> 40.1.0.2).
#
# Usage: sudo ./run_mptcp.sh [-t sec] [-n reps] [-o omit] [-p]
#   -t/-n/-o   duration, repetitions, omitted slow-start seconds (defaults in config.sh)
#   -p         also capture packet headers at the merge point (veth-main1/2)
#
# Uses the kernel MPTCP of the host (mptcpize). Scheduler, congestion control and buffer
# settings are recorded in meta.txt; subflow states are in ss_sender.txt.

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"
require_root

PCAP=""
while [ $# -gt 0 ]; do
  case "$1" in
    -t) DURATION=$2; shift 2 ;;
    -n) REPS=$2; shift 2 ;;
    -o) OMIT=$2; shift 2 ;;
    -p) PCAP=pcap; shift ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) die "unknown option $1" ;;
  esac
done
command -v mptcpize >/dev/null || die "mptcpize not found on the host (apt install mptcpd)"
dx sh -c 'command -v mptcpize' >/dev/null || die "mptcpize not found in $EXTDN (docker exec $EXTDN apt install -y mptcpd)"

discover; check_tunnels; set_gso
new_run_dir "mptcp"

for rep in $(seq 1 "$REPS"); do
  d=$(printf "%s/rep%02d" "$RUN_DIR" "$rep"); mkdir -p "$d"
  log "MPTCP, rep $rep/$REPS"
  set_paths path1        # no marks: MPTCP routes by source address (tables 101/102)
  write_meta "$d" config="mptcp" mode=gre rep="$rep"
  ip mptcp endpoint show > "$d/mptcp_endpoints.txt" 2>&1
  one_run "$d" root "$MP_SRV_IP" "$VETH_MAIN1_IP" "$VETH_MAIN1_IP" "$MP_SRV_IP" mptcp "$PCAP"
  [ "$rep" -lt "$REPS" ] && sleep "$PAUSE"
done
log "done: $RUN_DIR   (summary: python3 $SCRIPT_DIR/summarize.py $RUN_DIR)"
