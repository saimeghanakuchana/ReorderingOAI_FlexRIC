#!/usr/bin/env python3
"""spray_ctrl.py -- closed-loop (delay-equalizing) per-packet spraying for the 30.30.30.x flow.

Goal: keep (queueing delay + path delay) equal on both paths, so the segments of the single TCP
flow arrive in sequence order even when path 2 is longer. The split is shifted towards the path
that delivers EARLIER: its gNB queue grows until both paths deliver at the same time.

Loop, every --period seconds (run as root in the root namespace, next to iperf):
  measure  data segments arriving on veth-main1 / veth-main2 (AF_PACKET, kernel timestamps).
           For each segment, its sequence-order neighbours that came over the OTHER path give a
           sample  d = t(path-2 segment) - t(path-1 segment)  (both times from the receiver's
           clock, neighbours were sent ~0.1 ms apart). d > 0: path 2 delivers later.
  decide   PI control on the median d of the period:  p2 = P0 - Kp*e - Ki*sum(e*dt),  e = d - target,
           clamped to [pmin, pmax] (no integration while clamped).
  act      p2 is turned into a deterministic pattern: k of every N packets to path 2, evenly
           spaced (as P2=k/N in set_paths), with dithering between neighbouring k so the average
           share follows p2 more finely than 1/N. The ext-dn mangle OUTPUT chain is replaced
           atomically with iptables-restore, run by a persistent shell inside the container
           (the container's own iptables, the same binary set_paths uses).

Log (--log, CSV): t_s, samples, d_med_ms, e_ms, p2, k, applied (1 = rules rewritten this period).
Pure stdlib; Linux only.
"""
import argparse
import os
import select
import signal
import socket
import statistics
import struct
import subprocess
import sys
import time
from collections import deque

ETH_P_IP = 0x0800
SO_TIMESTAMPNS = 35          # Linux (SO_TIMESTAMPNS_OLD); not exported by older Python versions
MASK32 = 0xFFFFFFFF


def ip2int(s):
    return struct.unpack("!I", socket.inet_aton(s))[0]


def open_sock(ifname):
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_IP))
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
    s.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
    s.bind((ifname, ETH_P_IP))
    s.setblocking(False)
    return s


def parse(pkt, src, dst):
    """-> (seq, end) of a data segment src -> dst, else None. Ethernet framing (veth)."""
    if len(pkt) < 14 + 20 + 20 or pkt[12:14] != b"\x08\x00":
        return None
    ip = 14
    ihl = (pkt[ip] & 0x0F) * 4
    if pkt[ip + 9] != 6:
        return None
    s_ip, d_ip = struct.unpack_from("!II", pkt, ip + 12)
    if s_ip != src or d_ip != dst:
        return None
    tot = struct.unpack_from("!H", pkt, ip + 2)[0]
    tcp = ip + ihl
    seq = struct.unpack_from("!I", pkt, tcp + 4)[0]
    thl = (pkt[tcp + 12] >> 4) * 4
    plen = tot - ihl - thl            # GRO-merged packets: one range covering several segments
    if plen <= 0:
        return None
    return seq, (seq + plen) & MASK32


class Pairing:
    """Neighbour matching across the two paths -> delay-difference samples (seconds)."""

    def __init__(self, keep=2.0):
        self.by_start = ({}, {})      # [path index] seq -> t
        self.by_end = ({}, {})        # [path index] end -> t
        self.order = deque()          # (t, path, seq, end) for eviction
        self.keep = keep
        self.samples = []

    def add(self, path, seq, end, t):
        p, q = path - 1, 2 - path
        if seq in self.by_start[p]:   # duplicate / retransmission of a segment already seen
            return
        for tq in (self.by_end[q].get(seq), self.by_start[q].get(end)):
            if tq is not None:        # other-path neighbour just before / just after in sequence
                self.samples.append(t - tq if path == 2 else tq - t)
        self.by_start[p][seq] = t
        self.by_end[p][end] = t
        self.order.append((t, p, seq, end))

    def evict(self, now):
        while self.order and now - self.order[0][0] > self.keep:
            _, p, seq, end = self.order.popleft()
            self.by_start[p].pop(seq, None)
            self.by_end[p].pop(end, None)


