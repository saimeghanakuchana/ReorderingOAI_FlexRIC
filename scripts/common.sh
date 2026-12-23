#!/usr/bin/env bash
# common.sh -- helpers shared by setup_multipath.sh and the run_*.sh scripts.
# Sourced, not executed.

set -o pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=config.sh
source "$SCRIPT_DIR/config.sh"

log()  { echo "[$(date +%H:%M:%S)] $*" >&2; }
die()  { log "ERROR: $*"; exit 1; }
require_root() { [ "$EUID" -eq 0 ] || die "run with sudo"; }

nsx() { local n=$1; shift; ip netns exec "$n" "$@"; }     # run in a UE namespace
dx()  { docker exec "$EXTDN" "$@"; }                       # run in the ext-dn container

ue_tun_ip() { nsx "$1" ip -o -4 addr show dev "$UE_TUN_DEV" 2>/dev/null | awk '{print $4}' | cut -d/ -f1; }
extdn_ip()  { docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$EXTDN"; }

# Sets IP_UE1_TUN, IP_UE2_TUN, IP_CDN; fails if a UE is not attached.
discover() {
  docker inspect "$EXTDN" >/dev/null 2>&1 || die "container $EXTDN not running (core network up?)"
  ip netns list | grep -qw "$NS1" || die "namespace $NS1 missing (run: setup_multipath.sh netns)"
  ip netns list | grep -qw "$NS2" || die "namespace $NS2 missing (run: setup_multipath.sh netns)"
  IP_UE1_TUN=$(ue_tun_ip "$NS1"); IP_UE2_TUN=$(ue_tun_ip "$NS2"); IP_CDN=$(extdn_ip)
  [ -n "$IP_UE1_TUN" ] || die "UE1 has no address on $UE_TUN_DEV in $NS1 (UE1 attached?)"
  [ -n "$IP_UE2_TUN" ] || die "UE2 has no address on $UE_TUN_DEV in $NS2 (UE2 attached?)"
  [ -n "$IP_CDN" ]     || die "could not read the IP of $EXTDN"
}

# Fails if the GRE endpoints do not match the current UE addresses (e.g. a UE re-attached).
check_tunnels() {
  local t
  t=$(nsx "$NS1" ip tunnel show gre1 2>/dev/null)
  [[ "$t" == *"local $IP_UE1_TUN"* && "$t" == *"remote $IP_CDN"* ]] || die "gre1 in $NS1 is stale or missing: '$t' (run: setup_multipath.sh net)"
  t=$(nsx "$NS2" ip tunnel show gre2 2>/dev/null)
  [[ "$t" == *"local $IP_UE2_TUN"* && "$t" == *"remote $IP_CDN"* ]] || die "gre2 in $NS2 is stale or missing: '$t' (run: setup_multipath.sh net)"
  t=$(dx ip tunnel show gre1 2>/dev/null)
  [[ "$t" == *"remote $IP_UE1_TUN"* ]] || die "gre1 in $EXTDN is stale or missing: '$t' (run: setup_multipath.sh net)"
  t=$(dx ip tunnel show gre2 2>/dev/null)
  [[ "$t" == *"remote $IP_UE2_TUN"* ]] || die "gre2 in $EXTDN is stale or missing: '$t' (run: setup_multipath.sh net)"
}

# ---- path selection for the 30.30.30.x flow --------------------------------------
# set_paths <mode> [ack]
#   mode: path1 | path2 | rr      (rr = round-robin per-packet spraying, downlink)
#   P2 (environment, optional): share of downlink packets sent on path 2, e.g. P2=0.42. Unset = exact
#        round-robin (every 2nd packet). Set = weighted random split. ACKs (uplink) are not affected.
#   ack : spray | pin1            (rr only: uplink ACKs sprayed too, or kept on path 1)
# Only the 30.30.30.x flow is marked; MPTCP (40.x) traffic is never touched.
set_paths() {
  local mode=$1 ack=${2:-spray}
  dx iptables -t mangle -F OUTPUT || die "cannot flush mangle OUTPUT in $EXTDN"
  iptables -t mangle -F OUTPUT    || die "cannot flush mangle OUTPUT in root ns"
  case "$mode" in
    path1) ;;   # no marks: main routes = gre1 (downlink) / veth-main1 (uplink)
    path2)
      dx iptables -t mangle -A OUTPUT -s "$SRV_IP/32" -d "$CLI_IP/32" -j MARK --set-mark "$MARK"
      iptables    -t mangle -A OUTPUT -s "$CLI_IP/32" -d "$SRV_IP/32" -j MARK --set-mark "$MARK" ;;
    rr)
      if [[ "${P2:-}" == */* ]]; then
        # deterministic weighted spraying: P2=k/n puts k of every n bursts on path 2, evenly spaced.
        # One nth rule per path-2 slot; MARK does not stop traversal, so every rule counts every
        # packet and the rules match disjoint phases (--packet = initial counter offset).
        local k=${P2%/*} n=${P2#*/} j
        [ "$k" -ge 1 ] 2>/dev/null && [ "$k" -lt "$n" ] || die "P2=$P2: need k/n with 1 <= k < n"
        for ((j = 0; j < k; j++)); do
          dx iptables -t mangle -A OUTPUT -s "$SRV_IP/32" -d "$CLI_IP/32" \
             -m statistic --mode nth --every "$n" --packet $(( j * n / k )) -j MARK --set-mark "$MARK"
        done
      elif [ -n "${P2:-}" ]; then
        # random weighted spraying: each burst goes to path 2 with probability P2 (e.g. P2=0.45)
        dx iptables -t mangle -A OUTPUT -s "$SRV_IP/32" -d "$CLI_IP/32" \
           -m statistic --mode random --probability "$P2" -j MARK --set-mark "$MARK"
      else
        dx iptables -t mangle -A OUTPUT -s "$SRV_IP/32" -d "$CLI_IP/32" \
           -m statistic --mode nth --every 2 --packet 0 -j MARK --set-mark "$MARK"
      fi
      dx iptables -t mangle -A OUTPUT -m mark --mark "$MARK" -j RETURN
      if [ "$ack" = spray ]; then
        iptables -t mangle -A OUTPUT -s "$CLI_IP/32" -d "$SRV_IP/32" \
           -m statistic --mode nth --every 2 --packet 0 -j MARK --set-mark "$MARK"
        iptables -t mangle -A OUTPUT -m mark --mark "$MARK" -j RETURN
      elif [ "$ack" != pin1 ]; then die "unknown ack mode '$ack' (spray|pin1)"; fi ;;
    *) die "unknown path mode '$mode' (path1|path2|rr)" ;;
  esac
  dx ip route flush cache 2>/dev/null; ip route flush cache 2>/dev/null
  return 0
}

