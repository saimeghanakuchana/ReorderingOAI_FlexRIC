#!/usr/bin/env bash
# build_flexric.sh -- build and install FlexRIC (nearRT-RIC, service models, our xApp) on the POWDER node.
#
# Usage:  ./build_flexric.sh            # dependencies, FlexRIC source, xApp, build, sudo install
#         ./build_flexric.sh --xapp     # only re-copy and rebuild the xApp (after editing it)
#
# FlexRIC must be the version OAI's E2 agent was written against: the commit OAI pins as its
# submodule openair2/E2AP/flexric (OAI v2.3.0 -> df754a85, 13 May 2025). Both sides are built with
# the default E2AP_V2 / KPM_V2_03, as the OAI README requires ("same E2AP and E2SM-KPM versions").
# The source goes into OAI's submodule folder, which is OAI's recommended layout when the RIC runs on
# the same machine as the gNBs: `build_oai --build-e2` then compiles the gNB's E2 agent from the very
# same tree.
#
# Environment overrides:
#   OAI_DIR         OAI tree the gNBs are built from          (default /mydata/openairinterface5g)
#   FLEXRIC_DIR     FlexRIC source                            (default $OAI_DIR/openair2/E2AP/flexric)
#   FLEXRIC_COMMIT  commit to use                             (default: OAI's pinned submodule commit)
#   CC_FLEXRIC      C compiler; FlexRIC does not support gcc-11 (Ubuntu 22.04 default)  (default gcc-12)
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OAI_DIR=${OAI_DIR:-/mydata/openairinterface5g}
FLEXRIC_DIR=${FLEXRIC_DIR:-$OAI_DIR/openair2/E2AP/flexric}
CC_FLEXRIC=${CC_FLEXRIC:-gcc-12}
PINNED_V230=df754a85537f6db255b5330b8d83eda6a2742f25     # openair2/E2AP/flexric in OAI tag v2.3.0
XAPP=xapp_mp_ran_stats

log() { echo "[build_flexric] $*"; }
die() { echo "[build_flexric] ERROR: $*" >&2; exit 1; }

# --- which FlexRIC commit OAI expects ------------------------------------------------------------
pinned_commit() {
  local t c
  for t in "$OAI_DIR" /local/repository/openairinterface5g; do
    [ -e "$t/.git" ] || continue
    c=$(git -C "$t" ls-tree HEAD openair2/E2AP/flexric 2>/dev/null | awk '{ print $3 }')
    [ -n "$c" ] && { echo "$c"; return 0; }
  done
  echo "$PINNED_V230"            # tree copied without .git (deploy-oai.sh does cp -a src/*): assume v2.3.0
}

# --- add the xApp to FlexRIC's example build (idempotent) ----------------------------------------
install_xapp_source() {
  local mon=$FLEXRIC_DIR/examples/xApp/c/monitor
  [ -d "$mon" ] || die "$mon not found (FlexRIC source missing?)"
  cp "$HERE/$XAPP.c" "$mon/"
  if ! grep -q "add_executable($XAPP" "$mon/CMakeLists.txt"; then
    cat >> "$mon/CMakeLists.txt" <<EOF

# ReorderingOAI_FlexRIC: multipath RAN telemetry xApp (flexric/$XAPP.c in that repo)
add_executable($XAPP
                $XAPP.c
              )
target_link_libraries($XAPP
                      PUBLIC
                      e42_xapp
                      -pthread
                      -lsctp
                      -ldl
                      )
EOF
    log "added target $XAPP to $mon/CMakeLists.txt"
  fi
}

# --- two small FlexRIC patches (idempotent) ------------------------------------------------------
# FlexRIC's xApp library writes every indication into an SQLite DB and assert()s on any failed insert.
# The DB tables have CHECK constraints such as pusch_snr >= 0, and floats are printed into the SQL text,
# so a negative uplink SNR or a NaN sojourn from OAI kills the xApp (seen after ~10-60 min of
# 5 ms reports). Our xApp does not need that DB (it has its own CSV log and the UDP stream):
#  1. msg_handler_xapp.c: skip the DB write when FLEXRIC_XAPP_DB_OFF is set (xapp_mp_ran_stats sets it
#     unless MP_XAPP_DB=1). Other FlexRIC xApps are unaffected.
#  2. sqlite3_wrapper.c: a failed insert prints a warning (first 10 times) instead of aborting.
patch_flexric() {
  python3 - "$FLEXRIC_DIR" <<'PYEOF'
import sys, os
root = sys.argv[1]
def patch(rel, edits):
    p = os.path.join(root, rel)
    s = open(p).read()
    if "ReorderingOAI_FlexRIC patch" in s:
        print("[build_flexric] %s: already patched" % rel); return
    for old, new in edits:
        if s.count(old) != 1:
            sys.exit("[build_flexric] ERROR: cannot patch %s (code changed?): %r" % (rel, old[:60]))
        s = s.replace(old, new)
    open(p, "w").write(s)
    print("[build_flexric] patched %s" % rel)
patch("src/xApp/msg_handler_xapp.c", [
    ("#include <stdio.h>\n", "#include <stdio.h>\n#include <stdlib.h>  /* ReorderingOAI_FlexRIC patch: getenv */\n"),
    ("   write_db_xapp(&xapp->db, &ans.val.e2_node, &msg_disp.rd);",
     "   if (getenv(\"FLEXRIC_XAPP_DB_OFF\") == NULL)   /* ReorderingOAI_FlexRIC patch */\n"
     "     write_db_xapp(&xapp->db, &ans.val.e2_node, &msg_disp.rd);"),
])
patch("src/xApp/db/sqlite3/sqlite3_wrapper.c", [
    ('  assert(rc == SQLITE_OK && "Error while inserting into the DB. Check the err_msg string for further info");',
     '  if (rc != SQLITE_OK) {   /* ReorderingOAI_FlexRIC patch: warn instead of abort */\n'
     '    static int n_err = 0;\n'
     '    if (n_err++ < 10)\n'
     '      fprintf(stderr, "[xApp DB] insert failed (%s); indication not stored\\n", err_msg ? err_msg : "?");\n'
     '    sqlite3_free(err_msg);\n'
     '  }'),
])
PYEOF
}

