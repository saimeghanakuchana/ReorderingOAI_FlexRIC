#!/usr/bin/env python3
"""analyze_pcap.py -- receiver-side analysis of the veth-main1/2 captures (run_*.sh -p).

Usage: python3 analyze_pcap.py [--whole] <results-dir> [<results-dir> ...]
Writes pcap_reps.csv (one row per repetition and data connection) and pcap_configs.csv
(mean / std per configuration) next to the first directory and prints a table.
Only the Python standard library is needed.

Counting window: like the iperf3 throughput, the counts leave out the first `omit` seconds of each
transfer (slow start; `omit` from run.env, default 2 s). Packets from that period are still used to
recognise originals. --whole counts the entire transfer. Stalls, capture coverage and ACK counts
always cover the whole transfer.

The captures are taken at the merge point (root namespace, after GRE decapsulation), so every
data packet carries the path it came over (veth-main1 = path 1, veth-main2 = path 2), its
arrival time, and the sender's TCP timestamp (TSval, 1 ms clock of the ext-dn sender).

Per data connection (rack: one connection on both paths; mptcp: one subflow per path):
  pkts, path2_pct         data segments received (after splitting GRO-merged packets), share on path 2
  retx_arr                arrivals that are retransmissions (TSval newer than any original of a
                          higher sequence number: the sender's originals go out in sequence order)
  real_loss               sequence numbers whose original never arrived (repaired by a retransmission)
  spurious                retransmission arrivals whose original also arrived (= duplicates)
  spur_orig_late_ms       median lateness of the originals that were retransmitted spuriously
  spur_late_gt30_pct      % of those originals more than 30 ms late (stall-driven, not path skew)
  reord_pct               originals that arrived after an original of a higher sequence number
  same_reord_pct          same, counting only overtakers on the same path (PDCP OOD=0 should remove
                          reordering that happens below PDCP)
  late_p50/p90/p99/max    lateness of reordered originals [ms]: arrival - first arrival of any higher seq
  late_gt_X               % of all originals more than X ms late (X = 2, 5, 10, 20). RACK's reo_wnd
                          starts at min_rtt/4 (~1.3 ms here) and grows in min_rtt/4 steps per DSACK round.
  owd1/owd2_p50/p95       one-way delay per path relative to the smallest one seen [ms]
                          (arrival - TSval; the clock offset cancels; 1 ms resolution)
  ddiff_p5/p50/p95        path 2 minus path 1 delay in 100 ms windows [ms] (only for a connection
                          that uses both paths, i.e. rack / rack_pin1)
  stalls1/2, stall1/2_ms   delivery stalls per path: nothing arrives for > 100 ms although the next
                          packet was sent right after the previous one (radio link / scheduler freeze)
  cap_pct                 distinct segments captured / segments in the sequence span (~100 % expected;
                          lower means tcpdump dropped packets, see tcpdump1/2.log). Merged packets
                          (GRO, several segments per captured packet) are split before counting.
  acks1/acks2             pure ACKs sent by the receiver on each path; ack_ratio = ACKs / data packets
"""
import csv
import os
import statistics as st
import struct
import sys

SERVER_PORT = 5201
TOL_MS = 1          # TSval slack when deciding "original vs retransmission"
WIN_S = 0.1         # window for the delay difference
STALL_MS = 100      # a path delivering nothing for longer than this is a stall


def read_env(path):
    env = {}
    try:
        with open(path) as f:
            for line in f:
                if "=" in line:
                    k, v = line.rstrip("\n").split("=", 1)
                    env[k] = v
    except OSError:
        pass
    return env


