#!/bin/sh
set -u
BASE=/Users/yun/investment_dashboard
PY=/Library/Frameworks/Python.framework/Versions/3.14/bin/python3
cd "$BASE" || exit 1
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

log "부동산 실거래 시작"
if [ "$(date +%d)" = "01" ]; then
    log "매월 1일: 2021-01부터 다시 받기"
    "$PY" realestate_trades.py --refresh-from=202101 --summary
else
    "$PY" realestate_trades.py --update --months=12 --summary
fi
rc=$?
[ "$rc" -eq 4 ] && rc=0
log "실거래 rc=$rc"

"$PY" realestate_sheet.py --apply --tabs basis,trades
src=$?
log "시트(기준가표·실거래) rc=$src"

log "부동산 실거래 끝"
[ "$rc" -ne 0 ] && exit "$rc"
exit "$src"