class Rules:
    """Writes the ext-dn mangle OUTPUT chain through a persistent shell in the container."""

    def __init__(self, extdn, src, dst, mark, n):
        self.src, self.dst, self.mark, self.n = src, dst, mark, n
        self.sh = subprocess.Popen(["docker", "exec", "-i", extdn, "sh"], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
        self.fd = self.sh.stdout.fileno()
        os.set_blocking(self.fd, False)
        self.pending = False          # an update was sent and its "ok" not yet read
        self.buf = ""
        self.errors = []

    def write(self, k):
        lines = ["*mangle", "-F OUTPUT"]
        for j in range(k):            # same construction as P2=k/n in common.sh set_paths
            lines.append("-A OUTPUT -s %s/32 -d %s/32 -m statistic --mode nth --every %d --packet %d "
                         "-j MARK --set-mark %s" % (self.src, self.dst, self.n, j * self.n // k, self.mark))
        lines += ["-A OUTPUT -m mark --mark %s -j RETURN" % self.mark, "COMMIT"]
        cmd = "iptables-restore --noflush <<'EOF'\n%s\nEOF\necho __ok__\n" % "\n".join(lines)
        self.sh.stdin.write(cmd.encode())
        self.pending = True

    def poll(self):
        try:
            chunk = os.read(self.fd, 65536)
        except BlockingIOError:
            return
        if not chunk:                 # shell exited
            if self.pending:
                self.errors.append("container shell exited")
                print("spray_ctrl: container shell exited", file=sys.stderr)
            self.pending = False
            return
        if chunk:
            self.buf += chunk.decode(errors="replace")
            *done, self.buf = self.buf.split("\n")
            for line in done:
                if line.strip() == "__ok__":
                    self.pending = False
                elif line.strip():
                    self.errors.append(line.strip())
                    print("iptables-restore:", line.strip(), file=sys.stderr)

    def close(self):
        try:
            self.sh.stdin.close()
            self.sh.wait(timeout=2)
        except Exception:
            self.sh.kill()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--extdn", default="oai-ext-dn")
    ap.add_argument("--if1", default="veth-main1")
    ap.add_argument("--if2", default="veth-main2")
    ap.add_argument("--src", default="30.30.30.2", help="data sender (ext-dn)")
    ap.add_argument("--dst", default="30.30.30.1", help="data receiver (root namespace)")
    ap.add_argument("--mark", default="0x3")
    ap.add_argument("--period", type=float, default=0.03, help="control period [s]")
    ap.add_argument("--min-samples", type=int, default=20, help="samples needed to act in a period")
    ap.add_argument("--target-ms", type=float, default=0.0, help="wanted path2 - path1 delay [ms]")
    ap.add_argument("--p0", type=float, default=0.5, help="initial / base path-2 share")
    ap.add_argument("--kp", type=float, default=0.002, help="share change per ms of error")
    ap.add_argument("--ki", type=float, default=0.002, help="share change per ms*s of integrated error")
    ap.add_argument("--pmin", type=float, default=0.2)
    ap.add_argument("--pmax", type=float, default=0.8)
    ap.add_argument("--n", type=int, default=50, help="pattern length (share resolution 1/N)")
    ap.add_argument("--log", default="ctrl.csv")
    a = ap.parse_args()

    src, dst = ip2int(a.src), ip2int(a.dst)
    socks = {open_sock(a.if1): 1, open_sock(a.if2): 2}
    rules = Rules(a.extdn, a.src, a.dst, a.mark, a.n)
    pair = Pairing()
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))

    p2, integ, resid = a.p0, 0.0, 0.0
    k_now = max(1, min(a.n - 1, round(a.p0 * a.n)))
    rules.write(k_now)
    log = open(a.log, "w")
    log.write("t_s,samples,d_med_ms,e_ms,p2,k,applied\n")
    t0 = time.monotonic()
    next_tick = t0 + a.period
    cmsg_space = socket.CMSG_SPACE(16)
    fds = list(socks) + [rules.fd]
    stats = {"pkts": 0, "updates": 0}

    while not stop:
        timeout = max(0.0, next_tick - time.monotonic())
        try:
            ready, _, _ = select.select(fds, [], [], timeout)
        except InterruptedError:
            continue
        for s in ready:
            if s == rules.fd:
                rules.poll()
                continue
            path = socks[s]
            while True:               # drain the socket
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
                if t is None:
                    t = time.time()
                stats["pkts"] += 1
                pair.add(path, r[0], r[1], t)

        now = time.monotonic()
        if now < next_tick:
            continue
        next_tick += a.period
        if next_tick < now:           # fell behind: skip missed ticks
            next_tick = now + a.period
        pair.evict(time.time())
        n_s = len(pair.samples)
        if n_s < a.min_samples:
            pair.samples.clear()
            continue
        d_ms = statistics.median(pair.samples) * 1000.0
        pair.samples.clear()
        e = d_ms - a.target_ms
        raw = a.p0 - a.kp * e - a.ki * (integ + e * a.period)
        if a.pmin < raw < a.pmax:     # anti-windup: integrate only when not clamped
            integ += e * a.period
        p2 = min(a.pmax, max(a.pmin, a.p0 - a.kp * e - a.ki * integ))
        want = p2 * a.n + resid       # dithering: carry the rounding error to the next period
        k = max(1, min(a.n - 1, int(round(want))))
        applied = 0
        if k != k_now and not rules.pending:
            rules.write(k)
            k_now, applied = k, 1
            stats["updates"] += 1
        resid = max(-1.0, min(1.0, want - k_now))   # error w.r.t. the pattern actually in place
        log.write("%.3f,%d,%.3f,%.3f,%.4f,%d,%d\n" % (now - t0, n_s, d_ms, e, p2, k_now, applied))

    log.close()
    rules.close()
    print("spray_ctrl: %d data packets, %d rule updates, %d iptables errors"
          % (stats["pkts"], stats["updates"], len(rules.errors)), file=sys.stderr)


if __name__ == "__main__":
    main()
