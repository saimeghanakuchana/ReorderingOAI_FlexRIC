#!/usr/bin/env python3
"""summarize.py -- turn result folders of the run_*.sh scripts into tables.

Usage: python3 summarize.py [--no-pcap] <results-dir> [<results-dir> ...]

Finds every repetition folder (contains run.env) below the given directories and writes,
next to the first directory given:
  summary_reps.csv     one row per repetition
  summary_configs.csv  mean / std / n per configuration (config, ACK mode, PDCP ood, t_reordering, rps)

Folders from different campaigns (e.g. outOfOrderDelivery 1 and 0) can be given together;
they stay separate rows. For older runs without ood/t_reordering in run.env, the values
are read from meta.txt. rps is the receive-packet-steering mask on veth-main1 at run time
("0" = off; "?" = run made before rps was recorded). Prints the per-configuration table.

Metrics per repetition:
  thr_rx_mbps, thr_tx_mbps   iperf3 received / sent throughput (omitted slow-start excluded)
  iperf_retx                 retransmissions reported by the iperf3 sender
  tcp_window                 interval of the TCP counters below: "steady" = from the snapshot taken
                             after slow start (iperf3 -O) to the end, the same interval as the
                             throughput; "whole" = whole transfer (runs before the steady snapshot existed)
  retx_segs, out_segs        sender TCP counters (ext-dn nstat)
  retx_pct                   100 * retx_segs / out_segs
  dsack_segs, spurious_pct   segments the receiver reported as duplicates (DSACK), and their
                             share of all retransmissions (= spurious retransmissions)
  sack_reorder, timeouts, spurious_rtos, loss_probes   other sender counters
  recoveries                 SACK loss-recovery episodes (each one cuts cwnd once)
  retx_per_recovery          retx_segs / recoveries
  partial_undo, full_undo,   cwnd cuts undone (timestamp/partial-ACK evidence of reordering),
  dsack_undo                 or undone because DSACK covered all retransmissions
  lost_retx                  retransmissions that were themselves declared lost (re-retransmitted)
  dsack_ign_noundo/_old      DSACKs that arrived too late to undo anything
  path2_share_pct            share of downlink GRE BYTES sent on path 2 (ext-dn gre2 / gre1+gre2)
  burst_segs                 average TCP segments per ext-dn GRE transmit. The sender uses TSO/GSO, so
                             one transmit (and one iptables spraying decision) is a burst of this many
                             segments; the GRE packet counters count bursts, not segments
  dl1_lost, dl2_lost         downlink segments lost between ext-dn and UE N (core + gNB + radio), whole
                             run: (TCP payload bytes sent on ext-dn greN - payload bytes received on ueN
                             tun) / mss, with 52 header bytes per packet (IP 20 + TCP 20 + timestamps 12)
  dl_lost_pct                lost payload bytes / payload bytes sent, both paths, in %
  ul1_lost, ul2_lost         uplink (ACK) packets lost between UE N and ext-dn: ueN tun tx - ext-dn greN rx
  srtt_mean/p50/p95/max_ms   sender smoothed RTT samples during the transfer (ss -ti)
  ping_avg/min/max_ms, ping_loss_pct   idle RTT before the transfer
  ctrl_p2_mean, ctrl_k_mean    rack_ctrl only (spray_ctrl.py log): average path-2 share chosen by the
                             controller, and pattern k (of N=50)
  ctrl_d_p50/p95_ms          delay difference path2 - path1 the controller measured (target 0)
  ctrl_updates               number of spraying-rule rewrites
                             (rack_ran: the same columns from ran_ctrl.py; d is the receiver-measured
                             delay difference, logged for evaluation, not the control input)

RAN state (FlexRIC xApp -> ran_ctrl.py; ctrl.csv for rack_ran, ran.csv for the other configurations
while the xApp runs; after the omit period, periods with stale reports left out). Index 1/2 = path:
  ran_q1/2_kb                RLC transmit buffer of the gNB [kB]
  ran_w1/2_ms                predicted gNB queueing delay = buffer / capacity estimate
  ran_hol1/2_ms              head-of-line waiting time reported by the gNB
  ran_cap1/2_mbps, ran_rate1/2_mbps   capacity estimate (served rate while backlogged) / served rate
  ran_mcs1/2, ran_bler1/2, ran_cqi1/2 MAC: DL MCS, DL BLER, wideband CQI
  ran_rlc_retx1/2            RLC AM retransmissions per second
  ran_pred_d_p50_ms          predicted delay difference path 2 - path 1 (incl. the base difference)
  ran_pred_err_ms            median |predicted - measured| delay difference, same control period
                             (rack_ran: measured as well)
  ran_pred_corr, ran_pred_lag_ms, ran_pred_err_lag_ms   correlation of prediction(t) with
                             measurement(t + lag) at the best lag (0-60 ms; the receiver sees packets
                             sent about one one-way delay earlier), that lag, and the median error there
  ran_gate_closed_pct        % of control periods with path 2 closed by the gate (rack_ran; observe
                             runs: when the controller would have closed it)
  ran_stale_pct              % of control periods without fresh reports from both gNBs

Packet-capture metrics (runs made with -p; computed with analyze_pcap.py, after the omit period;
--no-pcap skips them). For MPTCP, counts are summed over both subflows and percentages averaged:
  pc_retx_arr, pc_real_loss, pc_spurious   retransmissions seen at the receiver; of those, repairs of a
                             real loss (original never arrived) and spurious ones (original arrived too)
  pc_reord_pct               % of packets that arrived after a packet with a higher sequence number
  pc_same_reord_pct          same, counting only reordering within one path
  pc_late_p50/p99_ms         lateness of reordered packets
  pc_late_gt5_pct/gt10_pct   % of packets more than 5 / 10 ms late (RACK's window starts at ~min_rtt/4)
  pc_owd1/2_p50/p95_ms       one-way delay per path, relative to the smallest one seen
  pc_ddiff_p5/p50/p95_ms     delay path 2 - path 1 during the run (one connection on both paths only)
  pc_stalls, pc_stall_ms     delivery stalls (> 100 ms without packets on a path)
  pc_cap_pct                 capture coverage (should be ~100 %)

With these columns, summary_reps.csv and summary_configs.csv hold everything the results matrix
needs; the pcap files can stay on the node.
"""
import csv
import json
import os
import re
import statistics as st
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import analyze_pcap          # same directory; standard library only
except ImportError:
    analyze_pcap = None
