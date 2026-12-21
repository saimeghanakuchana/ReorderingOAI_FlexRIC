# Experiment runbook: per-packet spraying campaigns (OOD = 1 / 0, path-2 delay 0 / 5 / 10 / 20 ms)

This is the step-by-step procedure for the full measurement matrix on the two-gNB rfsim setup. It produces the
data behind `results_matrix.xlsx` and the poster figures.

**Configurations** (all interleaved within each repetition):

| Config | What |
|---|---|
| `path1`, `path2` | single path (baselines; RTT and capacity of each link) |
| `rack` | one TCP (RACK) connection, round-robin per-packet spraying, ACKs sprayed |
| `rack_pin1` | the same, ACKs pinned to path 1 |
| `rack_ctrl` | one TCP (RACK) connection, **closed-loop** spraying (`spray_ctrl.py` equalizes the delay of the two paths) |
| `rack_ran` | one TCP (RACK) connection, **RAN-informed** spraying: `ran_ctrl.py` predicts each path's delay from the gNBs' RLC/MAC state, reported over E2 to FlexRIC (needs the RIC and the xApp: [flexric_setup.md](flexric_setup.md)) |
| `mptcp` | MPTCP, one subflow per path |

**Cases** (rows of the results sheet):

| Case | Channel | Path 2 extra delay (netem on ext-dn `gre2`) | Result folder name |
|---|---|---|---|
| 1 | good | 0 ms (symmetric) | `case1_ood<X>_0msdelay` |
| 2 | bad (AWGN) | – | not scripted yet |
| 3 | good | +5 ms | `case3_ood<X>_5msdelay` |
| 4 | good | +10 ms | `case4_ood<X>_10msdelay` |
| 5 | good | +20 ms | `case5_ood<X>_20msdelay` |

Each case is run with PDCP `outOfOrderDelivery = 1` and then `= 0`. Per-packet spraying (`gso_max_segs 1`) is
on in every run.

**With FlexRIC** (`rack_ran`): build once as in [flexric_setup.md](flexric_setup.md) section 2, start the
nearRT-RIC before step 3 and the xApp after step 5 (section 3 there). While the xApp runs, every other
configuration also records the RAN state (`ran.csv`).

**Starting point:** the OAI core network is running ([core_ran_setup.md](core_ran_setup.md)) and the OAI RAN is built.
Background on the setup: [two_gnb_setup.md](two_gnb_setup.md). Manual commands behind the scripts:
[RACK_and_MPTCP_setup.md](RACK_and_MPTCP_setup.md). Script details: [scripts/README.md](../scripts/README.md).

| Step | What | Time |
|---|---|---|
| 0 | Copy updated files to POWDER, check configs | 5 min |
| 1 | Once per core deployment: AMF address, gNB2 address, tools | 5 min |
| 2 | Namespaces, veth pairs, gNB2 address | 1 min |
| 3–5 | Start gNBs and UEs, set up and check the paths (incl. per-packet spraying) | 10 min |
| 6 | OOD = 1: one campaign per delay (0, 5, 10, 20 ms) | 4 × ~40 min |
| 7 | Switch to OOD = 0 (restart gNBs and UEs) | 10 min |
| 8 | OOD = 0: one campaign per delay | 4 × ~40 min |
| 9 | Summarize on POWDER, copy the CSVs to the Mac | 10 min |
| 10 | Fill the results sheet, make the figures (Mac) | 5 min |

The delay is changed **without** restarting anything (step 6a). Only the OOD switch needs a restart, so all four
delays are run for one OOD value before switching.

---

## Step 0: Files and configs

Copy the current versions of these files from this repo to POWDER (`/local/repository/...`):

