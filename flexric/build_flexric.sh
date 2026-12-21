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

if [ "${1:-}" = "--xapp" ]; then
  [ -d "$FLEXRIC_DIR/build" ] || die "no FlexRIC build in $FLEXRIC_DIR/build: run ./build_flexric.sh first"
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

# --- 3. our xApp -----------------------------------------------------------------------------------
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
