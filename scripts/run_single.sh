#!/usr/bin/env bash
# run_single.sh -- single-path baseline (downlink TCP, ext-dn -> client), with metrics.
#
# Usage: sudo ./run_single.sh <path1|path2> [-m gre|direct] [-t sec] [-n reps] [-o omit] [-p]
#   -m gre     (default) same endpoints as the multipath runs (30.30.30.2 -> 30.30.30.1 over GRE),
#              all packets forced onto one path: the fair baseline for RACK spraying
#   -m direct  ext-dn -> UE tunnel IP, no GRE (client runs inside the UE namespace)
#   -t/-n/-o   duration, repetitions, omitted slow-start seconds (defaults in config.sh)
#   -p         also capture packet headers at the merge point (veth-main1/2)

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"
require_root

PATH_SEL=${1:-}; shift || true
[[ "$PATH_SEL" == path1 || "$PATH_SEL" == path2 ]] || { sed -n '2,10p' "$0"; exit 1; }
MODE=gre; PCAP=""
while [ $# -gt 0 ]; do
  case "$1" in
    -m) MODE=$2; shift 2 ;;
    -t) DURATION=$2; shift 2 ;;
    -n) REPS=$2; shift 2 ;;
    -o) OMIT=$2; shift 2 ;;
    -p) PCAP=pcap; shift ;;
    *) die "unknown option $1" ;;
  esac
done
[[ "$MODE" == gre || "$MODE" == direct ]] || die "-m must be gre or direct"

discover
[ "$MODE" = gre ] && check_tunnels
set_gso
new_run_dir "single_${PATH_SEL}_${MODE}"

for rep in $(seq 1 "$REPS"); do
  d=$(printf "%s/rep%02d" "$RUN_DIR" "$rep"); mkdir -p "$d"
  log "single $PATH_SEL ($MODE), rep $rep/$REPS"
  if [ "$MODE" = gre ]; then
    set_paths "$PATH_SEL"
    write_meta "$d" config="single_$PATH_SEL" mode=gre path="$PATH_SEL" rep="$rep"
    one_run "$d" root "$SRV_IP" "$CLI_IP" "$CLI_IP" "$SRV_IP" "" "$PCAP"
  else
    set_paths path1      # direct mode does not use the 30.30.30.x flow; keep marks off
    ns=$NS1; ue=$IP_UE1_TUN; [ "$PATH_SEL" = path2 ] && { ns=$NS2; ue=$IP_UE2_TUN; }
    write_meta "$d" config="single_$PATH_SEL" mode=direct path="$PATH_SEL" rep="$rep"
    one_run "$d" "$ns" "$IP_CDN" "$ue" "$ue" "" "" "$PCAP"
  fi
  [ "$rep" -lt "$REPS" ] && sleep "$PAUSE"
done
set_paths path1
log "done: $RUN_DIR   (summary: python3 $SCRIPT_DIR/summarize.py $RUN_DIR)"
