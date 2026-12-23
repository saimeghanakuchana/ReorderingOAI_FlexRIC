#!/usr/bin/env python3
"""ran_ctrl.py -- RAN-informed per-packet spraying controller (fed by the FlexRIC xApp xapp_mp_ran_stats).

spray_ctrl.py (config rack_ctrl) only sees the delay difference of the two paths after packets have
arrived at the receiver. This controller instead PREDICTS each path's delay from the gNBs' own state,
reported every few ms over E2 (MAC + RLC service models -> nearRT-RIC -> xApp -> UDP to here):

  per path i (gNB i), from the RLC report:  Q_i  bytes waiting in the RLC transmit buffer
                                             S_i  served rate = d(txsdu_bytes)/dt
                                             C_i  capacity = EWMA of S_i while the buffer stays backlogged
                      from the MAC report:   MCS, BLER, CQI, HARQ (logged; capacity follows from S_i)
  predicted delay of a packet sent now:      D_i = B_i + Q_i / C_i
      B_2 - B_1 = base difference outside the gNB queues (transport). Default: the netem delay on
      ext-dn gre2 (the emulated backhaul of path 2); in a real dual-connectivity deployment the CU-UP
      knows its F1/Xn latency. --base-diff-ms sets it; --calibrate learns the residual slowly from
      the receiver's measured delay difference.

  decide (every --period):  e  = (D_2 - D_1) - target
                            ff = C_2 / (C_1 + C_2)            (capacity-proportional feed-forward:
                                                               both links stay busy in steady state)
                            p2 = ff - Kp*e - Ki*integral(e)   clamped to [pmin, pmax], anti-windup
  act:  the same deterministic k-of-N pattern + dithering as spray_ctrl.py, written atomically to the
        ext-dn mangle OUTPUT chain (spray_ctrl.Rules).

  gate: path 2 only gets traffic while its packets would arrive within RACK's reordering tolerance.
        If the predicted difference exceeds --gate-ms (with path 2's share already at its minimum),
        path 2 is closed (p2 = 0: pure path 1, never worse than the best single path). Path 1's queue
        then grows, the predicted difference shrinks, and below --gate-ms - --gate-hyst-ms path 2 is
        reopened at --pmin. Without the gate, a flow whose window collapsed could not recover: no queue
        on path 1 to hide path 2's delay, the minimum share still arrived too late, RACK kept
        declaring those packets lost (seen at +20/+25 ms). --gate-ms 0 disables it.

Differences to spray_ctrl.py: the error signal is available every report (no RTT of dead time, no need
for packets to arrive first), and the base share follows the measured capacities instead of a fixed 0.5,
so the controller does not overload the faster path (the +10 ms problem of rack_ctrl).

Modes:  --mode control   act on the spraying rules (config rack_ran)
        --mode observe   do not act; log the same RAN state, and as p2 the capacity share + proportional
                         term (no integral: no loop is closed). RAN context for all other configurations.
The receiver-side delay difference (as in spray_ctrl.py, AF_PACKET on veth-main1/2) is measured in
control mode for evaluation (--no-measure turns it off); in observe mode only with --measure.

Log (--log, CSV, one row per period): the spray_ctrl.py columns first
  t_s, samples, d_med_ms, e_ms, p2, k, applied
then  pred_d_ms, ff, base_ms, q1_kB, q2_kB, w1_ms, w2_ms, hol1_ms, hol2_ms, soj1_ms, soj2_ms,
      cap1_mbps, cap2_mbps, rate1_mbps, rate2_mbps, mcs1, mcs2, bler1, bler2, cqi1, cqi2,
      rlc_retx1, rlc_retx2, age1_ms, age2_ms, stale
  d_med_ms = measured (receiver) delay difference, empty if not measured / too few samples
  pred_d_ms = predicted D_2 - D_1;  w = Q / C (predicted gNB queueing delay);  hol = head-of-line wait,
  soj = 100 ms-windowed RLC sojourn (both from the gNB, for checking the prediction);
  rlc_retx = RLC AM retransmissions in the period;  age = time since the last RLC report of that gNB.
--raw FILE also appends every line received from the xApp.
Pure stdlib; Linux only; run as root (AF_PACKET, docker).
"""
import argparse
import math
import os
import re
import select
import signal
import socket
import statistics
import struct
import subprocess
import sys
import time
from collections import deque

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from spray_ctrl import Pairing, Rules, SO_TIMESTAMPNS, ip2int, open_sock, parse  # noqa: E402

