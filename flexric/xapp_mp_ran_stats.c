/*
 * xapp_mp_ran_stats.c -- multipath RAN telemetry xApp (FlexRIC, near-RT RIC)
 *
 * Part of ReorderingOAI_FlexRIC. Built inside the FlexRIC tree (copied to
 * examples/xApp/c/monitor/ by flexric/build_flexric.sh), against the FlexRIC commit pinned by
 * OAI v2.3.0 (openair2/E2AP/flexric, df754a85).
 *
 * What it does
 *   Subscribes to the MAC (SM 142) and RLC (SM 143) service models of every connected gNB
 *   (two gNBs = the two paths of the testbed) and forwards every indication as CSV text lines
 *   over UDP to the spraying controller (scripts/ran_ctrl.py), and optionally to a file.
 *   It makes no decision itself: the policy lives in ran_ctrl.py, which also writes the split
 *   (iptables at ext-dn, as spray_ctrl.py does).
 *
 *   FlexRIC's report callback does not say which E2 node an indication came from, so each node
 *   gets its own callback (mac_cb_<i> / rlc_cb_<i>); the line carries the node's gNB ID
 *   (gNB_ID in the gNB config: 0xe00 = 3584 path 1, 0xe01 = 3585 path 2).
 *
 * Output lines (one per UE for MAC, one per radio bearer for RLC; several lines per datagram):
 *   M,t_agent_us,t_rx_us,nb_id,rnti,dl_aggr_tbs,dl_aggr_bytes_sdus,dl_aggr_prb,dl_aggr_retx_prb,
 *     dl_curr_tbs,dl_sched_rb,dl_mcs1,dl_bler,wb_cqi,dl_harq0,dl_harq1,dl_harq2,dl_harq3,dl_harq_err,
 *     pucch_snr,pusch_snr
 *   R,t_agent_us,t_rx_us,nb_id,rnti,rbid,mode,txbuf_occ_bytes,txbuf_occ_pkts,txsdu_wt_us,
 *     txsdu_avg_time_to_tx_us,txsdu_bytes,txsdu_pkts,txpdu_bytes,txpdu_retx_pkts,txpdu_dd_pkts
 *   t_agent_us = time stamp set by the gNB's E2 agent (CLOCK_REALTIME, same host as the xApp)
 *   t_rx_us    = time the xApp received it
 *   Counters (dl_aggr_*, txsdu_bytes, txpdu_*) are cumulative since the UE attached.
 *   txbuf_occ_bytes = bytes waiting in the RLC transmit buffer (the gNB queue of this path);
 *   txsdu_wt_us = head-of-line waiting time; txsdu_avg_time_to_tx_us = 100 ms-windowed sojourn.
 *
 * Environment (FlexRIC parses argv itself, so options come from the environment):
 *   MP_XAPP_INTERVAL  report period of the gNB: 1_ms | 2_ms | 5_ms | 10_ms   (default 5_ms)
 *   MP_XAPP_UDP       destinations host:port[,host:port...]              (default 127.0.0.1:5590)
 *   MP_XAPP_LOG       append all lines to this file as well              (default: none)
 *   MP_XAPP_PRINT_S   seconds between status lines on stdout, 0 = off    (default 1)
 *   XAPP_DURATION     FlexRIC: seconds to run, -1 = until Ctrl-C          (default here: -1)
 *   MP_XAPP_DB        1 = also let FlexRIC write every report into its SQLite DB (default: off; the
 *                     DB writes assert()-crash on values its tables reject, e.g. negative UL SNR.
 *                     Needs the FlexRIC patch applied by build_flexric.sh)
 *
 * Start it after both gNBs have completed E2 setup with the nearRT-RIC (the node list is read once).
 */

#include "../../../../src/xApp/e42_xapp_api.h"
#include "../../../../src/util/time_now_us.h"
#include "../../../../src/sm/mac_sm/mac_sm_id.h"
#include "../../../../src/sm/rlc_sm/rlc_sm_id.h"

#include <arpa/inet.h>
#include <assert.h>
#include <inttypes.h>
#include <netinet/in.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#define MAX_NODES 8
#define MAX_DEST 4
#define LINE_BUF 8192
#define MAX_LINE 512   /* longest possible M or R line is < 300 bytes */

