# Experiment scripts

These scripts automate [notes/RACK_and_MPTCP_setup.md](../notes/RACK_and_MPTCP_setup.md) and the measurement runs on the two-gNB rfsim setup ([notes/two_gnb_setup.md](../notes/two_gnb_setup.md)). Run everything with `sudo`.

| Script | Purpose |
|---|---|
| `config.sh` | All addresses, names and defaults (duration, reps, ...). Edit here. |
| `common.sh` | Shared helpers (sourced by the others). |
| `setup_multipath.sh` | Namespaces, GRE tunnels, routing, rp_filter, MPTCP endpoints. |
| `run_single.sh` | Single-path baselines (path 1 / path 2). |
| `run_rack.sh` | One TCP (RACK) connection, round-robin spraying over both paths. |
| `run_mptcp.sh` | MPTCP baseline, one subflow per path. |
| `run_all.sh` | All configurations, interleaved per repetition. |
| `spray_ctrl.py` | Closed-loop spraying controller for `rack_ctrl` (started and stopped by `run_all.sh`). |
| `ran_ctrl.py` | RAN-informed spraying controller for `rack_ran`, fed by the FlexRIC xApp ([flexric/](../flexric/), [notes/flexric_setup.md](../notes/flexric_setup.md)); in observe mode it records the RAN state of the other configurations. |
| `summarize.py` | Tables (CSV + printed) from the result folders. |
| `analyze_pcap.py` | Receiver-side analysis of the `-p` captures: delay difference between paths, reordering lateness, spurious vs real retransmissions, delivery stalls. Standard library only (runs on the Mac). |

## Workflow

For a complete campaign (OOD = 1 and OOD = 0, logs, checks, copying results), follow [notes/experiment_runbook.md](../notes/experiment_runbook.md). The steps below are the short version.

**1. Bring up the core network.** See [core_ran_setup.md](../notes/core_ran_setup.md).

**2. Create the namespaces and the gNB2 alias.** Do this before starting the UEs:
```
sudo ./setup_multipath.sh netns
```

**3. Start gNB1, gNB2, UE1 and UE2.** Start the gNBs as in [two_gnb_setup.md](../notes/two_gnb_setup.md), step 3, then start the UEs. Each UE connects to its gNB's end of the veth pair created by `netns` (`veth-main1` 40.0.1.1, `veth-main2` 40.0.2.1; see `config.sh`):
```
cd /mydata/openairinterface5g/cmake_targets
# UE1 -> gNB1 (106 PRB, 3619.20 MHz, rfsim port 4043)
sudo chrt -f 80 taskset -c 10-12 ip netns exec ue1 env ./ran_build/build/nr-uesoftmodem \
  -O /local/repository/etc/ue.conf -r 106 --numerology 1 --band 78 -C 3619200000 \
  --rfsim --rfsimulator.serveraddr 40.0.1.1 --rfsimulator.serverport 4043

# UE2 -> gNB2 (106 PRB, 3658.08 MHz, rfsim port 4044)
sudo chrt -f 81 taskset -c 13-15 ip netns exec ue2 env ./ran_build/build/nr-uesoftmodem \
  -O /local/repository/etc/ue2.conf -r 106 --numerology 1 --band 78 -C 3658080000 --ssb 516 \
  --rfsim --rfsimulator.serveraddr 40.0.2.1 --rfsimulator.serverport 4044
```
Each UE runs in its own terminal. If you change the veth addresses in `config.sh`, change `serveraddr` here too.

**4. Configure the multipath plumbing, then check it.** Re-run `net` whenever a UE re-attaches with a new IP; the run scripts refuse to start if the tunnels are stale.
```
sudo ./setup_multipath.sh net
sudo ./setup_multipath.sh check
```
`check` pings at full size (1400 B) over path 1 and path 2, and over both MPTCP subflows.

`sudo ./setup_multipath.sh status` must end with `ext-dn gso_max_segs: gre1 1  gre2 1` (per-packet spraying).

**5. Run the experiments.**

