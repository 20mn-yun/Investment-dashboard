#!/bin/sh
set -u
BASE=/Users/yun/investment_dashboard
PY=/Library/Frameworks/Python.framework/Versions/3.14/bin/python3
VPY="$BASE/.venv-realestate/bin/python"
cd "$BASE" || exit 1
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

log "후보 단지 스캔 시작"
"$PY" -u realestate_scan.py kb
rc=$?
log "KB 단계 rc=$rc"
[ "$rc" -ne 0 ] && exit "$rc"

"$VPY" -u realestate_scan.py naver "$@"
rc=$?
log "네이버 단계 rc=$rc"
log "후보 단지 스캔 끝"
exit "$rc"
