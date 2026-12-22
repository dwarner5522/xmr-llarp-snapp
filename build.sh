#!/usr/bin/env bash
# Build bin/xmr-llarp-miner and bin/llarpd for this machine, with the sibling
# ../xmr-llarp-client/build.sh (its miner copies, and ../xmr-llarp-snode's patched llarpd).
# Release packages are built by ./Dockerfile instead.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
OUT_DIR="$here/bin" exec "${CLIENT_DIR:-$here/../xmr-llarp-client}/build.sh"