Full matrix used for the results sheet (one campaign per path-2 delay; set the delay first, see the runbook, step 6a):
```
D=10; sudo docker exec oai-ext-dn tc qdisc replace dev gre2 root netem delay ${D}ms limit 100000   # D=0: tc qdisc del dev gre2 root
sudo ./run_all.sh -c "path1 path2 rack rack_pin1 rack_ctrl mptcp" -t 60 -n 5 -p
```
Other examples:
```
sudo ./run_all.sh -t 60 -n 5                       # path1, path2, rack, mptcp; 5 interleaved reps
sudo ./run_all.sh -c "rack rack_pin1" -n 5         # ACKs sprayed vs ACKs pinned to path 1
sudo ./run_single.sh path1 -t 60 -n 5              # single configurations
sudo ./run_single.sh path2 -m direct -t 60 -n 5    #   (direct: no GRE, ext-dn -> UE tunnel IP)
sudo ./run_rack.sh -a pin1 -t 60 -n 5
sudo ./run_mptcp.sh -t 60 -n 5
```
- `-p` additionally captures packet headers of the flow at the merge point (`veth-main1/2`), for reordering analysis.
- `-o` sets the seconds of slow start excluded from the throughput (default 2).

**6. Summarize.**
```
python3 summarize.py /mydata/results/<run-folder> [<more folders> ...]
```
Rows are grouped by configuration, ACK mode, `ood`, `t_reordering`, `path2_netem`, `p2` and `gso`, so campaigns with different settings can be given together and stay separate. Packet-capture columns (`pc_*`) are included automatically for `-p` runs (`--no-pcap` skips them). For retransmissions use `retx_segs` (sender kernel counter), not `iperf_retx`: iperf3 reads one socket and counts only about half of MPTCP's retransmissions. Means in `summary_configs.csv` include runs listed under `FAILED`; the results sheet (`fill_matrix.py`, see the runbook step 10) excludes them. `ood` is read from the gNB config files when the run starts: after changing `out_of_order_delivery`, restart the gNBs and re-attach the UEs before running.

For runs with `-p`:
```
python3 analyze_pcap.py /mydata/results/<run-folder> [<more folders> ...]
```
Writes `pcap_reps.csv` / `pcap_configs.csv`; the column meanings are in the script header. About 2 s per repetition. `cap_pct` is the share of packets tcpdump actually captured: below 100 % the `real_loss` column is too high and `spurious` too low, while delays, reordering lateness and stalls are unaffected. tcpdump's own drop counts are in `tcpdump1/2.log`.

## What is recorded per repetition

Results go to `/mydata/results/<YYYYmmdd_HHMMSS>_<tag>/[<config>/]repNN/`.

| File | Content |
|---|---|
| `run.env` | Configuration, ACK mode, PDCP `ood` / `t_reordering` (from the gNB configs; "1/0" if the two differ), `rps` (receive-packet-steering mask on veth-main1, `0` = off; set by `setup_multipath.sh`), rep, duration, UE IPs (machine-readable) |
| `meta.txt` | Full state: kernel, repo commit, gNB PDCP / `min_grant_prb` settings, sender and receiver TCP sysctls (`tcp_recovery`, congestion control, buffers), mangle rules, ip rules, tunnels, MPTCP endpoints |
| `ping_idle.txt` | Idle RTT over the same path before the transfer (50 pings at 0.2 s) |
| `iperf.json` | iperf3 `-R -J --get-server-output` (downlink: ext-dn sends) |
| `before/after.nstat_extdn` | **Sender** TCP counters in ext-dn (retransmissions, DSACK, reordering, timeouts) |
| `before/after.gre_extdn` | Per-path packet counters (ext-dn gre1 / gre2): split ratio |
| `ss_sender.txt` | `ss -tin` of the data socket(s) at the sender every 0.1 s (srtt, cwnd, retrans; MPTCP subflows) |
| `veth-main1/2.pcap` | Only with `-p` |

## Notes

- **TCP counters come from the sender (ext-dn).** The root namespace's `nstat` and the veth counters also include the rfsim sample traffic between UEs and gNBs, so they are not usable.
- **Spraying uses only the 30.30.30.x flow.** MPTCP (40.x) is never marked; its subflows are routed by source address (tables 101/102).
- **Interleaved runs.** `run_all.sh` interleaves configurations, so slow drift on the node (CPU load, rfsim timing) affects all of them equally.

