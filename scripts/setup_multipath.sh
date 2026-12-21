#!/usr/bin/env bash
# setup_multipath.sh -- automates notes/RACK_and_MPTCP_setup.md (+ gNB2 alias of notes/two_gnb_setup.md).
#
# Usage: sudo ./setup_multipath.sh <phase>
#   netns   before starting the UEs: UE namespaces, veth pairs, gNB2 IP alias, RPS on the veths
#   net     after both UEs are attached: GRE tunnels, endpoint addresses, routing tables,
#           rp_filter, MPTCP endpoints, RPS (incl. the UE tun devices), gso_max_segs on the ext-dn
#           tunnels (per-packet spraying), spraying off. Safe to re-run (e.g. after a UE re-attached
#           and got a new IP: the tunnels are updated in place).
#   status  print the current state
#   check   quick per-path connectivity test (ping over path 1 and path 2)
#
# All steps are idempotent.

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"
require_root

# ip rule add, but only once (removes duplicates first)
rule_once() { while ip rule del "$@" 2>/dev/null; do :; done; ip rule add "$@"; }
rule_once_dx() { while dx ip rule del "$@" 2>/dev/null; do :; done; dx ip rule add "$@"; }

phase_netns() {
  local i ns vm vu vmip vuip
  for i in 1 2; do
    ns=$NS1; vm=$VETH_MAIN1; vu=$VETH_UE1; vmip=$VETH_MAIN1_IP; vuip=$VETH_UE1_IP
    [ $i = 2 ] && { ns=$NS2; vm=$VETH_MAIN2; vu=$VETH_UE2; vmip=$VETH_MAIN2_IP; vuip=$VETH_UE2_IP; }
    ip netns list | grep -qw "$ns" || { ip netns add "$ns"; log "created namespace $ns"; }
    nsx "$ns" ip link set lo up
    if ! ip link show "$vm" >/dev/null 2>&1; then
      ip link add "$vm" type veth peer name "$vu"
      ip link set "$vu" netns "$ns"
      log "created veth $vm <-> $ns:$vu"
    fi
    ip addr replace "$vmip/$VETH_PREFIX" dev "$vm"; ip link set "$vm" up
    nsx "$ns" ip addr replace "$vuip/$VETH_PREFIX" dev "$vu"; nsx "$ns" ip link set "$vu" up
    nsx "$ns" sysctl -qw net.ipv4.ip_forward=1
  done
  if ip link show "$CN_BRIDGE" >/dev/null 2>&1; then
    ip addr replace "$GNB2_ALIAS" dev "$CN_BRIDGE" && log "gNB2 address $GNB2_ALIAS on $CN_BRIDGE"
  else
    log "WARNING: bridge $CN_BRIDGE not found (core network down?): gNB2 alias not set"
  fi
  set_rps      # before the UEs connect: keeps the rfsim sample stream in order
  log "netns phase done. Start gNB1, gNB2, then the UEs:"
  echo "  UE1: ip netns exec $NS1 ... nr-uesoftmodem ... --rfsimulator.serveraddr $VETH_MAIN1_IP --rfsimulator.serverport 4043"
  echo "  UE2: ip netns exec $NS2 ... nr-uesoftmodem ... --rfsimulator.serveraddr $VETH_MAIN2_IP --rfsimulator.serverport 4044"
  echo "  (full commands: notes/two_gnb_setup.md, step 5). Then: sudo $0 net"
}

