#!/bin/sh
set -u
BASE=/Users/yun/investment_dashboard
VPY="$BASE/.venv-realestate/bin/python"
cd "$BASE" || exit 1
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

log "부동산 지정가 회차 시작"
"$VPY" realestate_listings.py --once --targets --wait-lock 900
rc=$?
log "지정가 회차 rc=$rc"
[ "$rc" -eq 4 ] && exit 0
exit "$rc"