USE_PCAP = True

NSTAT_KEYS = {
    "retx_segs": "TcpRetransSegs",
    "out_segs": "TcpOutSegs",
    "dsack_recv": "TcpExtTCPDSACKRecv",
    "dsack_segs": "TcpExtTCPDSACKRecvSegs",
    "sack_reorder": "TcpExtTCPSACKReorder",
    "timeouts": "TcpExtTCPTimeouts",
    "spurious_rtos": "TcpExtTCPSpuriousRTOs",
    "loss_probes": "TcpExtTCPLossProbes",
    "dsack_undo": "TcpExtTCPDSACKUndo",
    "partial_undo": "TcpExtTCPPartialUndo",
    "full_undo": "TcpExtTCPFullUndo",
    "recoveries": "TcpExtTCPSackRecovery",
    "lost_retx": "TcpExtTCPLostRetransmit",
    "dsack_ign_noundo": "TcpExtTCPDSACKIgnoredNoUndo",
    "dsack_ign_old": "TcpExtTCPDSACKIgnoredOld",
}


def read_env(path):
    env = {}
    with open(path) as f:
        for line in f:
            if "=" in line:
                k, v = line.rstrip("\n").split("=", 1)
                env[k] = v
    return env


def read_nstat(path):
    vals = {}
    try:
        with open(path) as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and not line.startswith("#") and parts[1].lstrip("-").isdigit():
                    vals[parts[0]] = int(parts[1])
    except OSError:
        pass
    return vals


def read_gre(path):
    vals = {}
    try:
        with open(path) as f:
            for line in f:
                p = line.split()
                if len(p) == 5:
                    vals[p[0]] = [int(x) for x in p[1:]]
    except (OSError, ValueError):
        pass
    return vals