static const char MAC_HDR[] =
    "M,t_agent_us,t_rx_us,nb_id,rnti,dl_aggr_tbs,dl_aggr_bytes_sdus,dl_aggr_prb,dl_aggr_retx_prb,"
    "dl_curr_tbs,dl_sched_rb,dl_mcs1,dl_bler,wb_cqi,dl_harq0,dl_harq1,dl_harq2,dl_harq3,dl_harq_err,"
    "pucch_snr,pusch_snr\n";
static const char RLC_HDR[] =
    "R,t_agent_us,t_rx_us,nb_id,rnti,rbid,mode,txbuf_occ_bytes,txbuf_occ_pkts,txsdu_wt_us,"
    "txsdu_avg_time_to_tx_us,txsdu_bytes,txsdu_pkts,txpdu_bytes,txpdu_retx_pkts,txpdu_dd_pkts\n";

/* ---------------------------------------------------------------- output */

static int udp_fd = -1;
static struct sockaddr_in dest[MAX_DEST];
static int n_dest = 0;
static FILE* log_fp = NULL;
static pthread_mutex_t out_mtx = PTHREAD_MUTEX_INITIALIZER;

static void parse_destinations(const char* spec)
{
  char* s = strdup(spec);
  assert(s != NULL);
  char* save = NULL;
  for (char* tok = strtok_r(s, ",", &save); tok != NULL && n_dest < MAX_DEST; tok = strtok_r(NULL, ",", &save)) {
    char* colon = strrchr(tok, ':');
    if (colon == NULL) {
      fprintf(stderr, "[mp-xapp] ignoring destination '%s' (want host:port)\n", tok);
      continue;
    }
    *colon = '\0';
    struct sockaddr_in a = {0};
    a.sin_family = AF_INET;
    a.sin_port = htons((uint16_t)atoi(colon + 1));
    if (inet_pton(AF_INET, tok, &a.sin_addr) != 1) {
      fprintf(stderr, "[mp-xapp] ignoring destination '%s' (bad IPv4 address)\n", tok);
      continue;
    }
    dest[n_dest++] = a;
  }
  free(s);
}

/* send one datagram of complete lines to every destination (and to the log file) */
static void emit(const char* buf, size_t len)
{
  if (len == 0)
    return;
  pthread_mutex_lock(&out_mtx);
  for (int i = 0; i < n_dest; i++)
    (void)sendto(udp_fd, buf, len, MSG_DONTWAIT, (const struct sockaddr*)&dest[i], sizeof(dest[i]));
  if (log_fp != NULL)
    fwrite(buf, 1, len, log_fp);
  pthread_mutex_unlock(&out_mtx);
}

/* ---------------------------------------------------------------- per-node state (status line) */

typedef struct {
  uint32_t nb_id;
  bool active;
  /* latest values */
  uint32_t rnti;
  uint64_t dl_aggr_tbs;
  float dl_bler;
  uint8_t dl_mcs1, wb_cqi;
  uint64_t txbuf_occ_bytes;    /* summed over the node's radio bearers */
  uint64_t txsdu_wt_us;        /* max over the node's radio bearers */
  double avg_time_to_tx_us;    /* max over the node's radio bearers */
  uint64_t n_mac, n_rlc;
  /* for the rate in the status line */
  uint64_t prev_tbs;
  int64_t prev_t_us;
} node_state_t;

static node_state_t node[MAX_NODES];
static int n_nodes = 0;
static pthread_mutex_t st_mtx = PTHREAD_MUTEX_INITIALIZER;

/* ---------------------------------------------------------------- callbacks */

