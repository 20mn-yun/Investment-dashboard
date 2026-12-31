#!/bin/sh
set -u
BASE=/Users/yun/investment_dashboard
PY=/Library/Frameworks/Python.framework/Versions/3.14/bin/python3
VPY="$BASE/.venv-realestate/bin/python"
cd "$BASE" || exit 1
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

log "부동산 매물 시작"
"$VPY" realestate_listings.py --once --wait-lock 900
rc=$?
log "매물 rc=$rc"

"$PY" realestate_sheet.py --apply --tabs listings,basis
src=$?
log "시트(현재 매물·기준가표) rc=$src"

log "부동산 매물 끝"
[ "$rc" -ne 0 ] && [ "$rc" -ne 4 ] && exit "$rc"
exit "$src"