# gre_up <where:netns|extdn> <dev> <local> <remote> <key>
gre_up() {
  local where=$1 dev=$2 loc=$3 rem=$4 key=$5 run
  if [ "$where" = extdn ]; then run="dx"; else run="nsx $where"; fi
  # ext-dn: gso_max_segs (per-packet spraying, config.sh) can only be set at creation on older
  # kernels -> re-create the tunnel if it differs. Routes on it are re-added by phase_net below;
  # a netem qdisc on it is lost (add the delay after 'net').
  if [ "$where" = extdn ] && $run ip link show "$dev" >/dev/null 2>&1; then
    [ "$(gso_of "$dev")" = "$GSO_MAX_SEGS" ] || dx ip link set dev "$dev" gso_max_segs "$GSO_MAX_SEGS" 2>/dev/null
    if [ "$(gso_of "$dev")" != "$GSO_MAX_SEGS" ]; then
      log "re-creating ext-dn $dev with gso_max_segs $GSO_MAX_SEGS"
      $run ip link del "$dev"
    fi
  fi
  if $run ip link show "$dev" >/dev/null 2>&1; then
    $run ip tunnel change "$dev" mode gre local "$loc" remote "$rem" key "$key" ttl 255
  elif [ "$where" = extdn ]; then
    # gso_max_segs is a generic link option: it must come before 'type'. If this iproute2 does not
    # know it at creation, create plainly and set it afterwards (works live on 5.15).
    $run ip link add "$dev" gso_max_segs "$GSO_MAX_SEGS" type gre local "$loc" remote "$rem" key "$key" ttl 255 2>/dev/null \
      || { $run ip link add "$dev" type gre local "$loc" remote "$rem" key "$key" ttl 255 \
             || die "cannot create ext-dn $dev"
           $run ip link set dev "$dev" gso_max_segs "$GSO_MAX_SEGS" 2>/dev/null || true; }
  else
    $run ip tunnel add "$dev" mode gre local "$loc" remote "$rem" key "$key" ttl 255
  fi
  $run ip link set "$dev" up mtu "$GRE_MTU"
}

phase_net() {
  discover
  log "UE1 $IP_UE1_TUN  UE2 $IP_UE2_TUN  ext-dn $IP_CDN"

  # UE namespaces: default route over the UE tunnel
  nsx "$NS1" ip route replace default dev "$UE_TUN_DEV"
  nsx "$NS2" ip route replace default dev "$UE_TUN_DEV"

  # GRE tunnels (step 6/7): created, or updated in place if the UE address changed
  gre_up "$NS1" gre1 "$IP_UE1_TUN" "$IP_CDN" 1
  gre_up "$NS2" gre2 "$IP_UE2_TUN" "$IP_CDN" 2
  gre_up extdn  gre1 "$IP_CDN" "$IP_UE1_TUN" 1
  gre_up extdn  gre2 "$IP_CDN" "$IP_UE2_TUN" 2
  set_gso      # verify: per-packet spraying, one TCP segment per GSO packet (GSO_MAX_SEGS in config.sh)

  # endpoint addresses (step 8)
  ip addr replace "$CLI_IP/32" dev lo
  dx ip addr replace "$SRV_IP/32" dev lo
  dx ip addr replace "$MP_SRV_IP/32" dev lo

  # UE namespaces: client side via veth, server side via GRE
  nsx "$NS1" ip route replace "$CLI_IP/32" via "$VETH_MAIN1_IP"
  nsx "$NS2" ip route replace "$CLI_IP/32" via "$VETH_MAIN2_IP"
  nsx "$NS1" ip route replace "$SRV_IP/32" dev gre1
  nsx "$NS2" ip route replace "$SRV_IP/32" dev gre2
  nsx "$NS1" ip route replace "$MP_SRV_IP/32" dev gre1
  nsx "$NS2" ip route replace "$MP_SRV_IP/32" dev gre2

  # ext-dn (step 9): main table -> gre1, table EXTDN_TABLE (marked) -> gre2; MPTCP per-subflow routes
  dx ip route replace "$CLI_IP/32" dev gre1 src "$SRV_IP"
  dx ip route replace "$CLI_IP/32" dev gre2 src "$SRV_IP" table "$EXTDN_TABLE"
  dx ip route replace "$VETH_MAIN1_IP/32" dev gre1 src "$MP_SRV_IP"
  dx ip route replace "$VETH_MAIN2_IP/32" dev gre2 src "$MP_SRV_IP"
  rule_once_dx fwmark "$MARK" lookup "$EXTDN_TABLE"

  # root (step 11): main table -> UE1, table ROOT_TABLE (marked) -> UE2; MPTCP source routing
  ip route replace "$SRV_IP/32" via "$VETH_UE1_IP" src "$CLI_IP"
  ip route replace "$SRV_IP/32" via "$VETH_UE2_IP" src "$CLI_IP" table "$ROOT_TABLE"
  ip route replace "$MP_SRV_IP/32" via "$VETH_UE1_IP" dev "$VETH_MAIN1" src "$VETH_MAIN1_IP" table "$ROOT_TABLE_MP1"
  ip route replace "$MP_SRV_IP/32" via "$VETH_UE2_IP" dev "$VETH_MAIN2" src "$VETH_MAIN2_IP" table "$ROOT_TABLE_MP2"
  rule_once fwmark "$MARK" lookup "$ROOT_TABLE"
  rule_once from "$VETH_MAIN1_IP/32" to "$MP_SRV_IP/32" table "$ROOT_TABLE_MP1"
  rule_once from "$VETH_MAIN2_IP/32" to "$MP_SRV_IP/32" table "$ROOT_TABLE_MP2"

  # step 13: relaxed reverse-path filtering (packets of one flow arrive over different GREs)
  dx sysctl -qw net.ipv4.conf.all.rp_filter=0 net.ipv4.conf.gre1.rp_filter=0 net.ipv4.conf.gre2.rp_filter=0
  nsx "$NS1" sysctl -qw net.ipv4.conf.all.rp_filter=0 net.ipv4.conf.gre1.rp_filter=0
  nsx "$NS2" sysctl -qw net.ipv4.conf.all.rp_filter=0 net.ipv4.conf.gre2.rp_filter=0
  dx ip route flush cache; nsx "$NS1" ip route flush cache; nsx "$NS2" ip route flush cache

  # MPTCP: one subflow per path, announced by the client (root); server accepts them
  sysctl -qw net.mptcp.enabled=1
  dx sysctl -qw net.mptcp.enabled=1 2>/dev/null
  ip mptcp limits set subflow 8 add_addr_accepted 8
  ip mptcp endpoint flush
  ip mptcp endpoint add "$VETH_MAIN1_IP" dev "$VETH_MAIN1" id 1 signal subflow
  ip mptcp endpoint add "$VETH_MAIN2_IP" dev "$VETH_MAIN2" id 2 signal subflow
  dx ip mptcp limits set subflow 8 add_addr_accepted 8

  set_rps      # again: now also on the UE tun devices
  set_paths path1
  log "net phase done (spraying off). Next: sudo $0 check"
}