static void on_mac(int ni, sm_ag_if_rd_t const* rd)
{
  if (rd == NULL || rd->type != INDICATION_MSG_AGENT_IF_ANS_V0 || rd->ind.type != MAC_STATS_V0)
    return;
  mac_ind_msg_t const* m = &rd->ind.mac.msg;
  int64_t const now = time_now_us();
  uint32_t const nb = node[ni].nb_id;

  char buf[LINE_BUF];
  size_t len = 0;
  for (uint32_t i = 0; i < m->len_ue_stats; i++) {
    mac_ue_stats_impl_t const* u = &m->ue_stats[i];
    if (len > sizeof(buf) - MAX_LINE) {   /* keep room for one more line */
      emit(buf, len);
      len = 0;
    }
    int w = snprintf(buf + len, sizeof(buf) - len,
                     "M,%" PRId64 ",%" PRId64 ",%u,%u,%" PRIu64 ",%" PRIu64 ",%u,%u,%" PRIu64 ",%" PRIu64
                     ",%u,%.5f,%u,%u,%u,%u,%u,%u,%.1f,%.1f\n",
                     m->tstamp, now, nb, u->rnti, u->dl_aggr_tbs, u->dl_aggr_bytes_sdus, u->dl_aggr_prb,
                     u->dl_aggr_retx_prb, u->dl_curr_tbs, u->dl_sched_rb, (unsigned)u->dl_mcs1, u->dl_bler,
                     (unsigned)u->wb_cqi, u->dl_harq[0], u->dl_harq[1], u->dl_harq[2], u->dl_harq[3],
                     u->dl_harq[4], u->pucch_snr, u->pusch_snr);
    if (w > 0 && (size_t)w < sizeof(buf) - len)
      len += (size_t)w;
  }
  emit(buf, len);

  if (m->len_ue_stats > 0) {
    mac_ue_stats_impl_t const* u = &m->ue_stats[0];   /* one UE per gNB in this testbed */
    pthread_mutex_lock(&st_mtx);
    node[ni].rnti = u->rnti;
    node[ni].dl_aggr_tbs = u->dl_aggr_tbs;
    node[ni].dl_bler = u->dl_bler;
    node[ni].dl_mcs1 = u->dl_mcs1;
    node[ni].wb_cqi = u->wb_cqi;
    node[ni].n_mac++;
    pthread_mutex_unlock(&st_mtx);
  }
}

static void on_rlc(int ni, sm_ag_if_rd_t const* rd)
{
  if (rd == NULL || rd->type != INDICATION_MSG_AGENT_IF_ANS_V0 || rd->ind.type != RLC_STATS_V0)
    return;
  rlc_ind_msg_t const* m = &rd->ind.rlc.msg;
  int64_t const now = time_now_us();
  uint32_t const nb = node[ni].nb_id;

  char buf[LINE_BUF];
  size_t len = 0;
  uint64_t occ = 0, hol = 0;
  double avg = 0.0;
  for (uint32_t i = 0; i < m->len; i++) {
    rlc_radio_bearer_stats_t const* b = &m->rb[i];
    occ += b->txbuf_occ_bytes;
    if (b->txsdu_wt_us > hol)
      hol = b->txsdu_wt_us;
    if (b->txsdu_avg_time_to_tx > avg)
      avg = b->txsdu_avg_time_to_tx;
    if (len > sizeof(buf) - MAX_LINE) {
      emit(buf, len);
      len = 0;
    }
    int w = snprintf(buf + len, sizeof(buf) - len,
                     "R,%" PRId64 ",%" PRId64 ",%u,%u,%u,%u,%u,%u,%u,%.1f,%" PRIu64 ",%u,%u,%u,%u\n",
                     m->tstamp, now, nb, b->rnti, (unsigned)b->rbid, (unsigned)b->mode, b->txbuf_occ_bytes,
                     b->txbuf_occ_pkts, b->txsdu_wt_us, b->txsdu_avg_time_to_tx, b->txsdu_bytes, b->txsdu_pkts,
                     b->txpdu_bytes, b->txpdu_retx_pkts, b->txpdu_dd_pkts);
    if (w > 0 && (size_t)w < sizeof(buf) - len)
      len += (size_t)w;
  }
  emit(buf, len);

  pthread_mutex_lock(&st_mtx);
  node[ni].txbuf_occ_bytes = occ;
  node[ni].txsdu_wt_us = hol;
  node[ni].avg_time_to_tx_us = avg;
  node[ni].n_rlc++;
  pthread_mutex_unlock(&st_mtx);
}

/* one callback pair per node index, since sm_cb carries no node identity */
#define DEF_CB(i)                                                         \
  static void mac_cb_##i(sm_ag_if_rd_t const* rd) { on_mac(i, rd); }     \
  static void rlc_cb_##i(sm_ag_if_rd_t const* rd) { on_rlc(i, rd); }
