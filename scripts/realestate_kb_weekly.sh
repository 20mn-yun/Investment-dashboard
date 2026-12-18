#!/bin/sh
set -u
BASE=/Users/yun/investment_dashboard
PY=/Library/Frameworks/Python.framework/Versions/3.14/bin/python3
cd "$BASE" || exit 1
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

log "부동산 KB시세 시작"
"$PY" realestate_kb.py --once
rc=$?
[ "$rc" -eq 4 ] && rc=0
log "KB시세 rc=$rc"

"$PY" realestate_sheet.py --apply --tabs basis
src=$?
log "시트(기준가표) rc=$src"

log "부동산 KB시세 끝"
[ "$rc" -ne 0 ] && exit "$rc"
exit "$src"