# ---- spraying granularity -------------------------------------------------------
# gso_of <dev>: gso_max_segs of an ext-dn device, read from 'ip -d link' ("?" if not shown)
gso_of() {
  local v
  v=$(dx ip -d link show dev "$1" 2>/dev/null | grep -o 'gso_max_segs [0-9]*' | awk '{ print $2 }')
  echo "${v:-?}"
}
# gso_state: one value if gre1 and gre2 agree (e.g. "1"), else "gre1/gre2" (e.g. "1/65535")
gso_state() { local a b; a=$(gso_of gre1); b=$(gso_of gre2); [ "$a" = "$b" ] && echo "$a" || echo "$a/$b"; }
# set_gso: check GSO_MAX_SEGS on ext-dn gre1/gre2 (see config.sh); tries 'ip link set' (newer kernels
# can change it on a live device). TCP reads the limit when a connection starts. setup_multipath.sh
# net re-creates the tunnels with the value if the kernel cannot change it (see gre_up there).
set_gso() {
  local g
  for g in gre1 gre2; do
    [ "$(gso_of "$g")" = "$GSO_MAX_SEGS" ] && continue
    dx ip link set dev "$g" gso_max_segs "$GSO_MAX_SEGS" 2>/dev/null
    [ "$(gso_of "$g")" = "$GSO_MAX_SEGS" ] \
      || log "WARNING: ext-dn $g gso_max_segs is $(gso_of "$g"), wanted $GSO_MAX_SEGS (run: sudo ./setup_multipath.sh net)"
  done
}

# ---- closed-loop spraying (spray_ctrl.py) -------------------------------------------
# start_ctrl <rep-dir>: delay-equalizing controller for the 30.30.30.x flow; it rewrites the ext-dn
# spraying rules every CTRL_PERIOD s. Extra options for spray_ctrl.py: CTRL_OPTS (e.g. "--kp 0.004").
start_ctrl() {
  local d=$1
  # shellcheck disable=SC2086
  python3 "$SCRIPT_DIR/spray_ctrl.py" --extdn "$EXTDN" --if1 "$VETH_MAIN1" --if2 "$VETH_MAIN2" \
    --src "$SRV_IP" --dst "$CLI_IP" --mark "$MARK" --period "${CTRL_PERIOD:-0.03}" \
    --log "$d/ctrl.csv" ${CTRL_OPTS:-} > "$d/ctrl.log" 2>&1 & CTRL_PID=$!
  sleep 1
  kill -0 "$CTRL_PID" 2>/dev/null || die "spray_ctrl.py did not start (see $d/ctrl.log)"
}
stop_ctrl() { kill -TERM "$CTRL_PID" 2>/dev/null; wait "$CTRL_PID" 2>/dev/null; return 0; }

