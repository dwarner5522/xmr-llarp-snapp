#!/usr/bin/env bash
# xmrclient/ is an exact copy of xmr-llarp-client's package (router, lease relay, miner
# control). Everything special to the SNApp server is in xmrsnapp/. Run this after the
# client changes; tests/test_snapp.py fails when the two differ.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
src="${1:-$here/../xmr-llarp-client}/xmrclient"
rm -f "$here"/xmrclient/*.py
cp "$src"/*.py "$here/xmrclient/"
echo "copied $(ls "$here"/xmrclient/*.py | wc -l) files from $src"