| File | Why it matters |
|---|---|
| `scripts/setup_multipath.sh` | creates the ext-dn tunnels with `gso_max_segs 1` (fixes `cannot create ext-dn gre1 with gso_max_segs 1`); `status` shows gre1 and gre2 |
| `scripts/common.sh` | records `gso_max_segs` of both tunnels and `path2_netem` in `run.env`; starts/stops the controller |
| `scripts/spray_ctrl.py` | closed-loop controller (`rack_ctrl`) |
| `scripts/run_all.sh` | knows the `rack_ctrl` / `rack_ctrl_pin1` configurations |
| `scripts/summarize.py`, `scripts/analyze_pcap.py`, `scripts/config.sh` | summary columns (`retx_segs`, `gso`, `path2_netem`, `ctrl_*`, `pc_*`) |
| `etc/gnb_new.conf`, `etc/gnb2.conf` | gNB configs (now with the `e2_agent` section; ignored by a gNB built without `--build-e2`) |
| `scripts/ran_ctrl.py`, `flexric/xapp_mp_ran_stats.c`, `flexric/build_flexric.sh` | FlexRIC: RAN-informed controller, xApp, build script ([flexric_setup.md](flexric_setup.md)) |

Then:
```
cd /local/repository/scripts && chmod +x *.sh
bash -n setup_multipath.sh common.sh run_all.sh && python3 -m py_compile spray_ctrl.py summarize.py && echo syntax OK
grep -nE "min_grant_prb|out_of_order_delivery|t_reordering" ../etc/gnb_new.conf ../etc/gnb2.conf
```