phase_check() {
  discover; check_tunnels
  local m
  for m in path1 path2; do
    set_paths "$m"
    echo -n "$m GRE (ping $SRV_IP -> $CLI_IP, 1372 B, DF): "
    dx ping -M do -s 1372 -c 5 -i 0.2 -q -I "$SRV_IP" "$CLI_IP" | tail -2 | tr '\n' ' '; echo
  done
  set_paths path1
  echo -n "MPTCP subflow 1 ($MP_SRV_IP -> $VETH_MAIN1_IP): "; dx ping -c 3 -i 0.2 -q -I "$MP_SRV_IP" "$VETH_MAIN1_IP" | tail -1
  echo -n "MPTCP subflow 2 ($MP_SRV_IP -> $VETH_MAIN2_IP): "; dx ping -c 3 -i 0.2 -q -I "$MP_SRV_IP" "$VETH_MAIN2_IP" | tail -1
}

phase_status() {
  discover
  echo "UE1 $IP_UE1_TUN   UE2 $IP_UE2_TUN   ext-dn $IP_CDN"
  check_tunnels && echo "GRE tunnels: OK (match current UE addresses)"
  echo "== mangle ext-dn"; dx iptables -t mangle -S OUTPUT
  echo "== mangle root";   iptables -t mangle -S OUTPUT
  echo "== rules ext-dn";  dx ip rule
  echo "== rules root";    ip rule
  echo "== mptcp";         ip mptcp endpoint show
  echo "== rps";           echo "veth-main1: $(rps_state)"
  echo "== gso";           echo "ext-dn gso_max_segs: gre1 $(gso_of gre1)  gre2 $(gso_of gre2)  (1 = per-packet spraying)"
}

case "${1:-}" in
  netns)  phase_netns ;;
  net)    phase_net ;;
  check)  phase_check ;;
  status) phase_status ;;
  *) sed -n '2,13p' "$0"; exit 1 ;;
esac
