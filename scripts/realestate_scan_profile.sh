#!/bin/sh
set -u
BASE=/Users/yun/investment_dashboard
PY=/Library/Frameworks/Python.framework/Versions/3.14/bin/python3
VPY="$BASE/.venv-realestate/bin/python"
cd "$BASE" || exit 1
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }
NAME="${1:-}"
[ -z "$NAME" ] && { echo "사용: sh scripts/realestate_scan_profile.sh <프로필 이름> [--new]"; exit 2; }
shift

log "프로필 스캔($NAME) 시작"
"$PY" -u realestate_scan_profile.py kb "$NAME"
rc=$?
log "KB 단계 rc=$rc"
if [ "$rc" -eq 0 ]; then
    "$VPY" -u realestate_scan_profile.py naver "$NAME" "$@"
    rc=$?
    log "네이버 단계 rc=$rc"
fi
"$PY" -u realestate_scan_profile.py report "$NAME"
log "보고 단계 rc=$? · 프로필 스캔($NAME) 끝"
exit "$rc"