if [ "${1:-}" = "--xapp" ]; then
  [ -d "$FLEXRIC_DIR/build" ] || die "no FlexRIC build in $FLEXRIC_DIR/build: run ./build_flexric.sh first"
  patch_flexric
  install_xapp_source
  cmake --build "$FLEXRIC_DIR/build" --target "$XAPP"
  log "built $FLEXRIC_DIR/build/examples/xApp/c/monitor/$XAPP"
  exit 0
fi

# --- 1. dependencies ---------------------------------------------------------------------------
log "installing build dependencies (sudo apt)"
sudo apt-get update -qq
sudo apt-get install -y -qq git cmake ninja-build build-essential libsctp-dev libpcre2-dev "$CC_FLEXRIC" \
  || die "apt install failed"
command -v "$CC_FLEXRIC" >/dev/null || die "$CC_FLEXRIC not found"

# --- 2. FlexRIC source at OAI's pinned commit ----------------------------------------------------
FLEXRIC_COMMIT=${FLEXRIC_COMMIT:-$(pinned_commit)}
log "OAI tree: $OAI_DIR   FlexRIC: $FLEXRIC_DIR   commit: $FLEXRIC_COMMIT"
[ -d "$OAI_DIR" ] || die "OAI tree $OAI_DIR not found (set OAI_DIR)"
if [ ! -f "$FLEXRIC_DIR/CMakeLists.txt" ]; then
  log "FlexRIC source not present (submodule not initialized): cloning"
  rm -rf "$FLEXRIC_DIR"
  git clone https://gitlab.eurecom.fr/mosaic5g/flexric.git "$FLEXRIC_DIR"
  git -C "$FLEXRIC_DIR" checkout -q "$FLEXRIC_COMMIT"
elif [ -e "$FLEXRIC_DIR/.git" ]; then           # own checkout (clone, or initialized submodule)
  have=$(git -C "$FLEXRIC_DIR" rev-parse HEAD)
  if [ "$have" != "$FLEXRIC_COMMIT" ]; then
    log "WARNING: $FLEXRIC_DIR is at $have, OAI expects $FLEXRIC_COMMIT."
    log "         To switch: git -C $FLEXRIC_DIR fetch && git -C $FLEXRIC_DIR checkout $FLEXRIC_COMMIT"
  fi
else
  log "WARNING: $FLEXRIC_DIR is not a git checkout: cannot verify its commit"
fi

# --- 3. our xApp and the patches ------------------------------------------------------------------
patch_flexric
install_xapp_source

# --- 4. build and install --------------------------------------------------------------------------
cmake -S "$FLEXRIC_DIR" -B "$FLEXRIC_DIR/build" -GNinja \
  -DCMAKE_C_COMPILER="$CC_FLEXRIC" -DXAPP_MULTILANGUAGE=OFF \
  -DE2AP_VERSION=E2AP_V2 -DKPM_VERSION=KPM_V2_03
cmake --build "$FLEXRIC_DIR/build"
sudo cmake --install "$FLEXRIC_DIR/build"

log "installed: service models in /usr/local/lib/flexric/, config /usr/local/etc/flexric/flexric.conf"
ls /usr/local/lib/flexric/ 2>/dev/null | sed 's/^/    /'
log "nearRT-RIC: $FLEXRIC_DIR/build/examples/ric/nearRT-RIC"
log "xApp:       $FLEXRIC_DIR/build/examples/xApp/c/monitor/$XAPP"
log "Next: rebuild the gNB with the E2 agent (notes/flexric_setup.md, step 2):"
log "  cd $OAI_DIR/cmake_targets && ./build_oai --gNB --nrUE -w SIMU --build-e2 --ninja"