HDR = 52   # IPv4 20 + TCP 20 + timestamp option 12: header bytes per downlink data packet


def read_mss(path, default=1348):
    """Most common mss of the data socket in ss -tin output (the iperf3 control socket has 536)."""
    try:
        with open(path) as f:
            found = re.findall(r"\bmss:(\d+)", f.read())
    except OSError:
        return default
    big = [int(x) for x in found if int(x) > 536]
    return max(set(big), key=big.count) if big else default


def parse_ctrl(path, omit):
    """spray_ctrl.py log: time-average path-2 share and delay difference after the first omit s of data."""
    try:
        with open(path) as f:
            rows = list(csv.DictReader(f))
    except OSError:
        return {}
    # spray_ctrl.py writes a row only when it measured d; ran_ctrl.py writes one every period (d may be
    # empty, and rows with stale RAN reports are holds, not decisions)
    rows = [r for r in rows if r.get("d_med_ms") or "pred_d_ms" in r]
    rows = [r for r in rows if r.get("stale", "0") != "1"]
    if not rows:
        return {}
    t0 = float(rows[0]["t_s"]) + omit
    rows = [r for r in rows if float(r["t_s"]) >= t0] or rows
    p2 = [float(r["p2"]) for r in rows]
    k = [float(r["k"]) for r in rows]
    out = {"ctrl_p2_mean": st.mean(p2), "ctrl_k_mean": st.mean(k),
           "ctrl_updates": sum(int(r["applied"]) for r in rows)}
    d = sorted(float(r["d_med_ms"]) for r in rows if r.get("d_med_ms"))
    if d:
        out.update(ctrl_d_p50_ms=d[len(d) // 2], ctrl_d_p95_ms=d[min(len(d) - 1, int(0.95 * len(d)))])
    return out


def parse_ran(d, omit):
    """RAN state logged by ran_ctrl.py (ctrl.csv of rack_ran, else ran.csv of an observing run)."""
    rows = []
    for name in ("ctrl.csv", "ran.csv"):
        try:
            with open(os.path.join(d, name)) as f:
                rows = list(csv.DictReader(f))
        except OSError:
            continue
        if rows and "pred_d_ms" in rows[0]:
            break
        rows = []
    if not rows:
        return {}
    t0 = float(rows[0]["t_s"]) + omit
    rows = [r for r in rows if float(r["t_s"]) >= t0]
    if not rows:
        return {}
    fresh = [r for r in rows if r.get("stale") == "0"]
    out = {"ran_stale_pct": 100.0 * (len(rows) - len(fresh)) / len(rows)}
    if not fresh:
        return out
    def mean(col, scale=1.0):
        v = [float(r[col]) * scale for r in fresh if r.get(col) not in (None, "")]
        return st.mean(v) if v else None
    period = (float(fresh[-1]["t_s"]) - float(fresh[0]["t_s"])) / max(1, len(fresh) - 1)
    for i in (1, 2):
        out["ran_q%d_kb" % i] = mean("q%d_kB" % i)
        out["ran_w%d_ms" % i] = mean("w%d_ms" % i)
        out["ran_hol%d_ms" % i] = mean("hol%d_ms" % i)
        out["ran_cap%d_mbps" % i] = mean("cap%d_mbps" % i)
        out["ran_rate%d_mbps" % i] = mean("rate%d_mbps" % i)
        out["ran_mcs%d" % i] = mean("mcs%d" % i)
        out["ran_bler%d" % i] = mean("bler%d" % i)
        out["ran_cqi%d" % i] = mean("cqi%d" % i)
        out["ran_rlc_retx%d" % i] = mean("rlc_retx%d" % i, 1.0 / period if period > 0 else 0.0)
    gates = [r["gate"] for r in fresh if r.get("gate") in ("0", "1")]
    if gates:
        out["ran_gate_closed_pct"] = 100.0 * gates.count("0") / len(gates)
    pred = sorted(float(r["pred_d_ms"]) for r in fresh if r.get("pred_d_ms"))
    if pred:
        out["ran_pred_d_p50_ms"] = pred[len(pred) // 2]
    err = sorted(abs(float(r["pred_d_ms"]) - float(r["d_med_ms"])) for r in fresh
                 if r.get("pred_d_ms") and r.get("d_med_ms"))
    if err:
        out["ran_pred_err_ms"] = err[len(err) // 2]
    # The receiver measures packets sent about one one-way delay earlier than the prediction refers to:
    # compare prediction(t) with measurement(t + lag), lag 0..60 ms, and keep the best-correlated lag.
    pr = [float(r["pred_d_ms"]) if r.get("pred_d_ms") else None for r in fresh]
    me = [float(r["d_med_ms"]) if r.get("d_med_ms") else None for r in fresh]
    best = None
    for lag_s in range(0, 7):                                    # in control periods (10 ms)
        pairs = [(pr[i], me[i + lag_s]) for i in range(len(pr) - lag_s)
                 if pr[i] is not None and me[i + lag_s] is not None]
        if len(pairs) < 30:
            continue
        xs, ys = [p_[0] for p_ in pairs], [p_[1] for p_ in pairs]
        sx, sy = st.pstdev(xs), st.pstdev(ys)
        if sx == 0 or sy == 0:
            continue
        mx, my = st.mean(xs), st.mean(ys)
        corr = sum((x - mx) * (y - my) for x, y in pairs) / (len(pairs) * sx * sy)
        if best is None or corr > best[0]:
            e = sorted(abs(x - y) for x, y in pairs)
            best = (corr, lag_s * period * 1000.0, e[len(e) // 2])
    if best:
        out["ran_pred_corr"], out["ran_pred_lag_ms"], out["ran_pred_err_lag_ms"] = best
    return {k: v for k, v in out.items() if v is not None}


def read_ue(path):
    """ueN_netns file: 'ue1 oaitun_ue1 tx rx txb rxb txdrop rxdrop' -> {('ue1', 'tun'): [...], ('ue1', 'gre'): [...]}"""
    vals = {}
    try:
        with open(path) as f:
            for line in f:
                p = line.split()
                if len(p) >= 6:
                    kind = "gre" if p[1].startswith("gre") else "tun"
                    vals[(p[0], kind)] = [int(x) for x in p[2:]]
    except (OSError, ValueError):
        pass
    return vals


def collapse(vals):
    """one value if all gNB configs agree, else all of them joined with '/' (as gnb_param in common.sh)"""
    if not vals:
        return "?"
    return vals[0] if len(set(vals)) == 1 else "/".join(vals)


def pdcp_from_meta(path):
    """ood / t_reordering from the gNB config lines recorded in meta.txt (runs before run.env had them)"""
    ood, treord = [], []
    try:
        with open(path) as f:
            for line in f:
                m = re.match(r'\s*(out_of_order_delivery|t_reordering)\s*=\s*"?([^";\s]+)"?\s*;', line)
                if m:
                    (ood if m.group(1) == "out_of_order_delivery" else treord).append(m.group(2))
    except OSError:
        pass
    return collapse(ood), collapse(treord)


def parse_iperf(path):
    out = {}
    try:
        j = json.load(open(path))
    except (OSError, ValueError) as e:
        out["error"] = "no/invalid iperf.json (%s)" % e.__class__.__name__
        return out
    if "error" in j:
        out["error"] = j["error"]
    end = j.get("end", {})
    s, r = end.get("sum_sent", {}), end.get("sum_received", {})
    if r:
        out["thr_rx_mbps"] = r.get("bits_per_second", 0) / 1e6
    if s:
        out["thr_tx_mbps"] = s.get("bits_per_second", 0) / 1e6
        if "retransmits" in s:
            out["iperf_retx"] = s["retransmits"]
    return out


def parse_ping(path):
    out = {}
    try:
        txt = open(path).read()
    except OSError:
        return out
    m = re.search(r"([\d.]+)% packet loss", txt)
    if m:
        out["ping_loss_pct"] = float(m.group(1))
    m = re.search(r"= ([\d.]+)/([\d.]+)/([\d.]+)/", txt)
    if m:
        out["ping_min_ms"], out["ping_avg_ms"], out["ping_max_ms"] = (float(x) for x in m.groups())
    return out


def pct(vals, q):
    vals = sorted(vals)
    if not vals:
        return None
    k = (len(vals) - 1) * q / 100
    lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def parse_ss(path):
    """srtt samples of the data socket(s); the iperf3 control socket is excluded
    (kept: sockets that sent >= 10% of the bytes of the busiest socket)."""
    per_sock = {}   # peer -> {"rtt": [...], "bytes": max bytes_sent}
    peer = None
    try:
        f = open(path)
    except OSError:
        return {}
    with f:
        for line in f:
            if line.startswith(("ESTAB", "FIN", "CLOSE", "LAST", "SYN")):
                p = line.split()
                peer = p[-1] if len(p) >= 5 else None
                continue
            if peer and "rtt:" in line:
                d = per_sock.setdefault(peer, {"rtt": [], "bytes": 0})
                m = re.search(r"\brtt:([\d.]+)/", line)
                if m:
                    d["rtt"].append(float(m.group(1)))
                m = re.search(r"bytes_sent:(\d+)", line) or re.search(r"bytes_acked:(\d+)", line)
                if m:
                    d["bytes"] = max(d["bytes"], int(m.group(1)))
                peer = None
    if not per_sock:
        return {}
    top = max(d["bytes"] for d in per_sock.values())
    rtts = [r for d in per_sock.values() if d["bytes"] >= 0.1 * top for r in d["rtt"]]
    if not rtts:
        return {}
    return {"srtt_mean_ms": st.mean(rtts), "srtt_p50_ms": pct(rtts, 50),
            "srtt_p95_ms": pct(rtts, 95), "srtt_max_ms": max(rtts),
            "data_sockets": sum(1 for d in per_sock.values() if d["bytes"] >= 0.1 * top)}


def summarize_rep(d):
    env = read_env(os.path.join(d, "run.env"))
    row = {"dir": d, "config": env.get("config", "?"), "ack": env.get("ack", ""),
           "mode": env.get("mode", ""), "rep": env.get("rep", ""), "duration": env.get("duration", ""),
           "ood": env.get("ood"), "t_reordering": env.get("t_reordering"), "rps": env.get("rps", "?"),
           "path2_netem": env.get("path2_netem", "none"), "p2": env.get("p2", "rr"),
           "gso": env.get("gso_max_segs", "65535")}
    if not row["ood"] or not row["t_reordering"]:
        ood, treord = pdcp_from_meta(os.path.join(d, "meta.txt"))
        row["ood"] = row["ood"] or ood
        row["t_reordering"] = row["t_reordering"] or treord
    row.update(parse_iperf(os.path.join(d, "iperf.json")))
    a = read_nstat(os.path.join(d, "after.nstat_extdn"))
    b = read_nstat(os.path.join(d, "steady.nstat_extdn"))
    row["tcp_window"] = "steady" if b else "whole"
    if not b:
        b = read_nstat(os.path.join(d, "before.nstat_extdn"))
    for k, name in NSTAT_KEYS.items():
        if name in a and name in b:
            row[k] = a[name] - b[name]
    if row.get("out_segs"):
        row["retx_pct"] = 100.0 * row.get("retx_segs", 0) / row["out_segs"]
    if row.get("recoveries"):
        row["retx_per_recovery"] = row.get("retx_segs", 0) / row["recoveries"]
    if row.get("retx_segs"):
        row["spurious_pct"] = 100.0 * row.get("dsack_segs", 0) / row["retx_segs"]
    gb, ga = read_gre(os.path.join(d, "before.gre_extdn")), read_gre(os.path.join(d, "after.gre_extdn"))
    if all(k in gb and k in ga for k in ("gre1", "gre2")):
        # gre tx counters count GSO bursts (one per spraying decision), so work in bytes
        mss = read_mss(os.path.join(d, "ss_sender.txt"))
        dg = {g: [a_ - b_ for a_, b_ in zip(ga[g], gb[g])] for g in ("gre1", "gre2")}
        pay = {g: dg[g][2] - HDR * dg[g][0] for g in dg}          # TCP payload bytes sent
        if dg["gre1"][2] + dg["gre2"][2]:
            row["path2_share_pct"] = 100.0 * dg["gre2"][2] / (dg["gre1"][2] + dg["gre2"][2])
        if dg["gre1"][0] + dg["gre2"][0]:
            row["burst_segs"] = (pay["gre1"] + pay["gre2"]) / mss / (dg["gre1"][0] + dg["gre2"][0])
        ub, ua = read_ue(os.path.join(d, "before.ue_netns")), read_ue(os.path.join(d, "after.ue_netns"))
        if ua and ub:
            lost = {}
            for n, g in ((1, "gre1"), (2, "gre2")):
                k = ("ue%d" % n, "tun")
                if k in ua and k in ub:
                    du = [a_ - b_ for a_, b_ in zip(ua[k], ub[k])]   # tx rx txb rxb ...
                    lost[n] = pay[g] - (du[3] - HDR * du[1])
                    row["dl%d_lost" % n] = lost[n] / mss
                    row["ul%d_lost" % n] = du[0] - dg[g][1]
            if len(lost) == 2 and pay["gre1"] + pay["gre2"] > 0:
                row["dl_lost_pct"] = 100.0 * (lost[1] + lost[2]) / (pay["gre1"] + pay["gre2"])
    try:
        ctrl_omit = float(env.get("omit", 0) or 0)
    except ValueError:
        ctrl_omit = 0.0
    row.update(parse_ctrl(os.path.join(d, "ctrl.csv"), ctrl_omit))
    row.update(parse_ran(d, ctrl_omit))
    row.update(parse_ping(os.path.join(d, "ping_idle.txt")))
    row.update(parse_ss(os.path.join(d, "ss_sender.txt")))
    if USE_PCAP and analyze_pcap is not None and any(f.endswith(".pcap") for f in os.listdir(d)):
        try:
            omit = float(env.get("omit", 0) or 0)
        except ValueError:
            omit = 0.0
        row.update(pcap_metrics(analyze_pcap.analyze_rep(d, omit)))
    return row


def pcap_metrics(conns):
    """per-repetition pcap metrics; MPTCP has one entry per subflow: sum counts, average the rest"""
    if not conns:
        return {}
    def vals(k):
        return [c[k] for c in conns if c.get(k) is not None]
    out = {}
    for k in ("retx_arr", "real_loss", "spurious"):
        out["pc_" + k] = sum(vals(k))
    out["pc_stalls"] = sum(c.get("stalls1", 0) + c.get("stalls2", 0) for c in conns)
    out["pc_stall_ms"] = sum(c.get("stall1_ms", 0) + c.get("stall2_ms", 0) for c in conns)
    for src, dst in (("reord_pct", "pc_reord_pct"), ("same_reord_pct", "pc_same_reord_pct"),
                     ("late_p50", "pc_late_p50_ms"), ("late_p99", "pc_late_p99_ms"),
                     ("late_gt_5", "pc_late_gt5_pct"), ("late_gt_10", "pc_late_gt10_pct"),
                     ("owd1_p50", "pc_owd1_p50_ms"), ("owd1_p95", "pc_owd1_p95_ms"),
                     ("owd2_p50", "pc_owd2_p50_ms"), ("owd2_p95", "pc_owd2_p95_ms"),
                     ("ddiff_p5", "pc_ddiff_p5_ms"), ("ddiff_p50", "pc_ddiff_p50_ms"), ("ddiff_p95", "pc_ddiff_p95_ms")):
        v = vals(src)
        if v:
            out[dst] = st.mean(v)
    v = vals("cap_pct")
    if v:
        out["pc_cap_pct"] = min(v)
    return out


CTRL_COLS = ["ctrl_p2_mean", "ctrl_k_mean", "ctrl_d_p50_ms", "ctrl_d_p95_ms", "ctrl_updates"]
RAN_COLS = ["ran_q1_kb", "ran_q2_kb", "ran_w1_ms", "ran_w2_ms", "ran_hol1_ms", "ran_hol2_ms",
            "ran_cap1_mbps", "ran_cap2_mbps", "ran_rate1_mbps", "ran_rate2_mbps", "ran_mcs1", "ran_mcs2",
            "ran_bler1", "ran_bler2", "ran_cqi1", "ran_cqi2", "ran_rlc_retx1", "ran_rlc_retx2",
            "ran_pred_d_p50_ms", "ran_pred_err_ms", "ran_pred_corr", "ran_pred_lag_ms",
            "ran_pred_err_lag_ms", "ran_gate_closed_pct", "ran_stale_pct"]
PC_COLS = ["pc_retx_arr", "pc_real_loss", "pc_spurious", "pc_reord_pct", "pc_same_reord_pct",
           "pc_late_p50_ms", "pc_late_p99_ms", "pc_late_gt5_pct", "pc_late_gt10_pct",
           "pc_owd1_p50_ms", "pc_owd1_p95_ms", "pc_owd2_p50_ms", "pc_owd2_p95_ms",
           "pc_ddiff_p5_ms", "pc_ddiff_p50_ms", "pc_ddiff_p95_ms", "pc_stalls", "pc_stall_ms", "pc_cap_pct"]

COLS = ["config", "ack", "mode", "ood", "t_reordering", "rps", "path2_netem", "p2", "gso", "rep", "duration", "tcp_window", "thr_rx_mbps", "thr_tx_mbps", "iperf_retx",
        "retx_segs", "out_segs", "retx_pct", "dsack_segs", "spurious_pct", "sack_reorder", "timeouts",
        "spurious_rtos", "loss_probes", "dsack_undo", "recoveries", "retx_per_recovery",
        "partial_undo", "full_undo", "lost_retx", "dsack_ign_noundo", "dsack_ign_old", "path2_share_pct", "burst_segs",
        "dl1_lost", "dl2_lost", "dl_lost_pct", "ul1_lost", "ul2_lost", "srtt_mean_ms", "srtt_p50_ms",
        "srtt_p95_ms", "srtt_max_ms", "data_sockets", "ping_avg_ms", "ping_min_ms", "ping_max_ms",
        "ping_loss_pct"] + PC_COLS + CTRL_COLS + RAN_COLS + ["error", "dir"]
AGG = ["thr_rx_mbps", "iperf_retx", "retx_pct", "spurious_pct", "timeouts", "recoveries",
       "retx_per_recovery", "partial_undo", "lost_retx", "path2_share_pct", "burst_segs",
       "dl1_lost", "dl2_lost", "dl_lost_pct", "ul1_lost", "ul2_lost",
       "srtt_mean_ms", "srtt_p95_ms", "ping_avg_ms"] + PC_COLS + CTRL_COLS + RAN_COLS


def main(dirs):
    reps = []
    for top in dirs:
        for root, _, files in os.walk(top):
            if "run.env" in files:
                reps.append(summarize_rep(root))
    if not reps:
        sys.exit("no repetitions (run.env) found below: " + " ".join(dirs))
    key = lambda r: (r["config"], r["ack"], r["mode"], r["ood"], r["t_reordering"], r["rps"], r["path2_netem"], r["p2"], r["gso"])
    reps.sort(key=lambda r: key(r) + (str(r["rep"]), r["dir"]))
    outdir = dirs[0]
    def rounded(r):
        return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in r.items()}
    with open(os.path.join(outdir, "summary_reps.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rounded(r) for r in reps)

    groups = {}
    for r in reps:
        if "error" in r and "thr_rx_mbps" not in r:
            continue
        groups.setdefault(key(r), []).append(r)
    agg_rows = []
    for (cfg, ack, mode, ood, treord, rps, netem, p2, gso), rs in sorted(groups.items()):
        row = {"config": cfg, "ack": ack, "mode": mode, "ood": ood, "t_reordering": treord, "rps": rps,
               "path2_netem": netem, "p2": p2, "gso": gso, "n": len(rs)}
        for m in AGG:
            v = [r[m] for r in rs if r.get(m) is not None]
            if v:
                row[m + "_mean"] = st.mean(v)
                row[m + "_std"] = st.stdev(v) if len(v) > 1 else 0.0
        agg_rows.append(row)
    fields = ["config", "ack", "mode", "ood", "t_reordering", "rps", "path2_netem", "p2", "gso", "n"] + [m + s for m in AGG for s in ("_mean", "_std")]
    with open(os.path.join(outdir, "summary_configs.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rounded(r) for r in agg_rows)

    def ms(row, m, fmt="%.1f"):
        if m + "_mean" not in row:
            return "-"
        return (fmt + " ± " + fmt) % (row[m + "_mean"], row[m + "_std"])

    hdr = "%-13s %-6s %-4s %-8s %-11s %-5s %-5s %3s  %-15s %-13s %-13s %-13s %-13s %-13s %-11s" % (
        "config", "ack", "ood", "t_reord", "path2_delay", "p2", "gso", "n", "thr_rx [Mb/s]", "retx [%]", "spurious [%]", "path2 [%]",
        "srtt [ms]", "srtt p95", "burst_segs")
    print(hdr)
    print("-" * len(hdr))
    for r in agg_rows:
        print("%-13s %-6s %-4s %-8s %-11s %-5s %-5s %3d  %-15s %-13s %-13s %-13s %-13s %-13s %-11s" % (
            r["config"], r["ack"] or "-", r["ood"], r["t_reordering"], r["path2_netem"], r["p2"], r["gso"], r["n"], ms(r, "thr_rx_mbps"),
            ms(r, "retx_pct", "%.2f"), ms(r, "spurious_pct"), ms(r, "path2_share_pct"),
            ms(r, "srtt_mean_ms"), ms(r, "srtt_p95_ms"), ms(r, "burst_segs")))
    for r in agg_rows:
        if "ctrl_p2_mean_mean" in r:
            print("  %s (%s): controller path-2 share %s, measured delay difference p50 %s ms / p95 %s ms" % (
                r["config"], r["ack"] or "-", ms(r, "ctrl_p2_mean", "%.3f"), ms(r, "ctrl_d_p50_ms", "%.2f"),
                ms(r, "ctrl_d_p95_ms", "%.2f")))
    for r in agg_rows:
        if "ran_q1_kb_mean" in r:
            print("  %s (%s) RAN: queue %s / %s kB, hol %s / %s ms, mcs %s / %s, bler %s / %s, "
                  "predicted delay diff %s ms%s" % (
                      r["config"], r["ack"] or "-", ms(r, "ran_q1_kb"), ms(r, "ran_q2_kb"), ms(r, "ran_hol1_ms"),
                      ms(r, "ran_hol2_ms"), ms(r, "ran_mcs1"), ms(r, "ran_mcs2"), ms(r, "ran_bler1", "%.3f"),
                      ms(r, "ran_bler2", "%.3f"), ms(r, "ran_pred_d_p50_ms"),
                      (", |pred - measured| %s ms" % ms(r, "ran_pred_err_ms")) if "ran_pred_err_ms_mean" in r else ""))
        if "ran_gate_closed_pct_mean" in r and r["config"] == "rack_ran":
            print("    path 2 closed by the gate %s %% of the time" % ms(r, "ran_gate_closed_pct"))
        if "ran_pred_corr_mean" in r:
            print("    prediction vs measurement: best correlation %s at lag %s ms (median error there %s ms)" % (
                ms(r, "ran_pred_corr", "%.2f"), ms(r, "ran_pred_lag_ms", "%.0f"), ms(r, "ran_pred_err_lag_ms")))
    failed = [r for r in reps if "error" in r]
    for r in failed:
        print("FAILED:", r["dir"], "-", r["error"])
    print("\nwritten: %s, %s" % (os.path.join(outdir, "summary_reps.csv"),
                                 os.path.join(outdir, "summary_configs.csv")))


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--no-pcap"]
    if not args:
        sys.exit(__doc__)
    USE_PCAP = "--no-pcap" not in sys.argv[1:]
    main(args)