# ---- RAN-informed spraying (ran_ctrl.py, fed by the FlexRIC xApp) -------------------------
xapp_running() { pgrep -f "$XAPP_BIN" >/dev/null 2>&1; }
# ran_observe_on: should the other configurations record the RAN state? (RAN_OBSERVE in config.sh)
ran_observe_on() { case "${RAN_OBSERVE:-auto}" in 1) return 0 ;; 0) return 1 ;; *) xapp_running ;; esac; }
# start_ranctrl <rep-dir> <control|observe>
#   control: config rack_ran, writes the spraying rules, log ctrl.csv (options: RAN_CTRL_OPTS)
#   observe: any other config, only records the RAN state and the share it would choose, log ran.csv
start_ranctrl() {
  local d=$1 mode=$2 out opts=""
  if [ "$mode" = control ]; then out="$d/ctrl.csv"; opts=${RAN_CTRL_OPTS:-}; else out="$d/ran.csv"; fi
  # shellcheck disable=SC2086
  python3 "$SCRIPT_DIR/ran_ctrl.py" --mode "$mode" --udp-port "$XAPP_UDP_PORT" --gnb1 "$GNB1_NB_ID" \
    --gnb2 "$GNB2_NB_ID" --extdn "$EXTDN" --if1 "$VETH_MAIN1" --if2 "$VETH_MAIN2" --src "$SRV_IP" \
    --dst "$CLI_IP" --mark "$MARK" --log "$out" $opts > "$d/ran_ctrl.log" 2>&1 & RANCTRL_PID=$!
  sleep 1
  if ! kill -0 "$RANCTRL_PID" 2>/dev/null; then
    RANCTRL_PID=""
    [ "$mode" = control ] && die "ran_ctrl.py did not start (see $d/ran_ctrl.log)"
    log "WARNING: RAN recording did not start: $(tail -1 "$d/ran_ctrl.log" 2>/dev/null); run continues without it"
  fi
}
stop_ranctrl() {
  [ -n "${RANCTRL_PID:-}" ] || return 0
  kill -TERM "$RANCTRL_PID" 2>/dev/null; wait "$RANCTRL_PID" 2>/dev/null; RANCTRL_PID=""
  return 0
}

# ---- run directory / metadata ------------------------------------------------
# new_run_dir <tag> -> sets RUN_DIR (results/<stamp>_<tag>)
new_run_dir() {
  RUN_DIR="$RESULTS_DIR/$(date +%Y%m%d_%H%M%S)_$1"
  mkdir -p "$RUN_DIR" || die "cannot create $RUN_DIR"
  log "results -> $RUN_DIR"
}

# ---- RPS (receive packet steering) --------------------------------------------
# Without RPS a veth/tun processes each packet on the CPU that sent it. OAI writes the rfsim
# sample stream and the UE's user-plane packets from several threads, so consecutive packets of
# one flow were handled on different CPUs in parallel and arrived reordered: ~98 % spurious
# retransmissions on the rfsim TCP connections, occasional 204 ms RTOs that froze one cell
# (rfsim runs in lock-step), and extra single-path reordering in our own flows. RPS hashes every
# flow to one CPU, so its packets stay in order. RPS_CPUS overrides the mask; RPS_CPUS=0 turns it off.
cpu_mask() {
  local n w out=""
  n=$(nproc)
  while [ "$n" -gt 0 ]; do
    if [ "$n" -ge 32 ]; then w=ffffffff; n=$((n - 32)); else w=$(printf '%x' $(( (1 << n) - 1 ))); n=0; fi
    out="$w${out:+,$out}"
  done
  echo "$out"
}
# set_rps: RPS on the receive queues of veth-main1/2 (root) and of every device except lo in the
# UE namespaces (veth, oaitun, gre). Run again after the UEs attached (their tun appears then).
set_rps() {
  local mask=${RPS_CPUS:-$(cpu_mask)} f ns
  for f in /sys/class/net/"$VETH_MAIN1"/queues/rx-*/rps_cpus /sys/class/net/"$VETH_MAIN2"/queues/rx-*/rps_cpus; do
    [ -e "$f" ] && echo "$mask" > "$f"
  done
  for ns in "$NS1" "$NS2"; do
    nsx "$ns" sh -c 'for f in /sys/class/net/*/queues/rx-*/rps_cpus; do case $f in */lo/*) ;; *) echo '"$mask"' > $f ;; esac; done'
  done
  log "RPS mask $mask on veth / UE namespace receive queues"
}
# rps_state: RPS mask of veth-main1 as recorded per run ("0" = off)
rps_state() {
  local m
  m=$(tr -d ',\n' < /sys/class/net/"$VETH_MAIN1"/queues/rx-0/rps_cpus 2>/dev/null) || { echo "?"; return; }
  m=$(echo "$m" | sed 's/^0*//')
  echo "${m:-0}"
}

