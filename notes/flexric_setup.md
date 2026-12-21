# FlexRIC: RAN-informed per-packet spraying (xApp + controller)

This guide adds a near-real-time RIC (FlexRIC) to the two-gNB testbed. Both gNBs report their MAC and RLC
state to the RIC every 5 ms; an xApp forwards that state to a controller that sets the per-packet split
between the two paths. Everything else (namespaces, GRE tunnels, spraying, measurements) is unchanged from
[experiment_runbook.md](experiment_runbook.md), which remains the procedure for the campaigns; this file
covers what is new.

Configuration `rack_ran` is the new scheme. It runs next to the existing ones:

| Config | Split decided by | Signal |
|---|---|---|
| `rack` | fixed round-robin | none |
| `rack_ctrl` | `spray_ctrl.py` | delay difference measured **at the receiver** (after packets arrive) |
| `rack_ran` | `ran_ctrl.py` | delay **predicted from the gNBs' state** (RLC queue, served rate), via FlexRIC |

## 1. How it fits together

```mermaid
flowchart LR
    G1["gNB1 (0xe00)<br/>E2 agent"] -- "E2: MAC + RLC stats, every 5 ms" --> RIC[nearRT-RIC]
    G2["gNB2 (0xe01)<br/>E2 agent"] -- "E2" --> RIC
    RIC -- E42 --> X["xApp<br/>xapp_mp_ran_stats"]
    X -- "UDP 127.0.0.1:5590<br/>CSV lines" --> C["ran_ctrl.py<br/>(predict, decide)"]
    C -- "iptables-restore<br/>k of 50 packets to path 2" --> E["ext-dn<br/>(spraying)"]
```

| Piece | File | Role |
|---|---|---|
| E2 agent | built into `nr-softmodem` (`build_oai --build-e2`) | sends the service-model reports of each gNB to the RIC |
| nearRT-RIC | FlexRIC `nearRT-RIC` | relays E2 (gNBs) ↔ E42 (xApps) |
| xApp | [flexric/xapp_mp_ran_stats.c](../flexric/xapp_mp_ran_stats.c) | subscribes to MAC (SM 142) and RLC (SM 143) of every gNB; forwards each report as text over UDP; prints a per-gNB status line every second. Makes no decisions. |
| controller | [scripts/ran_ctrl.py](../scripts/ran_ctrl.py) | turns the reports into a per-path delay prediction, decides the split, writes the ext-dn spraying rules (same actuator as `spray_ctrl.py`) |
| build | [flexric/build_flexric.sh](../flexric/build_flexric.sh) | FlexRIC at the commit OAI expects, plus the xApp |

The policy is kept in Python, outside the xApp, so it can be changed between runs without rebuilding
FlexRIC. The split itself stays at ext-dn: OAI has no NR dual connectivity, so there is no split point
inside the RAN to steer (the same reason the existing schemes spray at ext-dn).

### What the gNBs report (OAI v2.3.0 E2 agent)

| Service model | Fields used | Meaning |
|---|---|---|
| RLC (143), per DRB | `txbuf_occ_bytes` | bytes waiting in the gNB's RLC transmit buffer: **the queue of this path** |
| | `txsdu_bytes` (counter) | bytes passed to MAC → served rate |
| | `txsdu_wt_us`, `txsdu_avg_time_to_tx` | head-of-line wait; 100 ms-windowed sojourn (logged, to check the prediction) |
| | `txpdu_retx_pkts` | RLC AM retransmissions |
| MAC (142), per UE | `dl_mcs1`, `dl_bler`, `wb_cqi`, `dl_harq[]`, `dl_aggr_tbs`, `dl_aggr_prb` | link state (logged) |