def read_pcap(path, pathid, out):
    """append (t, path, src, sport, dst, dport, seq, plen, flags, tsval, win) of TCP/IPv4 packets"""
    try:
        f = open(path, "rb")
    except OSError:
        return
    with f:
        gh = f.read(24)
        if len(gh) < 24:
            return
        magic = struct.unpack("<I", gh[:4])[0]
        if magic in (0xA1B2C3D4, 0xA1B23C4D):
            e = "<"
        else:
            e = ">"
            magic = struct.unpack(">I", gh[:4])[0]
        nano = magic == 0xA1B23C4D
        linktype = struct.unpack(e + "I", gh[20:24])[0]
        l2 = 14 if linktype == 1 else 16 if linktype == 113 else 0
        rh = struct.Struct(e + "IIII")
        div = 1e9 if nano else 1e6
        while True:
            h = f.read(16)
            if len(h) < 16:
                break
            ts_s, ts_f, incl, orig = rh.unpack(h)
            d = f.read(incl)
            if len(d) < incl:
                break
            if l2 == 14 and d[12:14] != b"\x08\x00":
                continue
            ip = l2
            if len(d) < ip + 20 or d[ip] >> 4 != 4 or d[ip + 9] != 6:
                continue
            ihl = (d[ip] & 15) * 4
            tot = struct.unpack(">H", d[ip + 2:ip + 4])[0]
            tcp = ip + ihl
            if len(d) < tcp + 20:
                continue
            sport, dport, seq, ack, off, flags, win = struct.unpack(">HHIIBBH", d[tcp:tcp + 16])
            thl = (off >> 4) * 4
            plen = tot - ihl - thl
            tsval = None
            o, end = tcp + 20, min(tcp + thl, len(d))
            while o < end:
                k = d[o]
                if k == 0:
                    break
                if k == 1:
                    o += 1
                    continue
                if o + 1 >= end:
                    break
                ln = d[o + 1]
                if ln < 2:
                    break
                if k == 8 and o + 10 <= end:
                    tsval = struct.unpack(">I", d[o + 2:o + 6])[0]
                o += ln
            out.append((ts_s + ts_f / div, pathid, d[ip + 12:ip + 16], sport, d[ip + 16:ip + 20], dport,
                        seq, plen, flags, tsval, win))