MAC_FIELDS = ("t_agent_us,t_rx_us,nb_id,rnti,dl_aggr_tbs,dl_aggr_bytes_sdus,dl_aggr_prb,dl_aggr_retx_prb,"
              "dl_curr_tbs,dl_sched_rb,dl_mcs1,dl_bler,wb_cqi,dl_harq0,dl_harq1,dl_harq2,dl_harq3,dl_harq_err,"
              "pucch_snr,pusch_snr").split(",")
RLC_FIELDS = ("t_agent_us,t_rx_us,nb_id,rnti,rbid,mode,txbuf_occ_bytes,txbuf_occ_pkts,txsdu_wt_us,"
              "txsdu_avg_time_to_tx_us,txsdu_bytes,txsdu_pkts,txpdu_bytes,txpdu_retx_pkts,txpdu_dd_pkts").split(",")

LOG_COLS = ("t_s,samples,d_med_ms,e_ms,p2,k,applied,pred_d_ms,ff,base_ms,q1_kB,q2_kB,w1_ms,w2_ms,hol1_ms,hol2_ms,"
            "soj1_ms,soj2_ms,cap1_mbps,cap2_mbps,rate1_mbps,rate2_mbps,mcs1,mcs2,bler1,bler2,cqi1,cqi2,"
            "rlc_retx1,rlc_retx2,age1_ms,age2_ms,stale,gate").split(",")


class PathState:
    """What the gNB of one path reported, plus the derived capacity estimate."""

    def __init__(self, cap_init, cap_tau, backlog, rate_win=0.05):
        self.cap_tau, self.backlog, self.rate_win = cap_tau, backlog, rate_win
        self.hist = deque()        # (t, sdu, q) of the last rate_win seconds of reports
        self.q = 0                 # RLC tx buffer [bytes], summed over the DRBs
        self.hol_us = 0.0
        self.soj_us = 0.0
        self.t_rlc = None          # agent time of the last RLC report [s]
        self.host_rlc = 0.0        # host time it arrived [s]
        self.sdu = None            # cumulative txsdu_bytes (all DRBs)
        self.retx = None           # cumulative txpdu_retx_pkts
        self.retx_period = 0
        self.rate = 0.0            # served rate [bytes/s], EWMA
        self.cap = cap_init        # capacity estimate [bytes/s]
        self.mcs = self.cqi = self.bler = None

    def on_rlc(self, rows):
        t = int(rows[0]["t_agent_us"]) / 1e6
        q = sum(int(r["txbuf_occ_bytes"]) for r in rows)
        sdu = sum(int(r["txsdu_bytes"]) for r in rows)
        retx = sum(int(r["txpdu_retx_pkts"]) for r in rows)
        if self.sdu is not None and (sdu < self.sdu or (self.t_rlc is not None and t <= self.t_rlc)):
            self.hist.clear()      # counters went backwards = UE re-attached (new RLC entity)
        elif self.t_rlc is not None and self.retx is not None and retx >= self.retx:
            self.retx_period += retx - self.retx
        self.hist.append((t, sdu, q))
        while len(self.hist) > 2 and t - self.hist[1][0] >= self.rate_win:
            self.hist.popleft()
        t_old, sdu_old, _ = self.hist[0]
        if t - t_old >= 0.8 * self.rate_win:
            # served rate over the last ~rate_win s: single 5 ms reports are bursty (TDD pattern,
            # HARQ), so a per-report rate swings between 0 and twice the mean
            sample = (sdu - sdu_old) / (t - t_old)
            dt = t - self.t_rlc
            a = 1.0 - math.exp(-dt / self.cap_tau)
            self.rate += a * (sample - self.rate)
            # capacity: only windows in which the queue never ran empty measure what the link can do.
            # Otherwise the served rate is just a lower bound: raise the estimate to the smoothed rate
            # (not to single windows, whose noise would ratchet it upwards).
            if min(x[2] for x in self.hist) >= self.backlog:
                self.cap += a * (sample - self.cap)
            elif self.rate > self.cap:
                self.cap = self.rate
        self.t_rlc, self.sdu, self.retx, self.q = t, sdu, retx, q
        self.hol_us = max(float(r["txsdu_wt_us"]) for r in rows)
        self.soj_us = max(float(r["txsdu_avg_time_to_tx_us"]) for r in rows)
        self.host_rlc = time.time()

    def on_mac(self, rows):
        r = max(rows, key=lambda x: int(x["dl_aggr_tbs"]))    # the UE carrying the traffic
        self.mcs, self.cqi, self.bler = int(r["dl_mcs1"]), int(r["wb_cqi"]), float(r["dl_bler"])