Both config files must show:
- `min_grant_prb = 20`
- `out_of_order_delivery = 1` (the OOD = 1 campaigns come first)
- `t_reordering = "ms100"` (OAI's default; the same value for all campaigns. Why 100 ms: see the end of step 8.)

If a POWDER copy still has another `t_reordering` value, set it in both files:
```
sudo sed -i 's/t_reordering  = "ms[0-9]*";/t_reordering  = "ms100";/' ../etc/gnb_new.conf ../etc/gnb2.conf
```

**The PDCP changes must be in the binary you run.** `file_transfer.sh` copies them into
`/local/repository/openairinterface5g`, while the commands below run the binaries from
`/mydata/openairinterface5g`. If these are different source trees, run `file_transfer.sh` against the tree you
build, then rebuild. The log check in step 3 confirms it either way.

## Step 1: Once per core-network deployment

Repeat this step whenever the core network is redeployed (`docker compose down/up`).

```
# 1a. AMF address: must match amf_ip_address in both gNB configs
sudo docker inspect oai-amf | grep '"IPAddress"'
grep -n -A1 "amf_ip_address" /local/repository/etc/gnb_new.conf /local/repository/etc/gnb2.conf

# 1b. gNB2's N2/N3 address 192.168.70.190 must not be used by a container
sudo docker network inspect demo-oai-public-net | grep IPv4Address

# 1c. Tools: mptcpize on the host; iperf3, nstat, tc, iptables-restore, mptcpize in ext-dn
#     (the ext-dn install is lost on every redeploy)
which mptcpize || sudo apt install -y mptcpd
sudo docker exec oai-ext-dn sh -c 'command -v mptcpize && command -v iperf3 && command -v nstat && command -v tc && command -v iptables-restore' \
  || sudo docker exec oai-ext-dn sh -c 'apt update && apt install -y iproute2 iperf3 mptcpd iptables'
```

If 192.168.70.190 is taken, pick a free address in the /26. Change it in `gnb2.conf` (both
`GNB_IPV4_ADDRESS_*` lines) and `GNB2_ALIAS` in `scripts/config.sh`.

## Step 2: Namespaces, veth pairs, gNB2 address

```
cd /local/repository/scripts
sudo ./setup_multipath.sh netns
mkdir -p /mydata/logs
df -h /mydata          # captures (-p) take about 2.5 GB per campaign, ~20 GB for all eight
```

This creates:
- the namespaces `ue1` and `ue2`;
- the veth pairs `veth-main1` 40.0.1.1 ↔ `veth-ue1` 40.0.1.2, and `veth-main2` 40.0.2.1 ↔ `veth-ue2` 40.0.2.2;
- the alias 192.168.70.190 on `demo-oai`;
- RPS (receive packet steering) on the veths. `net` (step 5) sets it again, then also on the UE tun devices.

  Without RPS the host itself reordered packets: OAI writes from several threads, and a veth processes each
  packet on the sending CPU. Each run records the mask in `run.env` (`rps=`, `0` = off). Set the mask with
  `RPS_CPUS=<hex>`, or turn it off with `RPS_CPUS=0`.

The namespaces persist until reboot. The alias also disappears when the docker network is recreated; then run
`netns` again.

## Step 3: Start the two gNBs

Use one terminal per gNB. Each console log goes to its own file. Set the label once per terminal: `ood1` for
steps 3–6, `ood0` after the switch in step 7.

```
cd /mydata/openairinterface5g/cmake_targets
TAG=ood1

# terminal 1: gNB1 (path 1)
sudo chrt -f 90 taskset -c 2-5 ./ran_build/build/nr-softmodem -O /local/repository/etc/gnb_new.conf --sa --rfsim \
  2>&1 | tee /mydata/logs/gnb1_$TAG.log

# terminal 2: gNB2 (path 2)
sudo chrt -f 90 taskset -c 6-9 ./ran_build/build/nr-softmodem -O /local/repository/etc/gnb2.conf --sa --rfsim \
  2>&1 | tee /mydata/logs/gnb2_$TAG.log
```

Checks:
```
sudo docker logs oai-amf 2>&1 | tail -30                                    # two gNBs connected; gNB2 = gNB-path2
grep -i "out_of_order_delivery" /mydata/logs/gnb*_$TAG.log
```

- **AMF:** both gNBs must appear as connected.
- **PDCP setting:** the `grep` must show the configured value in both logs. If it finds nothing, the running
  binary does not contain the PDCP changes (see step 0).
- **Core lists:** adjust them to the node. The gNB and UE processes should not share cores.

## Step 4: Start the two UEs

Use one terminal per UE. Each UE connects to its own gNB's end of the veth pair.

```
cd /mydata/openairinterface5g/cmake_targets
TAG=ood1

# terminal 3: UE1 -> gNB1 (106 PRB, 3619.20 MHz, rfsim port 4043)
sudo chrt -f 80 taskset -c 10-12 ip netns exec ue1 env ./ran_build/build/nr-uesoftmodem \
  -O /local/repository/etc/ue.conf -r 106 --numerology 1 --band 78 -C 3619200000 \
  --rfsim --rfsimulator.serveraddr 40.0.1.1 --rfsimulator.serverport 4043 \
  2>&1 | tee /mydata/logs/ue1_$TAG.log

# terminal 4: UE2 -> gNB2 (106 PRB, 3658.08 MHz, rfsim port 4044)
sudo chrt -f 81 taskset -c 13-15 ip netns exec ue2 env ./ran_build/build/nr-uesoftmodem \
  -O /local/repository/etc/ue2.conf -r 106 --numerology 1 --band 78 -C 3658080000 --ssb 516 \
  --rfsim --rfsimulator.serveraddr 40.0.2.1 --rfsimulator.serverport 4044 \
  2>&1 | tee /mydata/logs/ue2_$TAG.log
```

Checks:
```
sudo ip netns exec ue1 ip -o -4 addr show dev oaitun_ue1      # UE1 has an address
sudo ip netns exec ue2 ip -o -4 addr show dev oaitun_ue1      # UE2 has an address
grep -i "outOfOrderDelivery" /mydata/logs/ue1_$TAG.log /mydata/logs/ue2_$TAG.log
```

In the UE logs, `add_drb: drb->outOfOrderDelivery ptr = ...` must be:
- a **non-NULL** pointer for OOD = 1;
- **NULL** for OOD = 0.

## Step 5: GRE tunnels, routing, per-packet spraying, check

Wait about **one minute** after both UEs attach. Right after bring-up, a path can drop traffic for a short time.

```
cd /local/repository/scripts
sudo ./setup_multipath.sh net
sudo ./setup_multipath.sh status | tail -2
sudo ./setup_multipath.sh check
```

- **`status`** must end with `ext-dn gso_max_segs: gre1 1  gre2 1  (1 = per-packet spraying)`. If either shows
  65535 or `?`, run `net` again; if it stays, see troubleshooting.
- **`check`** pings path 1 and path 2 at full size (1372 B, DF) and both MPTCP subflows. **Repeat it until all
  four reply** with 0 % loss and about 20 ms RTT.

If one path keeps failing:
- Check that UE's and its gNB's console for `UL failure`, random access, or re-attach messages.
- If the UE re-attached, it has a new IP: run `net` again.

## Step 6: OOD = 1 campaigns (one per delay)

### 6a. Set the delay of path 2

The extra delay is a netem qdisc on the **downlink of path 2 only** (ext-dn `gre2`; no jitter, ACKs not
delayed). Set it for the case being run, and check it:

```
D=0     # 0, 5, 10, 20  (case 1, 3, 4, 5)

if [ "$D" = 0 ]; then sudo docker exec oai-ext-dn tc qdisc del dev gre2 root 2>/dev/null; \
else sudo docker exec oai-ext-dn tc qdisc replace dev gre2 root netem delay ${D}ms limit 100000; fi
sudo docker exec oai-ext-dn tc qdisc show dev gre2      # 0 ms: no netem line; else "netem ... delay ${D}ms"
```

`limit 100000` keeps netem itself from dropping packets (its default queue of 1000 packets is too short at
~100 Mb/s plus 20 ms).

**Re-check after every `setup_multipath.sh net`.** If `net` has to re-create a tunnel (only when
`gso_max_segs` cannot be changed on the live device), the qdisc on it is gone. `run.env` records it as
`path2_netem` (e.g. `delay10ms`; `none` = no delay).

### 6b. Run the campaign

All six configurations, five interleaved repetitions, with packet captures:

```
sudo ./run_all.sh -c "path1 path2 rack rack_pin1 rack_ctrl mptcp" -t 60 -n 5 -p
```
With FlexRIC, add `rack_ran` to the list (the xApp must be running).

- **Duration:** 30 runs of about 80 s each, so about **40 min** per delay.
- **Output:** `/mydata/results/<date>_<time>_all/<config>/repNN/`. The summary table is printed at the end and
  written to `summary_reps.csv` / `summary_configs.csv` in that folder.
- **Live output:** throughput and retransmissions after each run; for `rack_ctrl` also the controller's last
  line (path-2 share and measured delay difference). If a run prints an iperf3 error or 0 Mb/s, check the
  paths (step 5) after the campaign. `summarize.py` lists such runs under `FAILED`; `fill_matrix.py` leaves
  them out.

Check the first repetition before leaving it running (in a second terminal):
```
R=$(ls -d /mydata/results/*_all | tail -1)
grep -E "^(ood|gso_max_segs|path2_netem|t_reordering)=" $R/path1/rep01/run.env
#   ood=1   gso_max_segs=1   path2_netem=<none | delayDms>   t_reordering=ms100
```

**Write down the folder together with the case** (used in step 9):
```
echo "case<N> ood1 ${D}ms $R" >> /mydata/results/CAMPAIGNS.txt
```

Then go back to 6a with the next delay (0 → 5 → 10 → 20). No restart is needed between delays.

### What to expect (sanity check, from the Dec 2026 campaigns; OOD = 1 … OOD = 0)

| | 0 ms | +5 ms | +10 ms | +20 ms |
|---|---|---|---|---|
| MPTCP (Mb/s) | ~93–102 | ~97–104 | ~95–104 | ~93–99 |
| RACK RR | ~97–103 | ~87–90 | ~87–90 | ~26–35 (RACK's window is exceeded) |
| RACK closed loop | ~96–108 | ~90–93 | ~87–89 | ~52–57 (unstable) |
| closed loop path-2 share (`ctrl_p2_mean`) | ~0.5 | ~0.4 | ~0.3 | ~0.23 (near `pmin` 0.2) |

Single path: ~55–60 Mb/s each. Values far outside these ranges, or `pc_ddiff_p50_ms` of the `rack` rows far
from the configured delay, point to a setup problem (missing netem, `gso` ≠ 1, a UE re-attach), not to the
scheme.

## Step 7: Switch to OOD = 0

1. Stop the processes with Ctrl-C: **UEs first**, then both gNBs.
2. Change the setting in **both** configs:
   ```
   sudo sed -i 's/out_of_order_delivery = 1;/out_of_order_delivery = 0;/' \
     /local/repository/etc/gnb_new.conf /local/repository/etc/gnb2.conf
   grep -n "out_of_order_delivery" /local/repository/etc/gnb_new.conf /local/repository/etc/gnb2.conf   # both 0
   ```
3. Repeat **step 3** and **step 4** with `TAG=ood0`.
   - The gNB logs must show `out_of_order_delivery = 0`.
   - The UE logs must show a NULL `outOfOrderDelivery` pointer.
   - Do not repeat step 2: the namespaces are still there.
4. Repeat **step 5**. The UEs usually get new IPs, so `net` must run again before `check`. Confirm
   `gso_max_segs: gre1 1  gre2 1` in `status`.
5. With FlexRIC: restart the xApp after the gNBs (it reads the list of E2 nodes once). The RIC can keep
   running.

The OOD value is signalled to the UE at bearer setup. **Both gNBs and both UEs must restart.** Restarting only
the gNBs leaves the UEs on the old setting. (One Dec 2026 "OOD = 0" folder was in fact recorded with `ood=1`:
always check `run.env`.)

## Step 8: OOD = 0 campaigns (one per delay)

Same as step 6: for each `D` in 0, 5, 10, 20, set the delay (6a), then run (6b). The `run.env` check must now
show **`ood=0`**. Record each folder as `case<N> ood0 ${D}ms ...` in `CAMPAIGNS.txt`.

What to watch for:
- **Stalls.** With OOD = 0, a missing PDCP sequence number holds back all later packets on that path until
  `t_reordering` (100 ms) expires.
- **Where they show up:** RTO counts (`timeouts`), SRTT p95/max in the summary, and `pc_stalls` from the captures.

### Optional: `t_reordering` sensitivity (OOD = 0)

**Why 100 ms for the main campaigns:**
- It is OAI's default (`NR_PDCP_DRB_GLOBALPARAMS_DESC` in `gnb_paramdef.h`), so it is not a value picked to
  make OOD = 0 look bad.
- It is above the time RLC AM needs to repair a gap. With OAI's DRB defaults (`t_reassembly` 15 ms,
  `t_status_prohibit` 15 ms, `t_poll_retransmit` 45 ms) plus HARQ retransmissions and the 5 ms TDD period, one
  ARQ round takes about 30–40 ms.

To measure the effect of the value, run 50 ms and 200 ms on a reduced set:
1. Set `t_reordering = "ms50";` (later `"ms200";`) in both configs.
2. Restart as in step 7, using `TAG=ood0_t50` (`ood0_t200`).
3. Run `sudo ./run_all.sh -c "path1 rack rack_ctrl mptcp" -t 60 -n 3 -p`.

`run.env` records the timer value, so `summarize.py` keeps these runs in separate rows.

## Step 9: Summarize on POWDER and copy to the Mac

`run_all.sh` already wrote `summary_reps.csv` / `summary_configs.csv` into each campaign folder. To redo it
(for example after an interrupted run):
```
cd /local/repository/scripts
python3 summarize.py /mydata/results/<campaign folder>
```
Give **one campaign folder per call**, so that each case gets its own CSVs (they are written into the first
folder given). Rows are kept apart by `ood`, `path2_netem`, `gso` and `p2`, so a mix-up shows as extra rows.

**Which columns to use:**

| Quantity | Column | Note |
|---|---|---|
| Throughput | `thr_rx_mbps` | receiver side, slow start (`-o 2`) excluded |
| Retransmissions | **`retx_segs`** (kernel `TcpRetransSegs` at the sender) | **not `iperf_retx`**: iperf3 reads only one socket, so for MPTCP it counts about half. For single-path TCP both agree. |
| Sender RTT under load | `srtt_mean_ms`, `srtt_p95_ms` | `ping_avg_ms` is an idle ping before the run, not latency under load |
| Delay difference of the paths | `pc_ddiff_p50_ms` (captures), `ctrl_d_p50_ms` (controller) | closed loop: should be near the target (0 ms) |
| Controller | `ctrl_p2_mean`, `ctrl_updates` | `rack_ctrl` rows only |

Note: the means in `summary_configs.csv` still include runs listed under `FAILED` (iperf error with partial
data). `fill_matrix.py` (step 10) recomputes the means from `summary_reps.csv` without them.

Optional, also save how often a UE hit UL failure during the campaigns:
```
grep -c "Detected UL Failure" /mydata/logs/gnb*.log
```

**Copy to the Mac.** Make a new dated folder with the same layout as
`results/dec13_2026/results_perpacketspraying/`, and put each campaign's two CSVs into its case folder:

```
# on the Mac
NEW=~/Desktop/reordering_work/results/<date>/results_perpacketspraying
OLD=~/Desktop/reordering_work/results/dec13_2026/results_perpacketspraying
mkdir -p $NEW/figures
cp $OLD/fill_matrix.py $OLD/results_matrix.xlsx $NEW/
cp $OLD/figures/plot_result*.py $NEW/figures/
scp <user>@<powder-node>:/mydata/results/CAMPAIGNS.txt $NEW/

# one block per line of CAMPAIGNS.txt, e.g. "case4 ood1 10ms /mydata/results/20261222_101500_all":
mkdir -p $NEW/case4_ood1_10msdelay
scp "<user>@<powder-node>:/mydata/results/20261222_101500_all/summary_*.csv" $NEW/case4_ood1_10msdelay/
```

Folder names must be exactly `case1_ood1_0msdelay`, `case1_ood0_0msdelay`, `case3_ood1_5msdelay`,
`case3_ood0_5msdelay`, `case4_ood1_10msdelay`, `case4_ood0_10msdelay`, `case5_ood1_20msdelay`,
`case5_ood0_20msdelay` (this is what `fill_matrix.py` looks for).

- **Pooling:** `fill_matrix.py` reads **every** `summary_reps*.csv` in a case folder. To add a second campaign
  of the same case, save it as `summary_reps2.csv` (it is pooled with the first). To replace a campaign,
  remove the old file.
- **Raw data** (pcaps, `ss` logs, `ctrl.csv`) are large; copy them only if needed:
  `rsync -avz <user>@<powder-node>:/mydata/results/<campaign folder> ~/Desktop/reordering_work/results/<date>/raw/`

## Step 10: Results sheet and figures (Mac)

```
cd ~/Desktop/reordering_work/results/<date>/results_perpacketspraying
cp results_matrix.xlsx results_matrix_previous.xlsx      # the script overwrites the sheet in place
python3 fill_matrix.py .
```

The script prints, per case and OOD value, the number of rows and the `path2_netem` values it found. **Check
that the delay matches the folder name** (`none` for 0 ms, `delay5ms` for 5 ms, ...), and that no rows were
ignored for a wrong `ood`. It then fills the `Results` sheet:
- throughput, retransmissions (`retx_segs`) and single-path RTT for each case and OOD value;
- std, n, per-run values and source folders in the cell comments;
- cells of cases without data are cleared.

Figures (need `matplotlib` and `openpyxl`):
```
cd figures
python3 plot_result2.py      # asymmetric links: throughput and retransmissions vs delay; reads ../results_matrix.xlsx
python3 plot_result1.py      # symmetric links (case 1); reads the case-1 CSVs directly
```
`plot_result1.py` reads `case1_ood1_0msdelay/summary_reps.csv` and `case1_ood0_0msdelay/summary_reps_new.csv`
(lines 13–14). For a new campaign folder, change the second file name to `summary_reps.csv`.

---

## Recommended reruns (to strengthen the current results)

Each needs only a few configurations. Run them in the setup of the matching OOD value, with the delay set as in
6a. `CTRL_OPTS` passes options to `spray_ctrl.py`.

| What | Why | Command |
|---|---|---|
| Case 1, OOD = 1, closed loop, n = 5 | the current bar is a single run | `D=0`; `sudo ./run_all.sh -c "rack_ctrl mptcp" -t 60 -n 5 -p` |
| Case 4 (+10 ms), closed loop with a delay target | with target 0 ms the controller puts ~70 % on path 1 and saturates it: no throughput gain over RR, higher SRTT. A target of a few ms (still within RACK's window) should keep both links busy. | `D=10`; `sudo env CTRL_OPTS="--target-ms 4" ./run_all.sh -c "rack rack_ctrl mptcp" -t 60 -n 5 -p` |
| Case 5 (+20 ms), wider share range | the controller sits near `pmin` 0.2 and the result is bimodal | `D=20`; `sudo env CTRL_OPTS="--pmin 0.05" ./run_all.sh -c "rack rack_ctrl mptcp" -t 60 -n 5 -p` |

Keep runs with changed `CTRL_OPTS` in their own folder on the Mac (e.g. `case4_ood1_10msdelay_target4`), not in
the main case folder: `fill_matrix.py` would pool them with the target-0 runs. `ctrl.log` in each repetition
records the options used.

## Afterwards: restore the defaults

```
sudo docker exec oai-ext-dn tc qdisc del dev gre2 root 2>/dev/null       # remove the path-2 delay
sudo sed -i 's/out_of_order_delivery = 0;/out_of_order_delivery = 1;/' \
  /local/repository/etc/gnb_new.conf /local/repository/etc/gnb2.conf
```
Also restore `t_reordering = "ms100";` if you ran the sensitivity runs. Then restart the gNBs and UEs.

---

## Quick troubleshooting

| Symptom | Cause / fix |
|---|---|
| `net`: `ERROR: cannot create ext-dn gre1 with gso_max_segs 1` | Old `setup_multipath.sh` (it put `gso_max_segs` after `type gre`). Copy the current one (step 0). |
| `status`: `gso_max_segs: gre1 65535 ...` or `?` | Run `sudo ./setup_multipath.sh net`. Runs made like this spray ~8-segment bursts, not packets (`gso` column ≠ 1 in the summary). |
| `run.env`: `path2_netem=none` although a delay was set | `net` re-created the tunnel and the qdisc went with it. Set the delay again (6a) and rerun that campaign. |
| `run.env`: `ood=1` in an OOD = 0 campaign | The gNBs/UEs were not restarted after the config change, or the binary lacks the PDCP patch (step 3 check). |
| `run.env`: `ood=1/0` | The two gNB configs differ: fix them and restart. |
| `spray_ctrl.py did not start (see .../ctrl.log)` | Read `ctrl.log`. Usual causes: old `common.sh`/`spray_ctrl.py` on POWDER, or `iptables-restore` missing in ext-dn (step 1c). |
| `rack_ctrl` row: `ctrl_updates` ≈ 0 | The controller got too few samples per period (`--min-samples`), or the flow did not start; check `ctrl.csv`. |
| UE exits: `option serveraddr requires an argument` | The address after `--rfsimulator.serveraddr` is empty. Use the literal 40.0.1.1 / 40.0.2.1 as above. |
| gNB2: `GTPU bind: Cannot assign requested address`, `sctp_bindx ... Cannot assign` | The 192.168.70.190 alias is missing. Run `sudo ./setup_multipath.sh netns` and restart gNB2. |
| gNB2: `could not open a socket` / RF device fails | Port 4044 is not in use. `serverport` in `gnb2.conf` must be an integer, without quotes. |
| UE2 does not find the cell | Check `-r 106 -C 3658080000 --ssb 516 --rfsimulator.serverport 4044` against the `Command line parameters for OAI UE` line in gNB2's log. |
| `check`: one path 100 % loss right after bring-up | Wait a minute and repeat. If it persists, check the logs for `UL failure` or re-attach, then run `net` again. |
| GRE ping RTT 200–400 ms | `min_grant_prb = 20` is missing in the gNB config. |
| `run_all.sh`: `mptcpize not found` | Step 1c. |
| `run_*.sh`: `gre1 ... is stale or missing` | A UE re-attached with a new IP: run `sudo ./setup_multipath.sh net`, then re-check the delay (6a). |
| `fill_matrix.py`: `note: ... rows with ood != X ignored` | A CSV with the wrong OOD value is in that case folder. Move it to the right folder. |
