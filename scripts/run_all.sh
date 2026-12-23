#!/usr/bin/env bash
# run_all.sh -- the full comparison, configurations interleaved within each repetition
# (rep 1: path1, path2, rack, mptcp; rep 2: ...), so slow drift on the node affects all equally.
#
# Usage: sudo ./run_all.sh [-c "path1 path2 rack mptcp"] [-a spray|pin1] [-t sec] [-n reps] [-o omit] [-p]
#   -c   configurations to run, any of: path1 path2 rack rack_pin1 rack_ctrl rack_ctrl_pin1
#        rack_ran rack_ran_pin1 mptcp   (default: path1 path2 rack mptcp)
#        rack_ctrl* = closed-loop delay-equalizing spraying measured at the receiver
#                     (spray_ctrl.py; tuning via CTRL_PERIOD / CTRL_OPTS environment variables)
#        rack_ran*  = RAN-informed spraying: ran_ctrl.py fed by the FlexRIC xApp (must be running,
#                     notes/flexric_setup.md); tuning via RAN_CTRL_OPTS
#        While the xApp runs, every other configuration also records the RAN state (ran.csv;
#        RAN_OBSERVE in config.sh).
#   -a   ACK mode for "rack", "rack_ctrl" and "rack_ran" (spray|pin1); the *_pin1 configs always use pin1
#   -t/-n/-o/-p as in run_rack.sh
# Results: $RESULTS_DIR/<stamp>_all/<config>/repNN/

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"
require_root

CONFIGS="path1 path2 rack mptcp"; ACK=spray; PCAP=""
while [ $# -gt 0 ]; do
  case "$1" in
    -c) CONFIGS=$2; shift 2 ;;
    -a) ACK=$2; shift 2 ;;
    -t) DURATION=$2; shift 2 ;;
    -n) REPS=$2; shift 2 ;;
    -o) OMIT=$2; shift 2 ;;
    -p) PCAP=pcap; shift ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) die "unknown option $1" ;;
  esac
done
if [[ " $CONFIGS " == *" rack_ran"* ]]; then
  xapp_running || die "rack_ran needs the FlexRIC xApp ($XAPP_BIN) running: see notes/flexric_setup.md"
fi
if [[ " $CONFIGS " == *" mptcp "* ]]; then
  command -v mptcpize >/dev/null || die "mptcpize not found on the host"
  dx sh -c 'command -v mptcpize' >/dev/null || die "mptcpize not found in $EXTDN"
fi

discover; check_tunnels; set_gso
new_run_dir "all"
log "configs: $CONFIGS | reps: $REPS | duration: ${DURATION}s"
ran_observe_on && log "RAN state recorded in every run (FlexRIC xApp running)"

for rep in $(seq 1 "$REPS"); do
  for c in $CONFIGS; do
    d=$(printf "%s/%s/rep%02d" "$RUN_DIR" "$c" "$rep"); mkdir -p "$d"
    log "[$c] rep $rep/$REPS"
    RAN_REC=0                               # one_run starts ran_ctrl.py: observe (other configs) / control
    [[ "$c" != rack_ran* ]] && ran_observe_on && RAN_REC=observe
    case "$c" in
      path1|path2)
        set_paths "$c"
        write_meta "$d" config="single_$c" mode=gre path="$c" rep="$rep"
        one_run "$d" root "$SRV_IP" "$CLI_IP" "$CLI_IP" "$SRV_IP" "" "$PCAP" ;;
      rack|rack_pin1)
        a=$ACK; [ "$c" = rack_pin1 ] && a=pin1
        set_paths rr "$a"
        write_meta "$d" config="rack_rr" mode=gre ack="$a" rep="$rep"
        one_run "$d" root "$SRV_IP" "$CLI_IP" "$CLI_IP" "$SRV_IP" "" "$PCAP" ;;
      rack_ctrl|rack_ctrl_pin1)
        a=$ACK; [ "$c" = rack_ctrl_pin1 ] && a=pin1
        ( unset P2; set_paths rr "$a" )      # start from plain round-robin; the controller takes over
        P2=ctrl write_meta "$d" config="rack_ctrl" mode=gre ack="$a" rep="$rep"
        start_ctrl "$d"
        one_run "$d" root "$SRV_IP" "$CLI_IP" "$CLI_IP" "$SRV_IP" "" "$PCAP"
        stop_ctrl
        tail -1 "$d/ctrl.log" >&2 ;;
      rack_ran|rack_ran_pin1)
        a=$ACK; [ "$c" = rack_ran_pin1 ] && a=pin1
        ( unset P2; set_paths rr "$a" )      # start from plain round-robin; ran_ctrl.py takes over
        P2=ran write_meta "$d" config="rack_ran" mode=gre ack="$a" rep="$rep"
        RAN_REC=control one_run "$d" root "$SRV_IP" "$CLI_IP" "$CLI_IP" "$SRV_IP" "" "$PCAP"
        tail -1 "$d/ran_ctrl.log" >&2 ;;
      mptcp)
        set_paths path1
        write_meta "$d" config="mptcp" mode=gre rep="$rep"
        ip mptcp endpoint show > "$d/mptcp_endpoints.txt" 2>&1
        one_run "$d" root "$MP_SRV_IP" "$VETH_MAIN1_IP" "$VETH_MAIN1_IP" "$MP_SRV_IP" mptcp "$PCAP" ;;
      *) die "unknown config '$c'" ;;
    esac
    sleep "$PAUSE"
  done
done
set_paths path1
log "done: $RUN_DIR"
python3 "$SCRIPT_DIR/summarize.py" "$RUN_DIR" || true