# write_meta <dir> <key=value>...   (run.env: machine-readable; meta.txt: full state)
# gnb_param <key>: value of "<key> = <value>;" in the gNB configs (GNB_CONFS).
# Prints one value if all configs agree (e.g. "1"), else all of them in order (e.g. "1/0"); "?" if missing.
# Reads the files on disk: restart the gNBs (and re-attach the UEs) after editing them.
gnb_param() {
  local f v vals=()
  for f in $GNB_CONFS; do
    v=$(awk -F'[=;]' -v k="$1" '{key=$1; gsub(/[ \t]/, "", key)} key == k {v=$2; gsub(/[ \t"]/, "", v); print v; exit}' "$f" 2>/dev/null)
    vals+=("${v:-?}")
  done
  if [ "$(printf '%s\n' "${vals[@]}" | sort -u | wc -l)" -eq 1 ]; then echo "${vals[0]}"
  else (IFS=/; echo "${vals[*]}"); fi
}

write_meta() {
  local d=$1; shift
  { for kv in "$@"; do echo "$kv"; done
    echo "ood=$(gnb_param out_of_order_delivery)"; echo "t_reordering=$(gnb_param t_reordering)"
    echo "rps=$(rps_state)"
    echo "p2=${P2:-rr}"
    echo "xapp=$(xapp_running && echo 1 || echo 0)"
    echo "gso_max_segs=$(gso_state)"
    local nm; nm=$(dx tc qdisc show dev gre2 2>/dev/null | awk '/netem/ { for (i = 1; i <= NF; i++) if ($i == "delay" || $i == "rate") printf "%s%s ", $i, $(i+1) }' | sed 's/ $//')
    echo "path2_netem=${nm:-none}"
    echo "ue1_tun=$IP_UE1_TUN"; echo "ue2_tun=$IP_UE2_TUN"; echo "extdn_ip=$IP_CDN"
    echo "duration=$DURATION"; echo "omit=$OMIT"; echo "date=$(date -Is)"
  } > "$d/run.env"
  {
    echo "== date";   date -Is
    echo "== host";   hostname; uname -r
    echo "== repo";   git -C "$REPO_DIR" rev-parse --short HEAD 2>/dev/null; git -C "$REPO_DIR" status --short 2>/dev/null
    echo "== gNB config (pdcp / min_grant_prb)"
    for f in $GNB_CONFS; do echo "-- $f"; grep -E "out_of_order_delivery|t_reordering|min_grant_prb|dl_carrierBandwidth|absoluteFrequencySSB" "$f" 2>/dev/null; done
    echo "== sysctl root";   sysctl net.ipv4.tcp_recovery net.ipv4.tcp_congestion_control net.ipv4.tcp_reordering net.ipv4.tcp_sack net.ipv4.tcp_dsack net.ipv4.tcp_rmem net.ipv4.tcp_wmem net.mptcp.enabled 2>/dev/null
    echo "== sysctl ext-dn"; dx sysctl net.ipv4.tcp_recovery net.ipv4.tcp_congestion_control net.ipv4.tcp_reordering net.ipv4.tcp_sack net.ipv4.tcp_dsack net.ipv4.tcp_rmem net.ipv4.tcp_wmem net.mptcp.enabled 2>/dev/null
    echo "== mangle ext-dn"; dx iptables -t mangle -S OUTPUT
    echo "== mangle root";   iptables -t mangle -S OUTPUT
    echo "== ip rule ext-dn"; dx ip rule
    echo "== ip rule root";   ip rule
    echo "== tunnels";  nsx "$NS1" ip tunnel show gre1; nsx "$NS2" ip tunnel show gre2; dx ip tunnel show
    echo "== gso_max_segs ext-dn"; dx sh -c 'grep -H . /sys/class/net/gre*/gso_max_segs'
    echo "== mptcp root";   ip mptcp endpoint show 2>/dev/null; ip mptcp limits show 2>/dev/null
    echo "== mptcp ext-dn"; dx ip mptcp limits show 2>/dev/null
    echo "== rps (receive packet steering)"
    grep -H . /sys/class/net/"$VETH_MAIN1"/queues/rx-*/rps_cpus /sys/class/net/"$VETH_MAIN2"/queues/rx-*/rps_cpus 2>/dev/null
    nsx "$NS1" sh -c 'grep -H . /sys/class/net/*/queues/rx-*/rps_cpus' 2>/dev/null
    nsx "$NS2" sh -c 'grep -H . /sys/class/net/*/queues/rx-*/rps_cpus' 2>/dev/null
  } > "$d/meta.txt" 2>&1
}

