#!/usr/bin/env bash
# config.sh -- testbed parameters shared by all scripts in this folder.
# Edit here, not in the individual scripts.

# ---- containers / namespaces -------------------------------------------------
EXTDN=oai-ext-dn               # external data network container (traffic server)
NS1=ue1                        # namespace of UE1 (path 1)
NS2=ue2                        # namespace of UE2 (path 2)
UE_TUN_DEV=oaitun_ue1          # tun device of the OAI UE (same name in both namespaces)

# veth pairs between the root namespace and the UE namespaces (rfsim + traffic)
VETH_MAIN1=veth-main1; VETH_UE1=veth-ue1; VETH_MAIN1_IP=40.0.1.1; VETH_UE1_IP=40.0.1.2
VETH_MAIN2=veth-main2; VETH_UE2=veth-ue2; VETH_MAIN2_IP=40.0.2.1; VETH_UE2_IP=40.0.2.2
VETH_PREFIX=30

# ---- traffic endpoints -------------------------------------------------------
CLI_IP=30.30.30.1              # TCP (RACK) client, root namespace (lo)
SRV_IP=30.30.30.2              # TCP (RACK) server, ext-dn (lo)
MP_SRV_IP=40.1.0.2             # MPTCP server, ext-dn (lo); MPTCP client uses VETH_MAIN1_IP/VETH_MAIN2_IP
IPERF_PORT=5201

# ---- GRE / spraying ----------------------------------------------------------
GRE_MTU=1400
MARK=0x3                       # fwmark that selects path 2
# Max TCP segments per GSO packet on the ext-dn tunnels gre1/gre2. The sender's TCP hands the IP
# layer GSO packets of ~1 ms of data (~8 segments at 100 Mb/s), and iptables marks (= sprays) whole
# GSO packets. 1 = one TCP segment (= one IP packet = one PDCP SDU) per spraying decision, i.e.
# per-packet spraying. 65535 = kernel default (spraying in ~1 ms bursts, as in runs before 2026-12-12).
GSO_MAX_SEGS=${GSO_MAX_SEGS:-1}
EXTDN_TABLE=200                # ext-dn: marked packets -> gre2
ROOT_TABLE=100                 # root:   marked packets -> veth-main2 (UE2)
ROOT_TABLE_MP1=101             # root:   MPTCP subflow 1 (from VETH_MAIN1_IP)
ROOT_TABLE_MP2=102             # root:   MPTCP subflow 2 (from VETH_MAIN2_IP)

# ---- core network / gNB2 -----------------------------------------------------
CN_BRIDGE=demo-oai             # host bridge of the docker network demo-oai-public-net
GNB2_ALIAS=192.168.70.190/26   # N2/N3 address of gNB2 (see notes/two_gnb_setup.md)
GNB_CONFS="/local/repository/etc/gnb_new.conf /local/repository/etc/gnb2.conf"
REPO_DIR=/local/repository

# ---- experiment defaults (override with command-line options) ----------------
RESULTS_DIR=/mydata/results
DURATION=60                    # iperf3 duration [s]
REPS=5                         # repetitions per configuration
OMIT=2                         # iperf3 -O: seconds of slow start excluded from the summary
PING_COUNT=50                  # idle-RTT pings before each run
PING_INTERVAL=0.2              # [s]
SS_INTERVAL=0.1                # ss -ti sampling period at the sender [s]
PAUSE=5                        # pause between runs [s]

# ---- FlexRIC: RAN-informed spraying (notes/flexric_setup.md) ------------------
XAPP_BIN=xapp_mp_ran_stats     # the xApp (process name, for pgrep -f)
XAPP_UDP_PORT=5590             # the xApp sends its reports here (MP_XAPP_UDP); ran_ctrl.py listens
GNB1_NB_ID=3584                # gNB_ID 0xe00 in gnb_new.conf = path 1
GNB2_NB_ID=3585                # gNB_ID 0xe01 in gnb2.conf    = path 2
# Record the RAN state (ran_ctrl.py --mode observe -> ran.csv) during every run of the other
# configurations: auto = whenever the xApp is running, 1 = always, 0 = never.
RAN_OBSERVE=${RAN_OBSERVE:-auto}