## Per-packet spraying (gso_max_segs)

`setup_multipath.sh net` and every `run_*.sh` set `gso_max_segs` on the ext-dn tunnels gre1/gre2 to
`GSO_MAX_SEGS` (config.sh, default 1). Without it the sender's TCP hands iptables GSO packets of
~1 ms of data (~8 segments), so each spraying decision moved a burst instead of one TCP segment.
The value is recorded as `gso_max_segs` in run.env and shown as the `gso` column of the summaries
(runs without the field: 65535 = kernel default = burst spraying). `burst_segs` in summary_*.csv is
the measured average number of segments per spraying decision (about 1 when per-packet works).
For the old behaviour: `sudo env GSO_MAX_SEGS=65535 ./run_all.sh ...`.

## Closed-loop delay-equalizing spraying (`rack_ctrl`, spray_ctrl.py)

`sudo ./run_all.sh -c "rack rack_ctrl" ...` adds a configuration where the split is adjusted live:
spray_ctrl.py reads the data segments arriving on veth-main1/2 (AF_PACKET, kernel timestamps),
measures how much later path 2 delivers than path 1 (sequence-order neighbours that came over
different paths; receiver clock only), and every 30 ms shifts the deterministic per-packet pattern
(k of N=50 packets to path 2, evenly spaced) towards the path that delivers earlier. That path's gNB
queue grows until queueing + path delay is equal on both paths (target difference 0 ms). PI control,
p2 limited to [0.2, 0.8]; the ext-dn mangle OUTPUT chain is replaced atomically (iptables-restore in
a persistent shell inside the container). `rack_ctrl_pin1` = the same with ACKs on path 1.

- per rep: `ctrl.csv` (t_s, samples, d_med_ms, e_ms, p2, k, applied) and `ctrl.log`
- run.env `p2=ctrl`; summary columns `ctrl_p2_mean`, `ctrl_k_mean`, `ctrl_d_p50_ms`, `ctrl_d_p95_ms`,
  `ctrl_updates` (and a one-line summary under the printed table). If it works, `pc_ddiff_p50_ms`
  of the rack_ctrl rows is near 0 instead of near the added path-2 delay.
- tuning: `CTRL_PERIOD=0.03`, `CTRL_OPTS="--kp 0.002 --ki 0.002 --pmin 0.2 --pmax 0.8 --target-ms 0"`
  (pass with `sudo env CTRL_OPTS=... ./run_all.sh ...`). Larger gains oscillated in simulation.
- limits: reacts no faster than about one one-way delay; it can only build the needed queue while
  the flow keeps the cells busy (otherwise the only lever is overloading the faster path).

## RAN-informed spraying (`rack_ran`, ran_ctrl.py, FlexRIC)

`sudo ./run_all.sh -c "rack rack_ctrl rack_ran" ...` adds a configuration whose split is decided from the
gNBs' own state instead of the receiver's measurement. Both gNBs report MAC and RLC statistics over E2
every 5 ms. The xApp `xapp_mp_ran_stats` (flexric/) forwards them over UDP (127.0.0.1:5590), and
ran_ctrl.py does the rest:
- predicts each path's delay as RLC queue / measured capacity + the netem backhaul delay;
- sets the share to the capacity ratio plus a PI correction of the predicted delay difference;
- writes the same k-of-50 iptables pattern as spray_ctrl.py.

- Setup, build and start order: [notes/flexric_setup.md](../notes/flexric_setup.md).
- `run_all.sh` refuses `rack_ran` without the xApp. While the xApp runs, every other configuration also
  records the RAN state (`ran.csv`, `RAN_OBSERVE` in config.sh).
- Per rep: `ctrl.csv` (rack_ran) / `ran.csv` (others), `ran_ctrl.log`; `run.env` `p2=ran`, `xapp=1`.
  Summary columns `ran_*`; `ran_pred_err_ms` compares the predicted with the measured delay difference.
- Tuning: `sudo env RAN_CTRL_OPTS="--target-ms 2 --kp 0.02" ./run_all.sh ...` (`python3 ran_ctrl.py -h`).