# ---- metrics -----------------------------------------------------------------
# snap_counters <file-prefix>: sender TCP counters (ext-dn), per-path GRE counters (ext-dn) and the
# UE-side interface counters (tun + GRE in each UE namespace). Downlink packets lost between ext-dn and
# the UE (core, gNB, radio) = ext-dn greN tx - ueN tun rx; uplink = ueN tun tx - ext-dn greN rx.
snap_counters() {
  local p=$1 dev i ns g
  dx nstat -asz > "$p.nstat_extdn" 2>&1          # absolute values, history untouched
  for dev in gre1 gre2; do
    echo "$dev $(dx cat /sys/class/net/$dev/statistics/tx_packets) $(dx cat /sys/class/net/$dev/statistics/rx_packets)" \
         "$(dx cat /sys/class/net/$dev/statistics/tx_bytes) $(dx cat /sys/class/net/$dev/statistics/rx_bytes)"
  done > "$p.gre_extdn"                            # dev tx_pkts rx_pkts tx_bytes rx_bytes
  for i in 1 2; do
    ns=$NS1; g=gre1; [ $i = 2 ] && { ns=$NS2; g=gre2; }
    for dev in "$UE_TUN_DEV" "$g"; do
      echo "ue$i $dev $(nsx "$ns" sh -c "cd /sys/class/net/$dev/statistics 2>/dev/null && cat tx_packets rx_packets tx_bytes rx_bytes tx_dropped rx_dropped" | tr '\n' ' ')"
    done
  done > "$p.ue_netns"                             # ueN dev tx_pkts rx_pkts tx_bytes rx_bytes tx_drop rx_drop
}

# start_ss / stop_ss: sample ss -tin for the iperf data socket at the sender (ext-dn)
start_ss() {
  local out=$1
  dx sh -c "echo \$\$ > /tmp/ss_sampler.pid; while true; do echo \"T \$(date +%s.%N)\"; ss -tin 'sport = :$IPERF_PORT'; sleep $SS_INTERVAL; done" > "$out" 2>&1 &
  SS_LOCAL_PID=$!
}
stop_ss() {
  dx sh -c 'kill $(cat /tmp/ss_sampler.pid) 2>/dev/null; rm -f /tmp/ss_sampler.pid' 2>/dev/null
  kill "$SS_LOCAL_PID" 2>/dev/null; wait "$SS_LOCAL_PID" 2>/dev/null
  return 0
}

# start_pcap <dir>: headers of the iperf flow on both veth-main (merge point, root ns)
# -B: 64 MiB kernel buffer per capture (the default 2 MiB dropped ~30 % of the packets at ~100 Mb/s).
# tcpdump's own statistics ("... packets dropped by kernel") end up in tcpdump1/2.log.
start_pcap() {
  local d=$1
  tcpdump -ni "$VETH_MAIN1" -s 96 -B 65536 -w "$d/veth-main1.pcap" "tcp port $IPERF_PORT" >"$d/tcpdump1.log" 2>&1 & PCAP1=$!
  tcpdump -ni "$VETH_MAIN2" -s 96 -B 65536 -w "$d/veth-main2.pcap" "tcp port $IPERF_PORT" >"$d/tcpdump2.log" 2>&1 & PCAP2=$!
  sleep 1
}
stop_pcap() { kill "$PCAP1" "$PCAP2" 2>/dev/null; wait "$PCAP1" "$PCAP2" 2>/dev/null; return 0; }