DEF_CB(0)
DEF_CB(1)
DEF_CB(2)
DEF_CB(3)
DEF_CB(4)
DEF_CB(5)
DEF_CB(6)
DEF_CB(7)
static sm_cb const MAC_CB[MAX_NODES] = {mac_cb_0, mac_cb_1, mac_cb_2, mac_cb_3, mac_cb_4, mac_cb_5, mac_cb_6, mac_cb_7};
static sm_cb const RLC_CB[MAX_NODES] = {rlc_cb_0, rlc_cb_1, rlc_cb_2, rlc_cb_3, rlc_cb_4, rlc_cb_5, rlc_cb_6, rlc_cb_7};

/* ---------------------------------------------------------------- status line */

static int print_s = 1;

static void* status_thread(void* arg)
{
  (void)arg;
  for (;;) {
    sleep((unsigned)print_s);
    int64_t const now = time_now_us();
    char line[1024];
    size_t len = 0;
    pthread_mutex_lock(&st_mtx);
    for (int i = 0; i < n_nodes && len < sizeof(line) - 200; i++) {
      node_state_t* s = &node[i];
      if (!s->active)
        continue;
      double mbps = 0.0;
      if (s->prev_t_us > 0 && now > s->prev_t_us && s->dl_aggr_tbs >= s->prev_tbs)
        mbps = 8.0 * (double)(s->dl_aggr_tbs - s->prev_tbs) / (double)(now - s->prev_t_us);
      s->prev_tbs = s->dl_aggr_tbs;
      s->prev_t_us = now;
      len += (size_t)snprintf(line + len, sizeof(line) - len,
                              "| gNB %u rnti %04x: MAC %5.1f Mb/s mcs %2u bler %.3f cqi %2u | RLC q %7" PRIu64
                              " B hol %6.1f ms sojourn %6.1f ms | ind %" PRIu64 "/%" PRIu64 " ",
                              s->nb_id, s->rnti, mbps, (unsigned)s->dl_mcs1, s->dl_bler, (unsigned)s->wb_cqi,
                              s->txbuf_occ_bytes, s->txsdu_wt_us / 1000.0, s->avg_time_to_tx_us / 1000.0, s->n_mac,
                              s->n_rlc);
    }
    pthread_mutex_unlock(&st_mtx);
    printf("%s|\n", line);
    if (log_fp != NULL) {
      pthread_mutex_lock(&out_mtx);
      fflush(log_fp);
      pthread_mutex_unlock(&out_mtx);
    }
  }
  return NULL;
}

/* ---------------------------------------------------------------- main */

static bool has_rf(e2_node_connected_xapp_t const* n, uint16_t id)
{
  for (size_t j = 0; j < n->len_rf; j++)
    if (n->rf[j].id == id)
      return true;
  return false;
}

static const char* interval_from_env(void)
{
  static const char* ok[] = {"1_ms", "2_ms", "5_ms", "10_ms"};
  const char* v = getenv("MP_XAPP_INTERVAL");
  if (v == NULL)
    return "5_ms";
  for (size_t i = 0; i < sizeof(ok) / sizeof(ok[0]); i++)
    if (strcmp(v, ok[i]) == 0)
      return ok[i];
  fprintf(stderr, "[mp-xapp] MP_XAPP_INTERVAL=%s not one of 1_ms 2_ms 5_ms 10_ms; using 5_ms\n", v);
  return "5_ms";
}

