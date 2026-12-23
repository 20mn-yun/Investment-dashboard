#!/bin/sh
set -u
BASE=/Users/yun/investment_dashboard
PY=/Library/Frameworks/Python.framework/Versions/3.14/bin/python3
VPY="$BASE/.venv-realestate/bin/python"
cd "$BASE" || exit 1
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

WITH_PROFILES=0
for a in "$@"; do
    shift
    if [ "$a" = "--with-profiles" ]; then WITH_PROFILES=1; else set -- "$@" "$a"; fi
done

log "후보 단지 스캔 시작"
"$PY" -u realestate_scan.py kb
kb_rc=$?
log "KB 단계 rc=$kb_rc"
nv_rc=0
if [ "$kb_rc" -eq 0 ]; then
    "$VPY" -u realestate_scan.py naver "$@"
    nv_rc=$?
    log "네이버 단계 rc=$nv_rc"
fi
log "후보 단지 스캔 끝"
rc=$kb_rc
[ "$rc" -eq 0 ] && rc=$nv_rc

[ "$WITH_PROFILES" -eq 1 ] || exit "$rc"
PROFILES=$("$PY" -c "import json; print(' '.join(json.load(open('realestate_scan_config.json')).get('weekly_profiles') or []))" 2>/dev/null)
[ -z "$PROFILES" ] && { log "이어서 돌릴 프로필 없음(weekly_profiles)"; exit "$rc"; }
for NAME in $PROFILES; do
    if [ "$kb_rc" -eq 3 ] || [ "$nv_rc" -eq 3 ]; then
        log "기본 스캔이 차단 응답으로 멈춰 프로필 스캔($NAME)은 이번 주 건너뜀"
        "$PY" -u realestate_scan_profile.py report "$NAME" --fail-reason "기본 스캔이 차단 응답(403·429)으로 멈춰 이번 주는 돌리지 않음"
        continue
    fi
    sh "$BASE/scripts/realestate_scan_profile.sh" "$NAME" --new
    prc=$?
    [ "$rc" -eq 0 ] && rc=$prc
done
exit "$rc"