def pct(v, q):
    v = sorted(v)
    if not v:
        return None
    k = (len(v) - 1) * q / 100.0
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def analyze_conn(data, acks, t_from=None):
    """data: list of (t, path, seq_rel, plen, tsval) sorted by t; acks: list of (t, path).
    t_from: count retransmissions, reordering and delays only for arrivals at or after this time
    (classification still uses every packet, so originals sent earlier are recognised)."""
    tf = t_from if t_from is not None else float("-inf")
    r = {"pkts": len(data)}
    paths = {p for _, p, _, _, _ in data}
    r["path2_pct"] = 100.0 * sum(1 for x in data if x[1] == 2) / len(data)
    by_seq = {}
    for i, (t, p, s, ln, tsv) in enumerate(data):
        by_seq.setdefault(s, []).append(i)
    seqs = sorted(by_seq)
    INF = float("inf")
    # suffix min of TSval over all arrivals of higher sequence numbers
    m_ts = [INF] * len(seqs)
    cur = INF
    for j in range(len(seqs) - 1, -1, -1):
        m_ts[j] = cur
        for i in by_seq[seqs[j]]:
            tsv = data[i][4]
            if tsv is not None and tsv < cur:
                cur = tsv
    orig = {}         # seq index -> arrival index of the original
    retx_arr = real_loss = spurious = 0
    retx_path = {1: 0, 2: 0}
    spur_idx = []
    for j, s in enumerate(seqs):
        o = None
        nre = 0               # retransmission arrivals inside the window
        for i in by_seq[s]:
            tsv = data[i][4]
            if tsv is None or m_ts[j] == INF or tsv <= m_ts[j] + TOL_MS:
                if o is None:
                    o = i
                    continue
                # second "original": duplicate within the same ms (counted as retransmission)
            if data[i][0] >= tf:
                nre += 1
                retx_path[data[i][1]] += 1
        retx_arr += nre
        if o is None:
            if nre:
                real_loss += 1
        else:
            orig[j] = o
            if nre:
                spurious += nre
                spur_idx.append(j)
    r.update(retx_arr=retx_arr, real_loss=real_loss, spurious=spurious,
             retx_arr1=retx_path[1], retx_arr2=retx_path[2])
    # reordering of originals: lateness against the first arrival of any higher original
    late = {}
    late_same = {}
    first_any = INF
    first_path = {1: INF, 2: INF}
    for j in range(len(seqs) - 1, -1, -1):
        if j in orig:
            t, p = data[orig[j]][0], data[orig[j]][1]
            if t > first_any:
                late[j] = (t - first_any) * 1000.0
            if t > first_path[p]:
                late_same[j] = (t - first_path[p]) * 1000.0
            first_any = min(first_any, t)
            first_path[p] = min(first_path[p], t)
    in_win = {j for j, i in orig.items() if data[i][0] >= tf}
    late = {j: v for j, v in late.items() if j in in_win}
    late_same = {j: v for j, v in late_same.items() if j in in_win}
    n_orig = len(in_win)
    lv = list(late.values())
    r["reord_pct"] = 100.0 * len(lv) / n_orig if n_orig else None
    r["same_reord_pct"] = 100.0 * len(late_same) / n_orig if n_orig else None
    for q in (50, 90, 99):
        r["late_p%d" % q] = pct(lv, q)
    r["late_max"] = max(lv) if lv else None
    for x in (2, 5, 10, 20):
        r["late_gt_%d" % x] = 100.0 * sum(1 for v in lv if v > x) / n_orig if n_orig else None
    ls = list(late_same.values())
    r["same_late_p50"], r["same_late_p99"] = pct(ls, 50), pct(ls, 99)
    sl = [late.get(j, 0.0) for j in spur_idx]
    r["spur_orig_late_ms"] = pct(sl, 50)
    r["spur_late_gt30_pct"] = 100.0 * sum(1 for v in sl if v > 30) / len(sl) if sl else None
    r["spur_orig_on2_pct"] = 100.0 * sum(1 for j in spur_idx if data[orig[j]][1] == 2) / len(spur_idx) if spur_idx else None
    # one-way delay (arrival - TSval) of originals, relative to the smallest value seen
    owd = [(data[i][0], data[i][1], data[i][0] * 1000.0 - data[i][4]) for i in orig.values()
           if data[i][4] is not None and data[i][0] >= tf]
    if owd:
        base = min(x[2] for x in owd)
        for p in (1, 2):
            v = [x[2] - base for x in owd if x[1] == p]
            r["owd%d_p50" % p], r["owd%d_p95" % p] = pct(v, 50), pct(v, 95)
        if paths == {1, 2}:
            bins = {}
            t0 = min(x[0] for x in owd)
            for t, p, d in owd:
                bins.setdefault(int((t - t0) / WIN_S), {1: [], 2: []})[p].append(d)
            diffs = [st.median(b[2]) - st.median(b[1]) for b in bins.values() if len(b[1]) >= 5 and len(b[2]) >= 5]
            r["ddiff_p5"], r["ddiff_p50"], r["ddiff_p95"] = pct(diffs, 5), pct(diffs, 50), pct(diffs, 95)
            r["ddiff_abs_gt5_pct"] = 100.0 * sum(1 for d in diffs if abs(d) > 5) / len(diffs) if diffs else None
    # stalls: a path delivers nothing for > STALL_MS although the next packet was sent right after the
    # previous one (TSval step < half the gap) -- a gap caused by capture loss shows a matching TSval jump
    for p in (1, 2):
        dp = [x for x in data if x[1] == p]
        n = tot = 0
        for a, b in zip(dp, dp[1:]):
            gap = (b[0] - a[0]) * 1000.0
            if gap > STALL_MS and a[4] is not None and b[4] is not None and b[4] - a[4] < gap / 2:
                n += 1
                tot += gap
        r["stalls%d" % p], r["stall%d_ms" % p] = n, tot
    # capture coverage: distinct sequence numbers captured / sequence span in segments
    mss = st.mode(x[3] for x in data)
    r["cap_pct"] = 100.0 * len(seqs) / max(1, (seqs[-1] - seqs[0]) // mss + 1)
    r["acks1"] = sum(1 for _, p in acks if p == 1)
    r["acks2"] = sum(1 for _, p in acks if p == 2)
    r["ack_ratio"] = (r["acks1"] + r["acks2"]) / len(data)
    return r


def split_gro(data):
    """The receiver merges consecutive in-order segments (GRO) before tcpdump sees them, so one
    captured packet can carry several MSS-sized segments. Split them back: GRO only merges segments
    with identical TCP options, so every part keeps the packet's TSval and arrival time."""
    mss = st.mode(x[3] for x in data)
    out = []
    for t, p, s, ln, tsv in data:
        if ln <= mss:
            out.append((t, p, s, ln, tsv))
            continue
        off = 0
        while off < ln:
            part = min(mss, ln - off)
            out.append((t, p, (s + off) & 0xFFFFFFFF, part, tsv))
            off += part
    return out


def analyze_rep(d, omit=0.0):
    """omit: seconds after the first data packet that are left out of the counts (iperf3 -O)"""
    pk = []
    read_pcap(os.path.join(d, "veth-main1.pcap"), 1, pk)
    read_pcap(os.path.join(d, "veth-main2.pcap"), 2, pk)
    if not pk:
        return []
    pk.sort(key=lambda x: x[0])
    conns = {}   # (server ip, server port, client ip, client port) -> {"data": [], "acks": [], "isn": seq}
    for t, p, src, sp, dst, dp, seq, plen, flags, tsv, win in pk:
        if sp == SERVER_PORT:
            c = conns.setdefault((src, sp, dst, dp), {"data": [], "acks": [], "isn": None, "bytes": 0})
            if flags & 0x02:            # SYN-ACK
                c["isn"] = seq + 1
                continue
            if plen > 0:
                if c["isn"] is None:
                    c["isn"] = seq
                c["data"].append((t, p, (seq - c["isn"]) & 0xFFFFFFFF, plen, tsv))
                c["bytes"] += plen
        elif dp == SERVER_PORT and plen == 0 and not flags & 0x07:
            c = conns.setdefault((dst, dp, src, sp), {"data": [], "acks": [], "isn": None, "bytes": 0})
            c["acks"].append((t, p))
    top = max((c["bytes"] for c in conns.values()), default=0)
    rows = []
    for k, c in conns.items():
        if top and c["bytes"] >= 0.1 * top and len(c["data"]) > 100:
            t_from = c["data"][0][0] + omit if omit else None
            r = analyze_conn(split_gro(c["data"]), c["acks"], t_from)
            r["window"] = "after %gs" % omit if omit else "whole"
            r["conn"] = "%d.%d.%d.%d:%d" % (tuple(k[2]) + (k[3],))
            rows.append(r)
    return rows


COLS = ["config", "ack", "ood", "t_reordering", "rps", "path2_netem", "p2", "gso", "rep", "window", "conn", "pkts", "path2_pct", "retx_arr", "retx_arr1",
        "retx_arr2", "real_loss", "spurious", "spur_orig_late_ms", "spur_late_gt30_pct", "spur_orig_on2_pct", "reord_pct",
        "same_reord_pct", "late_p50", "late_p90", "late_p99", "late_max", "late_gt_2", "late_gt_5",
        "late_gt_10", "late_gt_20", "same_late_p50", "same_late_p99", "owd1_p50", "owd1_p95", "owd2_p50",
        "owd2_p95", "ddiff_p5", "ddiff_p50", "ddiff_p95", "ddiff_abs_gt5_pct", "stalls1", "stall1_ms", "stalls2", "stall2_ms", "cap_pct",
        "acks1", "acks2", "ack_ratio", "dir"]
AGG = COLS[COLS.index("pkts"):-1]


def main(dirs, whole=False):
    rows = []
    for top in dirs:
        for root, _, files in sorted(os.walk(top)):
            if "run.env" in files and any(f.endswith(".pcap") for f in files):
                env = read_env(os.path.join(root, "run.env"))
                try:
                    omit = 0.0 if whole else float(env.get("omit", 0) or 0)
                except ValueError:
                    omit = 0.0
                for r in analyze_rep(root, omit):
                    r.update(config=env.get("config", "?"), ack=env.get("ack", ""), ood=env.get("ood", "?"),
                             t_reordering=env.get("t_reordering", "?"), rps=env.get("rps", "?"),
                             path2_netem=env.get("path2_netem", "none"), p2=env.get("p2", "rr"), gso=env.get("gso_max_segs", "65535"),
                             rep=env.get("rep", ""), dir=root)
                    rows.append(r)
                print("done:", root, file=sys.stderr)
    if not rows:
        sys.exit("no repetitions with pcaps below: " + " ".join(dirs))
    rnd = lambda r: {k: (round(v, 3) if isinstance(v, float) else v) for k, v in r.items()}
    outdir = dirs[0]
    with open(os.path.join(outdir, "pcap_reps.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rnd(r) for r in rows)
    # configuration means; mptcp subflows are told apart by path (subflow on path 1 / path 2)
    def key(r):
        sub = ""
        if r["config"] == "mptcp":
            sub = "sf2" if r["path2_pct"] > 50 else "sf1"
        return (r["config"], r["ack"], r["ood"], r["t_reordering"], r["rps"], r["path2_netem"], r["p2"], r["gso"], sub)
    groups = {}
    for r in rows:
        groups.setdefault(key(r), []).append(r)
    agg = []
    for k, rs in sorted(groups.items()):
        a = dict(zip(("config", "ack", "ood", "t_reordering", "rps", "path2_netem", "p2", "gso", "sub"), k), n=len(rs))
        for m in AGG:
            v = [r[m] for r in rs if r.get(m) is not None]
            if v:
                a[m + "_mean"] = st.mean(v)
                a[m + "_std"] = st.stdev(v) if len(v) > 1 else 0.0
        agg.append(a)
    fields = ["config", "ack", "ood", "t_reordering", "rps", "path2_netem", "p2", "gso", "sub", "n"] + [m + s for m in AGG for s in ("_mean", "_std")]
    with open(os.path.join(outdir, "pcap_configs.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rnd(a) for a in agg)

    def g(a, m, fmt="%.1f"):
        return fmt % a[m + "_mean"] if m + "_mean" in a else "-"
    hdr = ("%-13s %-5s %-3s %-11s %-5s %-5s %-4s %2s | %7s %6s %6s %6s %5s | %6s %6s %6s %6s %6s | %6s %6s %6s"
           % ("config", "ack", "ood", "path2_delay", "p2", "gso", "sub", "n", "retx", "real", "spur", "spLate", "reo%", "same%", "p50", "p99",
              ">5ms%", ">10ms%", "dd_p5", "dd_p50", "dd_p95"))
    print(hdr)
    print("-" * len(hdr))
    for a in agg:
        print("%-13s %-5s %-3s %-11s %-5s %-5s %-4s %2d | %7s %6s %6s %6s %5s | %6s %6s %6s %6s %6s | %6s %6s %6s" % (
            a["config"], a["ack"] or "-", a["ood"], a["path2_netem"], a["p2"], a["gso"], a["sub"] or "-", a["n"], g(a, "retx_arr", "%.0f"),
            g(a, "real_loss", "%.0f"), g(a, "spurious", "%.0f"), g(a, "spur_orig_late_ms"), g(a, "reord_pct"),
            g(a, "same_reord_pct"), g(a, "late_p50", "%.2f"), g(a, "late_p99"), g(a, "late_gt_5", "%.2f"),
            g(a, "late_gt_10", "%.2f"), g(a, "ddiff_p5"), g(a, "ddiff_p50"), g(a, "ddiff_p95")))
    print("\nwritten: %s, %s" % (os.path.join(outdir, "pcap_reps.csv"), os.path.join(outdir, "pcap_configs.csv")))


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--whole"]
    if not args:
        sys.exit(__doc__)
    main(args, whole="--whole" in sys.argv[1:])