The E2SM-KPM and E2SM-RC models that OAI also offers are not used: KPM's `DRB.RlcSduDelayDl` is coarser,
and RC control (as in the AI-RAN lab's slice control) has no action for a traffic split.

### What the controller does (`ran_ctrl.py`)

Every 10 ms, for each path *i*:

- **Queue** *Q_i*: the RLC transmit buffer.
- **Capacity** *C_i*: the served rate, averaged (EWMA, 200 ms) over intervals in which the buffer never ran
  empty. Only then does the served rate measure what the link can carry.
- **Predicted delay** of a packet sent now: *D_i = B_i + Q_i / C_i*.
  - *B_2 − B_1* is the delay difference outside the gNB queues. Default: the netem delay on ext-dn `gre2`
    (the emulated backhaul of path 2). In a real deployment the CU knows its F1/Xn latency.
  - `--calibrate` learns any remaining offset slowly from the receiver measurement.
- **Split**: *p₂ = C₂/(C₁+C₂) − Kp·e − Ki·∫e*, with *e = D₂ − D₁ − target*, clamped to [0.1, 0.9].
  - The first term (capacity feed-forward) keeps both links busy.
  - The PI term builds just enough queue on the faster path to equalize the delays.

Compared with `rack_ctrl`, the error is known every report (no wait for packets to reach the receiver),
and the base share follows the measured capacities instead of a fixed 0.5. At +10 ms, `rack_ctrl` put ~70 %
on path 1 and saturated it (same throughput as RR, SRTT 37 vs 25 ms); a capacity-aware split should avoid
that.

**Checked so far only in a fluid model, not on the testbed:**
- With 60/60 and 60/40 Mb/s links and +10/+20 ms, the delays equalize within ~0.1 s at full combined
  capacity. The share converges to the capacity ratio (0.5, 0.4).
- Gains up to Kp = 0.02, Ki = 0.1 are stable; Kp = 0.05, Ki = 0.3 oscillates. The defaults are 0.01 / 0.05.
- A limit the model shows: equal delays need at least (*B₂ − B₁*) × *C₁* bytes queued on path 1 (75 kB
  at +10 ms, 60 Mb/s). If the TCP window cannot keep that much queued, the delays can only be equalized by
  under-using path 2.

## 2. Build (once per node)

**One command (fresh node):** the deploy script has a role that does 2a and 2b in the right order:
```
bash /local/repository/file_transfer.sh                # PDCP changes into the source tree first (as for "ran")
bash /local/repository/deploy-oai.sh ran_flexric       # instead of "deploy-oai.sh ran"
```
`ran_flexric` = `ran` plus FlexRIC:
1. installs the packages and runs `build_oai -I`;
2. runs `flexric/build_flexric.sh` (2a);
3. builds `build_oai --gNB --nrUE -w SIMU --build-e2 --ninja -C` (2b).

FlexRIC must come before the gNB build: `--build-e2` compiles the E2 agent from the FlexRIC source that
`build_flexric.sh` puts into the OAI tree. Use 2a/2b by hand on a node that already has OAI built, or to
rebuild one part.

### 2a. FlexRIC and the xApp

OAI v2.3.0 pins FlexRIC commit `df754a85` (13 May 2025) as its submodule `openair2/E2AP/flexric`. RIC,
service models and the gNB's E2 agent must come from the same FlexRIC, built with the same E2AP/KPM
versions (both default: E2AP v2, KPM v2.03).

```
cd /local/repository/flexric
./build_flexric.sh
```

What it does:
1. Installs the packages (`libsctp-dev libpcre2-dev cmake ninja-build gcc-12`).
2. Puts FlexRIC at the pinned commit into `/mydata/openairinterface5g/openair2/E2AP/flexric`.
   - It clones it if the folder is empty. `deploy-oai.sh` copies the OAI tree without `.git`, so
     `git submodule update` cannot fill it.
   - It warns if an existing checkout is at another commit.
3. Adds the xApp to FlexRIC's example build.
4. Builds with gcc-12 (FlexRIC does not support gcc-11, the Ubuntu 22.04 default).
5. Installs:
   - the service models to `/usr/local/lib/flexric/` (the gNB's `sm_dir`);
   - the config to `/usr/local/etc/flexric/flexric.conf` (RIC address 127.0.0.1).

Other trees: `OAI_DIR=/path ./build_flexric.sh`. After editing the xApp: `./build_flexric.sh --xapp`.

Check:
```
ls /usr/local/lib/flexric/                          # libmac_sm.so librlc_sm.so libpdcp_sm.so ... 
F=/mydata/openairinterface5g/openair2/E2AP/flexric/build
ls $F/examples/ric/nearRT-RIC $F/examples/xApp/c/monitor/xapp_mp_ran_stats
```

### 2b. The gNB with the E2 agent

Rebuild the same OAI tree as before, with the PDCP changes in place (runbook step 0), adding `--build-e2`:
```
cd /mydata/openairinterface5g/cmake_targets
./build_oai --gNB --nrUE -w SIMU --build-e2 --ninja
```
Keep any other flags you normally use (e.g. `-w USRP` from `deploy-oai.sh`). The UE binary does not
change, but building it again does no harm.

### 2c. gNB configs

[etc/gnb_new.conf](../etc/gnb_new.conf) and [etc/gnb2.conf](../etc/gnb2.conf) now end with
```
e2_agent = {
  near_ric_ip_addr = "127.0.0.1";
  sm_dir = "/usr/local/lib/flexric/";
};
```
A gNB built without `--build-e2` ignores this section. The two gNBs are told apart by `gNB_ID`:
`0xe00` = 3584 = path 1, `0xe01` = 3585 = path 2 (`GNB1_NB_ID` / `GNB2_NB_ID` in `scripts/config.sh`).

## 3. Start order

Same as the runbook, with the RIC before the gNBs and the xApp after the UEs. A `tmux` session (as in the
AI-RAN lab) keeps the windows alive if SSH drops: `tmux new -s mp`, new window `Ctrl-b c`, switch
`Ctrl-b <number>`, detach `Ctrl-b d`, reattach `tmux attach -t mp`.

| # | Window | Command | Check |
|---|---|---|---|
| 1 | main | core network up; `sudo ./setup_multipath.sh netns` (runbook steps 1–2) | |
| 2 | `ric` | `sudo /mydata/openairinterface5g/openair2/E2AP/flexric/build/examples/ric/nearRT-RIC` | prints `Initializing Task Manager`; `sudo ss -lnp -A sctp` shows port 36421 |
| 3 | `gnb1`, `gnb2` | as runbook step 3 (unchanged command lines) | see below |
| 4 | `ue1`, `ue2` | as runbook step 4 | UEs have addresses |
| 5 | main | `sudo ./setup_multipath.sh net` and `check` (runbook step 5) | |
| 6 | `xapp` | see below | one status line per second, both gNBs |

Checks after step 3:
```
grep -E "E2 SETUP|RCconfig_NR_E2agent" /mydata/logs/gnb1_$TAG.log /mydata/logs/gnb2_$TAG.log
```
Both logs must show `After RCconfig_NR_E2agent /usr/local/lib/flexric/ 127.0.0.1`. Both must also show the
E2 setup response from the RIC. The RIC window lists both E2 nodes.

Step 6, the xApp:
```
sudo MP_XAPP_LOG=/mydata/logs/xapp_ran.csv \
  /mydata/openairinterface5g/openair2/E2AP/flexric/build/examples/xApp/c/monitor/xapp_mp_ran_stats \
  |& tee /mydata/logs/xapp.log
```
It lists the connected E2 nodes, which must be two (`gNB ID 3584` and `3585`, with RAN functions
including 142 and 143). Then it prints one line per second:
```
| gNB 3584 rnti 1a2b: MAC  0.0 Mb/s mcs 27 bler 0.000 cqi 15 | RLC q       0 B hol    0.0 ms sojourn    0.0 ms | ind 200/200 | gNB 3585 ...
```
With traffic running (any `run_all.sh` run), MAC Mb/s and the RLC queue become non-zero on the path(s)
carrying it.

**Start the xApp after both gNBs completed E2 setup:** it reads the node list once. If a gNB is restarted
(e.g. the OOD switch, runbook step 7), restart the xApp too.

xApp options (environment variables):

| Variable | Default | |
|---|---|---|
| `MP_XAPP_INTERVAL` | `5_ms` | report period requested from the gNBs: `1_ms`, `2_ms`, `5_ms`, `10_ms` |
| `MP_XAPP_UDP` | `127.0.0.1:5590` | where to send (comma-separated list allowed) |
| `MP_XAPP_LOG` | none | also append every report line to this file (whole session, ~100 kB/s) |
| `MP_XAPP_PRINT_S` | `1` | seconds between status lines, `0` = off |
| `XAPP_DURATION` | `-1` | seconds to run; −1 = until Ctrl-C |

FlexRIC itself also writes every report into an SQLite file `/tmp/xapp_db_*`. This cannot be switched off
at this FlexRIC commit, so delete these files between sessions (`sudo rm -f /tmp/xapp_db_*`).

## 4. Quick test of the controller (no traffic changes)

While a transfer is running (e.g. `sudo ./run_all.sh -c rack -n 1 -t 30` in another window):
```
cd /local/repository/scripts
sudo python3 ran_ctrl.py --mode observe --log /tmp/ran_test.csv      # Ctrl-C after ~10 s
column -s, -t < /tmp/ran_test.csv | cut -c1-250 | tail -5
```
Observe mode never touches the spraying rules. Expected:
- `stale` = 0;
- `age1_ms`/`age2_ms` below ~10;
- `q1_kB`/`q2_kB` and `rate*_mbps` non-zero on the loaded paths;
- `cap*_mbps` near the single-path throughput (~55–60);
- `mcs*` and `bler*` filled.

If it prints `no RLC reports from gNB ...`, see troubleshooting.

## 5. Experiments

`rack_ran` is a configuration of `run_all.sh` like the others. Example: the asymmetric cases with all
spraying schemes (set the path-2 delay first, runbook step 6a):
```
sudo ./run_all.sh -c "path1 path2 rack rack_ctrl rack_ran mptcp" -t 60 -n 5 -p
```
- `run_all.sh` refuses to start `rack_ran` if the xApp is not running.
- **While the xApp runs, every other configuration records the RAN state too.** `ran_ctrl.py` runs in
  observe mode and writes `ran.csv` in that repetition, so RR, `rack_ctrl` and MPTCP runs get MCS, BLER,
  queues and predicted delays. Turn this off with `sudo env RAN_OBSERVE=0 ./run_all.sh ...`.
- Tuning: `sudo env RAN_CTRL_OPTS="--target-ms 2 --kp 0.02" ./run_all.sh -c "rack_ran" ...`. Options
  (`python3 ran_ctrl.py -h`):

  | Option | Default | |
  |---|---|---|
  | `--period` | 0.01 s | control period |
  | `--target-ms` | 0 | wanted D₂ − D₁ |
  | `--kp`, `--ki` | 0.01, 0.05 | per ms of error / per ms·s |
  | `--pmin`, `--pmax` | 0.1, 0.9 | share limits |
  | `--no-ff` | off | base share 0.5 instead of the capacity ratio (to isolate the feed-forward's effect) |
  | `--base-diff-ms` | netem delay of gre2 | delay difference outside the gNB queues |
  | `--calibrate TAU_S` | 0 (off) | learn the base difference from the receiver measurement |
  | `--cap-init-mbps` | 60 | capacity assumed until measured |
  | `--stale-ms` | 100 | hold the split if a gNB report is older |

Per repetition (in addition to the usual files):

| File | Content |
|---|---|
| `ctrl.csv` (`rack_ran`) / `ran.csv` (other configs) | one row per 10 ms: the `spray_ctrl.py` columns (`t_s, samples, d_med_ms, e_ms, p2, k, applied`), then the predicted delay, the base difference, and per path the queue, predicted queueing delay, HOL wait, sojourn, capacity, served rate, MCS, BLER, CQI, RLC retransmissions, report age, `stale` |
| `ran_ctrl.log` | options, warnings, summary line |
| `run.env` | `p2=ran` for `rack_ran`; `xapp=1/0` (was the xApp running) |

`summarize.py` adds the `ran_*` columns: queues, HOL waits, capacities, MCS, BLER, CQI and RLC
retransmissions per path, the predicted delay difference, and `ran_pred_err_ms`. The last is the median
gap between predicted and receiver-measured delay difference (`rack_ran` measures both). It is the first
thing to look at: the controller can only be as good as its prediction. `rack_ran` rows have `p2 = ran`, so
they stay separate from `rack` and `rack_ctrl`. `fill_matrix.py` does not know `rack_ran` yet.

## 6. Assumptions to verify on the testbed

These come from reading OAI and FlexRIC source, not from measurements:

1. **The queue estimate.**
   - Assumption: `txbuf_occ_bytes` is the queue a new packet waits behind.
   - Check: `w*_ms` against `hol*_ms` / `soj*_ms`, and `ran_pred_err_ms`.
   - If RLC AM counts unacknowledged bytes too, the queue is over-estimated.
2. **Capacity on an idle path.** A path whose buffer never fills keeps the initial guess
   (`--cap-init-mbps`). This happens at the start of a run and when the controller starves a path.
3. **Base difference = netem delay.**
   - Assumption: the paths differ only by the netem delay.
   - Check: `pred_d_ms` against `d_med_ms` with empty queues.
   - Any other asymmetry (gNB processing, rfsim timing) shows up as a constant offset; `--calibrate`
     absorbs it.
4. **Report latency.** FlexRIC's example xApp prints the E2 agent → xApp latency (typically well below 1 ms
   on one host). `age*_ms` in the log shows how old the last report was at each decision.
5. **CPU.** The RIC and xApp add load next to rfsim. If the node is tight on cores, pin them with
   `taskset -c <free cores>` and check that single-path throughput is unchanged with and without the xApp.

## 7. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| gNB log has no `RCconfig_NR_E2agent` line | Binary built without `--build-e2` (step 2b), or a different binary is started. |
| gNB: `Please, specify the directory where the SMs are located` | `e2_agent` section missing in that gNB config (step 2c). |
| gNB: cannot load `/usr/local/lib/flexric/lib*_sm.so` | FlexRIC not installed (`build_flexric.sh`), or installed from a different FlexRIC than the E2 agent was built with: rebuild both from the same tree. |
| RIC shows only one E2 node | The other gNB has no E2 agent / no `e2_agent` section, or started before the RIC: restart that gNB (and the UE on it). |
| xApp: `connected E2 nodes: 1` | Start the xApp only after both gNBs completed E2 setup. |
| xApp: `no MAC service model (142) offered` | Service models missing in `sm_dir`, or the node is a CU (not our setup). |
| xApp status shows `ind 0/0` for a gNB | Subscription accepted but no report. The OAI agent sends MAC/RLC reports only while a UE is connected (RLC: with a DRB / PDU session). Check that UE. |
| `ran_ctrl.py`: `no RLC reports from gNB 3584/3585` | xApp not running, wrong UDP port (`MP_XAPP_UDP` vs `XAPP_UDP_PORT`), or other gNB IDs (`seen: [...]` in the message): fix `GNB1_NB_ID`/`GNB2_NB_ID`. |
| `ran_ctrl.py`: `Address already in use` | A `ran_ctrl.py` from an interrupted run still holds port 5590: `sudo pkill -f ran_ctrl.py`. |
| `run_all.sh`: `rack_ran needs the FlexRIC xApp ... running` | Start it (section 3, step 6). |
| FlexRIC build: `gcc-11 is not supported` / odd compile errors | Use gcc-12 (`CC_FLEXRIC=gcc-12`, default of the script). |
| `/tmp` fills up | `/tmp/xapp_db_*` (FlexRIC's own log of every report): delete between sessions. |

## 8. Relation to the AI-RAN lab (`ai-ran-lab`)

Taken over:
- the build pattern: FlexRIC from source with gcc-12 and `XAPP_MULTILANGUAGE=OFF`, the xApp added to
  FlexRIC's example tree;
- one E2 agent per gNB talking to a local nearRT-RIC (127.0.0.1:36421);
- the `e2_agent` config section;
- the start order RIC → gNB → UE → xApp;
- `tmux` for the long-running processes.

Different here:

| AI-RAN lab | This project |
|---|---|
| OAI commit `50d33e69` + FlexRIC `7c57a6fb` + their patches | OAI v2.3.0 (our PDCP changes) + the FlexRIC it pins (`df754a85`). Their OAI patch fixes RC slice control, and their two FlexRIC patches fix a control-request/ACK race. This xApp sends no control requests (REPORT subscriptions only), so none of the three is needed. |
| asn1c downgrade, telnet module | Not needed (v2.3.0; no UE release). |
| One gNB, two slices; RC control of PRB quotas | Two gNBs = two paths; MAC/RLC monitoring; the action is the traffic split at ext-dn. |
| Decision inside the xApp (C) | xApp forwards reports; decision in `ran_ctrl.py`. |
| Captures of E2/E42 with the `flexric.lua` tshark plugin | Not part of the procedure. The plugin from the lab (`ai-ran-lab/etc/flexric.lua`) works here too: `sudo tcpdump -i lo -w e2.pcap 'sctp port 36421 or sctp port 36422'`. |