int main(int argc, char* argv[])
{
  setvbuf(stdout, NULL, _IOLBF, 0);
  setenv("XAPP_DURATION", "-1", 0);   /* run until Ctrl-C unless the user set a duration */
  const char* db = getenv("MP_XAPP_DB");
  if (db == NULL || strcmp(db, "1") != 0)
    setenv("FLEXRIC_XAPP_DB_OFF", "1", 1);   /* read by the patched msg_handler_xapp.c */

  const char* interval = interval_from_env();
  const char* udp = getenv("MP_XAPP_UDP");
  parse_destinations(udp != NULL ? udp : "127.0.0.1:5590");
  udp_fd = socket(AF_INET, SOCK_DGRAM, 0);
  assert(udp_fd >= 0 && "cannot create UDP socket");

  const char* logf = getenv("MP_XAPP_LOG");
  if (logf != NULL && logf[0] != '\0') {
    log_fp = fopen(logf, "a");
    if (log_fp == NULL)
      perror("[mp-xapp] MP_XAPP_LOG");
    else {
      fputs(MAC_HDR, log_fp);
      fputs(RLC_HDR, log_fp);
    }
  }
  const char* ps = getenv("MP_XAPP_PRINT_S");
  print_s = ps != NULL ? atoi(ps) : 1;

  fr_args_t args = init_fr_args(argc, argv);
  init_xapp_api(&args);
  sleep(1);

  e2_node_arr_xapp_t nodes = e2_nodes_xapp_api();
  printf("[mp-xapp] connected E2 nodes: %d (expected 2: gNB 3584 = 0xe00 path 1, 3585 = 0xe01 path 2)\n", nodes.len);
  if (nodes.len == 0) {
    fprintf(stderr, "[mp-xapp] no E2 node connected: start the gNBs (with e2_agent) before the xApp\n");
    free_e2_node_arr_xapp(&nodes);
    return 1;
  }

  sm_ans_xapp_t mac_h[MAX_NODES] = {0};
  sm_ans_xapp_t rlc_h[MAX_NODES] = {0};
  n_nodes = nodes.len < MAX_NODES ? nodes.len : MAX_NODES;
  for (int i = 0; i < n_nodes; i++) {
    e2_node_connected_xapp_t* n = &nodes.n[i];
    node[i].nb_id = n->id.nb_id.nb_id;
    printf("[mp-xapp] node %d: gNB ID %u (0x%x), type %d, %zu RAN functions:", i, node[i].nb_id, node[i].nb_id,
           (int)n->id.type, n->len_rf);
    for (size_t j = 0; j < n->len_rf; j++)
      printf(" %d", n->rf[j].id);
    printf("\n");
    if (!(n->id.type == ngran_gNB || n->id.type == ngran_gNB_DU)) {
      printf("[mp-xapp] node %d is not a gNB / DU: no MAC/RLC statistics, skipped\n", i);
      continue;
    }
    if (has_rf(n, SM_MAC_ID)) {
      mac_h[i] = report_sm_xapp_api(&n->id, SM_MAC_ID, (void*)interval, MAC_CB[i]);
      if (!mac_h[i].success)
        printf("[mp-xapp] node %d: MAC subscription failed\n", i);
    } else
      printf("[mp-xapp] node %d: no MAC service model (142) offered\n", i);
    if (has_rf(n, SM_RLC_ID)) {
      rlc_h[i] = report_sm_xapp_api(&n->id, SM_RLC_ID, (void*)interval, RLC_CB[i]);
      if (!rlc_h[i].success)
        printf("[mp-xapp] node %d: RLC subscription failed\n", i);
    } else
      printf("[mp-xapp] node %d: no RLC service model (143) offered\n", i);
    node[i].active = mac_h[i].success || rlc_h[i].success;
  }
  printf("[mp-xapp] reporting every %s to", interval);
  for (int i = 0; i < n_dest; i++)
    printf(" %s:%u", inet_ntoa(dest[i].sin_addr), (unsigned)ntohs(dest[i].sin_port));
  printf("%s%s; FlexRIC SQLite DB %s. Ctrl-C to stop.\n", log_fp != NULL ? " and " : "", log_fp != NULL ? logf : "",
         getenv("FLEXRIC_XAPP_DB_OFF") != NULL ? "off" : "on");

  pthread_t st;
  if (print_s > 0 && pthread_create(&st, NULL, status_thread, NULL) == 0)
    pthread_detach(st);

  xapp_wait_end_api();

  for (int i = 0; i < n_nodes; i++) {
    if (mac_h[i].success)
      rm_report_sm_xapp_api(mac_h[i].u.handle);
    if (rlc_h[i].success)
      rm_report_sm_xapp_api(rlc_h[i].u.handle);
  }
  while (try_stop_xapp_api() == false)
    usleep(1000);
  free_e2_node_arr_xapp(&nodes);
  if (log_fp != NULL)
    fclose(log_fp);
  close(udp_fd);
  printf("[mp-xapp] stopped\n");
  return 0;
}