def netem_delay_ms(extdn):
    """Delay of the netem qdisc on ext-dn gre2 (the emulated path-2 backhaul), 0 if none."""
    try:
        out = subprocess.run(["docker", "exec", extdn, "tc", "qdisc", "show", "dev", "gre2"],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return 0.0
    m = re.search(r"netem.*?delay\s+([\d.]+)(us|ms|s)\b", out)
    if not m:
        return 0.0
    return float(m.group(1)) * {"us": 1e-3, "ms": 1.0, "s": 1e3}[m.group(2)]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=("control", "observe"), default="control")
    ap.add_argument("--udp-port", type=int, default=5590, help="port the xApp sends to (MP_XAPP_UDP)")
    ap.add_argument("--gnb1", type=int, default=0xe00, help="gNB ID of path 1 (gnb_new.conf gNB_ID)")
    ap.add_argument("--gnb2", type=int, default=0xe01, help="gNB ID of path 2 (gnb2.conf gNB_ID)")
    ap.add_argument("--extdn", default="oai-ext-dn")
    ap.add_argument("--if1", default="veth-main1")
    ap.add_argument("--if2", default="veth-main2")
    ap.add_argument("--src", default="30.30.30.2", help="data sender (ext-dn)")
    ap.add_argument("--dst", default="30.30.30.1", help="data receiver (root namespace)")
    ap.add_argument("--mark", default="0x3")
    ap.add_argument("--period", type=float, default=0.01, help="control period [s]")
    ap.add_argument("--target-ms", type=float, default=0.0, help="wanted path2 - path1 delay [ms]")
    ap.add_argument("--base-diff-ms", type=float, default=None,
                    help="path-2 minus path-1 delay outside the gNB queues [ms] (default: netem delay on ext-dn gre2)")
    ap.add_argument("--calibrate", type=float, default=0.0, metavar="TAU_S",
                    help="learn the base difference from the measured delay difference, time constant TAU_S (0 = off)")
    ap.add_argument("--p0", type=float, default=0.5, help="share before the first RAN report")
    ap.add_argument("--kp", type=float, default=0.01, help="share change per ms of predicted error")
    ap.add_argument("--ki", type=float, default=0.05, help="share change per ms*s of integrated error")
    ap.add_argument("--no-ff", action="store_true", help="no capacity feed-forward (base share = p0)")
    ap.add_argument("--pmin", type=float, default=0.1, help="smallest share while path 2 is open")
    ap.add_argument("--gate-ms", type=float, default=10.0,
                    help="close path 2 if the predicted delay difference exceeds this [ms] (0 = never)")
    ap.add_argument("--gate-hyst-ms", type=float, default=3.0, help="reopen below gate-ms minus this")
    ap.add_argument("--pmax", type=float, default=0.9)
    ap.add_argument("--n", type=int, default=50, help="pattern length (share resolution 1/N)")
    ap.add_argument("--cap-init-mbps", type=float, default=60.0, help="capacity assumed before measuring")
    ap.add_argument("--cap-tau", type=float, default=0.2, help="time constant of rate/capacity EWMA [s]")
    ap.add_argument("--backlog", type=int, default=3000, help="RLC bytes above which a path counts as backlogged")
    ap.add_argument("--stale-ms", type=float, default=100.0, help="hold the share if a gNB report is older")
    ap.add_argument("--min-samples", type=int, default=20, help="receiver samples needed for d_med_ms")
    meas = ap.add_mutually_exclusive_group()
    meas.add_argument("--measure", dest="measure", action="store_true", default=None)
    meas.add_argument("--no-measure", dest="measure", action="store_false")
    ap.add_argument("--log", default="ran_ctrl.csv")
    ap.add_argument("--raw", default=None, help="also append every xApp line to this file")
    a = ap.parse_args()
    control = a.mode == "control"
    measure = control if a.measure is None else a.measure

    base = a.base_diff_ms if a.base_diff_ms is not None else netem_delay_ms(a.extdn)
    paths = {a.gnb1: PathState(a.cap_init_mbps * 1e6 / 8, a.cap_tau, a.backlog),
             a.gnb2: PathState(a.cap_init_mbps * 1e6 / 8, a.cap_tau, a.backlog)}
    p1, p2s = paths[a.gnb1], paths[a.gnb2]

    us = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    us.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
    try:
        us.bind(("127.0.0.1", a.udp_port))
    except OSError as ex:
        sys.exit("ran_ctrl: cannot listen on UDP port %d (%s): another ran_ctrl.py is running "
                 "(run_all.sh starts one in every run while the xApp is up; stop the other one: "
                 "sudo pkill -f ran_ctrl.py)" % (a.udp_port, ex.strerror))
    us.setblocking(False)
    socks = {}
    pair = None
    if measure:
        socks = {open_sock(a.if1): 1, open_sock(a.if2): 2}
        pair = Pairing()
    rules = Rules(a.extdn, a.src, a.dst, a.mark, a.n) if control else None
    src, dst = ip2int(a.src), ip2int(a.dst)
    raw = open(a.raw, "a") if a.raw else None

    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))

    p2, integ, resid = a.p0, 0.0, 0.0
    gate_open = True
    stats_gate = {"closed_periods": 0, "closings": 0}
    k_now = max(1, min(a.n - 1, round(a.p0 * a.n)))
    if rules:
        rules.write(k_now)
    log = open(a.log, "w")
    log.write(",".join(LOG_COLS) + "\n")
    print("ran_ctrl: mode %s, gNB %d -> path 1, gNB %d -> path 2, base difference %.2f ms%s, target %.1f ms, "
          "kp %g ki %g, p2 in [%.2f, %.2f], gate %s, xApp port %d"
          % (a.mode, a.gnb1, a.gnb2, base, " (calibrating, tau %g s)" % a.calibrate if a.calibrate > 0 else "",
             a.target_ms, a.kp, a.ki, a.pmin, a.pmax,
             "close > %.1f / open < %.1f ms" % (a.gate_ms, a.gate_ms - a.gate_hyst_ms) if a.gate_ms > 0 else "off",
             a.udp_port), file=sys.stderr)

    t0 = time.monotonic()
    next_tick = t0 + a.period
    cmsg_space = socket.CMSG_SPACE(16)
    fds = [us] + list(socks) + ([rules.fd] if rules else [])
    stats = {"pkts": 0, "updates": 0, "dgrams": 0, "unknown_gnb": set()}
    warned = False

    while not stop:
        timeout = max(0.0, next_tick - time.monotonic())
        try:
            ready, _, _ = select.select(fds, [], [], timeout)
        except InterruptedError:
            continue
        for s in ready:
            if rules and s == rules.fd:
                rules.poll()
            elif s is us:
                while True:
                    try:
                        data = us.recv(65536)
                    except BlockingIOError:
                        break
                    stats["dgrams"] += 1
                    text = data.decode(errors="replace")
                    if raw:
                        raw.write(text)
                    mac, rlc = {}, {}
                    for line in text.splitlines():
                        f = line.split(",")
                        if f[0] == "M" and len(f) == len(MAC_FIELDS) + 1:
                            r = dict(zip(MAC_FIELDS, f[1:]))
                            mac.setdefault(int(r["nb_id"]), []).append(r)
                        elif f[0] == "R" and len(f) == len(RLC_FIELDS) + 1:
                            r = dict(zip(RLC_FIELDS, f[1:]))
                            rlc.setdefault(int(r["nb_id"]), []).append(r)
                    for nb, rows in rlc.items():
                        if nb in paths:
                            paths[nb].on_rlc(rows)
                        else:
                            stats["unknown_gnb"].add(nb)
                    for nb, rows in mac.items():
                        if nb in paths:
                            paths[nb].on_mac(rows)
                        else:
                            stats["unknown_gnb"].add(nb)
            else:
                path = socks[s]
                while True:
                    try:
                        pkt, anc, _, _ = s.recvmsg(256, cmsg_space)
                    except BlockingIOError:
                        break
                    r = parse(pkt, src, dst)
                    if r is None:
                        continue
                    t = None
                    for lvl, typ, data in anc:
                        if lvl == socket.SOL_SOCKET and typ == SO_TIMESTAMPNS and len(data) >= 16:
                            sec, nsec = struct.unpack("qq", data[:16])
                            t = sec + nsec * 1e-9
                    stats["pkts"] += 1
                    pair.add(path, r[0], r[1], t if t is not None else time.time())

        now = time.monotonic()
        if now < next_tick:
            continue
        next_tick += a.period
        if next_tick < now:
            next_tick = now + a.period

        # measured delay difference (evaluation, optional calibration)
        d_ms, n_s = None, 0
        if pair is not None:
            pair.evict(time.time())
            n_s = len(pair.samples)
            if n_s >= a.min_samples:
                d_ms = statistics.median(pair.samples) * 1000.0
            pair.samples.clear()

        wall = time.time()
        age1 = (wall - p1.host_rlc) * 1000.0 if p1.host_rlc else float("inf")
        age2 = (wall - p2s.host_rlc) * 1000.0 if p2s.host_rlc else float("inf")
        stale = age1 > a.stale_ms or age2 > a.stale_ms
        if not warned and now - t0 > 2.0 and (p1.host_rlc == 0 or p2s.host_rlc == 0):
            print("ran_ctrl: WARNING no RLC reports from gNB %s after 2 s (xApp running? gNB IDs right?%s)"
                  % ("/".join(str(g) for g, p in paths.items() if p.host_rlc == 0),
                     " seen: %s" % sorted(stats["unknown_gnb"]) if stats["unknown_gnb"] else ""), file=sys.stderr)
            warned = True

        c1, c2 = max(p1.cap, 1.25e5), max(p2s.cap, 1.25e5)          # floor 1 Mb/s
        w1, w2 = p1.q / c1 * 1000.0, p2s.q / c2 * 1000.0
        pred = w2 + base - w1
        if a.calibrate > 0 and d_ms is not None and not stale:
            # residual the model misses (processing, transport other than netem); slow, so lag cancels out
            base += (1.0 - math.exp(-a.period / a.calibrate)) * ((d_ms - (w2 - w1)) - base)
        ff = a.p0 if a.no_ff else c2 / (c1 + c2)
        e = pred - a.target_ms
        applied = 0
        if not stale and a.gate_ms > 0:
            if gate_open and pred > a.gate_ms and p2 <= a.pmin + 1e-9:
                gate_open = False          # even the minimum share would arrive too late: path 1 only
                stats_gate["closings"] += 1
            elif not gate_open and pred < a.gate_ms - a.gate_hyst_ms:
                gate_open = True           # restart cautiously from the minimum share (bumpless)
                p2 = a.pmin
                integ = (ff - a.kp * e - a.pmin) / a.ki if a.ki > 0 else 0.0
        if not stale and not gate_open:
            stats_gate["closed_periods"] += 1
            p2, resid = 0.0, 0.0
            if rules and k_now != 0 and not rules.pending:
                rules.write(0)             # no marking rule: every packet to path 1
                k_now, applied = 0, 1
                stats["updates"] += 1
            elif not rules:
                k_now = 0
        elif not stale:
            raw_p = ff - a.kp * e - a.ki * (integ + e * a.period)
            # anti-windup; in observe mode no loop is closed (the share does not act on the queues),
            # so an integral would only wind up: log the feed-forward + proportional share instead
            if control and a.pmin < raw_p < a.pmax:
                integ += e * a.period
            p2 = min(a.pmax, max(a.pmin, ff - a.kp * e - a.ki * integ))
            want = p2 * a.n + resid
            k = max(1, min(a.n - 1, int(round(want))))
            if rules and k != k_now and not rules.pending:
                rules.write(k)
                k_now, applied = k, 1
                stats["updates"] += 1
            elif not rules:
                k_now = k
            resid = max(-1.0, min(1.0, want - k_now))

        def f(x, fmt="%.3f"):
            return "" if x is None else fmt % x
        row = [f(now - t0), str(n_s), f(d_ms), f(e), f(p2, "%.4f"), str(k_now), str(applied),
               f(pred), f(ff, "%.4f"), f(base), f(p1.q / 1e3), f(p2s.q / 1e3), f(w1), f(w2),
               f(p1.hol_us / 1e3), f(p2s.hol_us / 1e3), f(p1.soj_us / 1e3), f(p2s.soj_us / 1e3),
               f(c1 * 8e-6, "%.2f"), f(c2 * 8e-6, "%.2f"), f(p1.rate * 8e-6, "%.2f"), f(p2s.rate * 8e-6, "%.2f"),
               f(p1.mcs, "%d"), f(p2s.mcs, "%d"), f(p1.bler, "%.4f"), f(p2s.bler, "%.4f"),
               f(p1.cqi, "%d"), f(p2s.cqi, "%d"), str(p1.retx_period), str(p2s.retx_period),
               f(min(age1, 9e9), "%.1f"), f(min(age2, 9e9), "%.1f"), "1" if stale else "0",
               "1" if gate_open else "0"]
        p1.retx_period = p2s.retx_period = 0
        log.write(",".join(row) + "\n")

    log.close()
    if raw:
        raw.close()
    if rules:
        rules.close()
    print("ran_ctrl: %d xApp datagrams, %d data packets, %d rule updates, %d iptables errors, "
          "path 2 closed %d times (%.0f %% of periods)%s"
          % (stats["dgrams"], stats["pkts"], stats["updates"], len(rules.errors) if rules else 0,
             stats_gate["closings"], 100.0 * stats_gate["closed_periods"] / max(1, (time.monotonic() - t0) / a.period),
             ", unknown gNB IDs %s" % sorted(stats["unknown_gnb"]) if stats["unknown_gnb"] else ""), file=sys.stderr)


if __name__ == "__main__":
    main()