# ---- iperf3 ------------------------------------------------------------------
# start_server <bind-ip> [mptcp]: one-shot iperf3 server in ext-dn, waits until listening
start_server() {
  local bind=$1 wrap=""
  [ "${2:-}" = mptcp ] && wrap="mptcpize run"
  dx pkill -x iperf3 2>/dev/null; sleep 0.5
  # shellcheck disable=SC2086
  docker exec -d "$EXTDN" $wrap iperf3 -s -B "$bind" -p "$IPERF_PORT" -1 || die "cannot start iperf3 server"
  for _ in $(seq 1 50); do
    dx ss -ltn "sport = :$IPERF_PORT" 2>/dev/null | grep -q LISTEN && return 0
    sleep 0.1
  done
  die "iperf3 server did not start on $bind:$IPERF_PORT"
}

# run_client <netns|root> <server-ip> <bind-ip> <out.json> [mptcp]
#   reverse mode (-R): ext-dn sends, the UE / root side receives (= downlink)
run_client() {
  local where=$1 srv=$2 bind=$3 out=$4 wrap=""
  [ "${5:-}" = mptcp ] && wrap="mptcpize run"
  local cmd="$wrap iperf3 -c $srv -B $bind -p $IPERF_PORT -t $DURATION -O $OMIT -R -J --get-server-output"
  # shellcheck disable=SC2086
  if [ "$where" = root ]; then $cmd > "$out" 2> "${out%.json}.stderr"
  else ip netns exec "$where" $cmd > "$out" 2> "${out%.json}.stderr"; fi
  local rc=$?
  [ $rc -eq 0 ] || log "WARNING: iperf3 client exit code $rc (see ${out%.json}.stderr)"
  return $rc
}

# idle_ping <out> <dst> [src]: idle RTT, run inside ext-dn
idle_ping() {
  local out=$1 dst=$2 src=${3:-}
  if [ -n "$src" ]; then dx ping -c "$PING_COUNT" -i "$PING_INTERVAL" -I "$src" "$dst" > "$out" 2>&1
  else                   dx ping -c "$PING_COUNT" -i "$PING_INTERVAL" "$dst" > "$out" 2>&1; fi
}

# one_run <rep-dir> <where> <srv> <bind> <ping-dst> <ping-src> [mptcp] [pcap]
#   the complete measurement of one repetition
one_run() {
  local d=$1 where=$2 srv=$3 bind=$4 pdst=$5 psrc=$6 mp=${7:-} pcap=${8:-}
  mkdir -p "$d"
  idle_ping "$d/ping_idle.txt" "$pdst" "$psrc"
  start_server "$srv" "$mp"
  snap_counters "$d/before"
  [ "$pcap" = pcap ] && start_pcap "$d"
  # RAN_REC (set by run_all.sh): observe = record the RAN state; control = rack_ran. Started here, after
  # the idle ping, so its log covers only the transfer (summarize.py skips the first OMIT s of it)
  case "${RAN_REC:-0}" in observe|control) start_ranctrl "$d" "$RAN_REC" ;; esac
  start_ss "$d/ss_sender.txt"
  # second snapshot once slow start is over (iperf3 -O $OMIT): summarize.py takes the sender's TCP
  # counters from steady -> after, the same interval as the throughput. +0.5 s for connection setup.
  ( sleep "$(awk -v o="$OMIT" 'BEGIN { print o + 0.5 }')"; snap_counters "$d/steady" ) & local steady_pid=$!
  run_client "$where" "$srv" "$bind" "$d/iperf.json" "$mp"; local rc=$?
  wait "$steady_pid" 2>/dev/null
  stop_ss
  case "${RAN_REC:-0}" in observe|control) stop_ranctrl ;; esac
  [ "$pcap" = pcap ] && stop_pcap
  snap_counters "$d/after"
  echo "iperf_rc=$rc" >> "$d/run.env"
  python3 - "$d/iperf.json" <<'EOF' >&2 || true
import json, sys
try:
    j = json.load(open(sys.argv[1]))
    if "error" in j: print("   iperf3 error:", j["error"]); sys.exit()
    e = j["end"]; s = e.get("sum_sent", {}); r = e.get("sum_received", {})
    print("   throughput %.1f Mbit/s (received), retransmits %s" % (r.get("bits_per_second", 0) / 1e6, s.get("retransmits", "n/a")))
except Exception as ex:
    print("   could not parse iperf.json:", ex)
EOF
  return $rc
}
