"""프로필 후보 스캔: realestate_scan_config.json 의 profiles.<이름> 조건으로 단지를 훑어, 매물 호가를
국토부 실거래 기준가(baselines.period 고점 평균가, 매물 추적과 같은 계산 규칙) 대비 하락률로 판정한다.

기본 프로필(설정 최상위 값, realestate_scan.py)과 결과를 섞지 않는다. 결과는 cache/realestate_scan_<이름>.db 에만 쓰고,
매물 추적의 listings 표·알림 이력·기본 후보 스캔 DB 는 건드리지 않는다. 텔레그램은 report 단계에서 요약 1건만 보낸다.

단계
  kb      (대시보드 파이썬) 구마다 기본 스캔 DB 에 이번 달 받은 단지 목록·기본정보가 있으면 복사해 쓰고, 없으면 KB 에서 받는다.
          세대수·사용승인일(KB 준공년월일)·대상 평형 KB 일반가로 거르고, 남은 단지는 국토부 단지명을 맞춰 기준가를 계산한다.
  naver   (.venv-realestate 파이썬) 남은 단지의 대상 평형 매매 매물을 모두 받아 저장한다(판정은 저장된 값으로 한다).
          기본 스캔과 같은 잠금·쉬는 시간·18시 수집 시간대 멈춤. 403·429면 재시도 없이 멈추고 다음 실행은 못 받은 단지부터.
  report  (대시보드 파이썬) 기준가를 다시 계산하고 시트(profiles.<이름>.sheet_env 의 시트 ID) 3개 탭을 통째로 바꾼 뒤 텔레그램 요약 1건.
  status  단계별 단지 수와 회차

사용(한 번에): sh scripts/realestate_scan_profile.sh <이름> [--new]
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime

import realestate_scan as S

PROFILE_DEFAULTS = {"min_households": 1000, "min_approval_date": None, "entrance": None, "basis_discount": 0.10,
                    "max_naver_requests": 500, "sheet_env": None, "sheet_title": None, "title": None,
                    "basis_fallback_top_n": None, "near_pct": 5, "near_over_eok": 0.5, "kb_filter": True, "fixed_list": False,
                    "basis_mode": "peak_avg", "basis_from": None, "basis_to": None,
                    "judge_mode": "basis", "approval_by_district": None, "legal_dongs": None, "exclude_names": [],
                    "public_keywords": [], "entrance_check": False, "card_merge": False, "card_tag": None, "unhide_if_matched": []}
JUDGE_MODES = ("basis", "min_price")
BASIS_MODES = ("peak_avg", "year_max")
SHEET_TABS = ("후보 단지", "충족 매물", "아깝게 미달", "조건·기준")
DIR_KO = {"EE": "동향", "WW": "서향", "SS": "남향", "NN": "북향", "ES": "남동향", "WS": "남서향", "EN": "북동향", "WN": "북서향",
          "SE": "남동향", "SW": "남서향", "NE": "북동향", "NW": "북서향"}
SPLIT_SUFFIX = re.compile(r"^\(?\d+(단지|차)?\)?$")


class ProfileError(Exception):
    pass


def load_profile(name):
    """기본 설정의 운영 값(쉬는 시간·멈춤 시간대·잠금 대기)을 물려받고 profiles.<이름> 값으로 덮는다."""
    base = S.load_config()
    prof = (base.get("profiles") or {}).get(name)
    if not prof:
        raise ProfileError(f"프로필 '{name}' 이 realestate_scan_config.json 의 profiles 에 없음")
    cfg = {k: base[k] for k in ("pause_between_complexes_sec", "quiet_window", "lock_wait_sec")}
    cfg.update(PROFILE_DEFAULTS)
    cfg.update(json.loads(json.dumps(prof)))
    cfg["profile"] = name
    cfg["title"] = cfg.get("title") or name
    if cfg["judge_mode"] not in JUDGE_MODES:
        raise ProfileError(f"judge_mode 는 {' | '.join(JUDGE_MODES)} 중 하나")
    if cfg["basis_mode"] not in BASIS_MODES:
        raise ProfileError(f"basis_mode 는 {' | '.join(BASIS_MODES)} 중 하나")
    if cfg["basis_mode"] == "year_max" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(cfg.get("basis_from") or "")):
        raise ProfileError("basis_mode year_max 는 basis_from(YYYY-MM-DD)이 필요")
    cfg["pause_between_complexes_sec"] = max(3, float(cfg["pause_between_complexes_sec"]))
    for a in cfg["areas"]:
        a["label"] = str(a["label"])
        a.setdefault("excl_min", float(a["label"]))
        a.setdefault("excl_max", float(a["label"]) + 1.0)
    return cfg


def db_path(name):
    if not re.fullmatch(r"[a-z0-9_]+", name or ""):
        raise ProfileError("프로필 이름은 영문 소문자·숫자·밑줄만")
    return os.path.join(S.CACHE_DIR, f"realestate_scan_{name}.db")


def connect(name):
    con = S.connect(db_path(name))
    con.executescript("""
        CREATE TABLE IF NOT EXISTS profile_complexes (
            kb_no TEXT PRIMARY KEY, approval_date TEXT, jibun TEXT, umd_cd TEXT, umd_nm TEXT, info_at TEXT,
            filter_step TEXT, match_status TEXT, molit_names TEXT, match_note TEXT, basis TEXT, basis_at TEXT
        );
        CREATE TABLE IF NOT EXISTS profile_fixed (
            kb_no TEXT PRIMARY KEY, lawd_cd TEXT, name TEXT, households INTEGER, approval_date TEXT, selected_on TEXT NOT NULL
        );
    """)
    if "flags" not in {r[1] for r in con.execute("PRAGMA table_info(profile_complexes)")}:
        con.execute("ALTER TABLE profile_complexes ADD COLUMN flags TEXT")
    con.commit()
    return con


def condition_text(cfg):
    if cfg.get("judge_mode") == "min_price":
        return condition_text_min(cfg)
    gu = "·".join(v.replace("구", "") for v in cfg["districts"].values())
    parts = [f"{a['label']}㎡ {a['price_min_eok']:g}~{a['price_max_eok']:g}억" for a in sorted(cfg["areas"], key=lambda a: a["excl_min"])]
    since = f" · 준공 {cfg['min_approval_date'][:4]}년 이후" if cfg.get("min_approval_date") else ""
    basis = f"기준가({cfg['basis_from'][:4]}년 최고가) 대비" if cfg.get("basis_mode") == "year_max" else "기준가 대비"
    return (f"{gu} · {cfg['min_households']:,}세대 이상{since} · {' / '.join(parts)} · "
            f"{basis} -{cfg['basis_discount'] * 100:g}% 이상")


def _approval(m):
    v = str(m.get("준공년월일") or "").strip()
    if re.fullmatch(r"\d{4}\.\d{2}\.\d{2}", v):
        return v.replace(".", "-")
    y, mo = S._int(m.get("준공년")), S._int(m.get("준공월"))
    if y:
        return f"{y:04d}-{(mo or 1):02d}-01" if mo else f"{y:04d}"
    return None


def _jibun(m):
    main, sub = str(m.get("본번지내용") or "").strip(), str(m.get("부번지내용") or "").strip()
    if not main or not main.isdigit():
        return None
    main = str(int(main))
    return main if not sub or not sub.isdigit() or int(sub) == 0 else f"{main}-{int(sub)}"


def _seed_from_default(con, lawd):
    """기본 스캔 DB 에 이번 달 받은 그 구의 단지 목록이 있으면 복사한다(같은 KB 요청을 다시 하지 않음). 복사한 단지 수."""
    if not os.path.exists(S.DB_PATH):
        return 0
    src = sqlite3.connect(f"file:{S.DB_PATH}?mode=ro", uri=True, timeout=10)
    try:
        fresh = src.execute("SELECT MIN(fetched_at) FROM scan_dongs WHERE lawd_cd=?", (lawd,)).fetchone()[0]
        if not S._same_month(fresh):
            return 0
        dongs = src.execute("SELECT legal_cd, lawd_cd, apt_count, fetched_at FROM scan_dongs WHERE lawd_cd=?", (lawd,)).fetchall()
        cols = ["kb_no", "lawd_cd", "legal_cd", "dong_name", "name", "households", "build_year", "entrance", "main_at",
                "naver_no", "types", "kb_prices", "price_at"]
        rows = src.execute(f"SELECT {', '.join(cols)} FROM scan_complexes WHERE lawd_cd=?", (lawd,)).fetchall()
    finally:
        src.close()
    with con:
        con.execute("DELETE FROM scan_dongs WHERE lawd_cd=?", (lawd,))
        con.executemany("INSERT INTO scan_dongs VALUES (?,?,?,?)", dongs)
        for r in rows:
            d = dict(zip(cols, r))
            have = con.execute("SELECT main_at, types, price_at FROM scan_complexes WHERE kb_no=?", (d["kb_no"],)).fetchone()
            if have is None:
                con.execute(f"INSERT INTO scan_complexes ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", r)
                continue
            if not have[0] and d["main_at"]:
                con.execute("UPDATE scan_complexes SET dong_name=?, name=?, households=?, build_year=?, entrance=?, main_at=? WHERE kb_no=?",
                            (d["dong_name"], d["name"], d["households"], d["build_year"], d["entrance"], d["main_at"], d["kb_no"]))
            if not have[1] and d["types"]:
                con.execute("UPDATE scan_complexes SET naver_no=?, types=? WHERE kb_no=?", (d["naver_no"], d["types"], d["kb_no"]))
            if d["price_at"] and (not have[2] or d["price_at"] > have[2]):
                con.execute("UPDATE scan_complexes SET kb_prices=?, price_at=? WHERE kb_no=?", (d["kb_prices"], d["price_at"], d["kb_no"]))
    return len(rows)


def stage_for(cfg, hh, approval, prices):
    """(stage, filter_step, note). filter_step 은 걸러진 단계: households / approval / area / kb / naver_no, 통과면 ok."""
    if hh is None or hh < cfg["min_households"]:
        return "drop", "households", f"세대수 {hh}"
    since = cfg.get("min_approval_date")
    if since:
        if not approval:
            return "drop", "approval", "사용승인일 모름(KB)"
        if (approval if len(approval) == 10 else approval + "-12-31") < since:
            return "drop", "approval", f"준공 {approval}"
    if not cfg.get("kb_filter", True):
        return "keep", "ok", ""
    labels, notes = [], []
    for a in cfg["areas"]:
        p = prices.get(a["label"])
        if not p:
            continue
        mid = p.get("mid")
        lo, hi = S.to_manwon(a.get("kb_min_eok")), S.to_manwon(a.get("kb_max_eok"))
        if mid is None or ((lo is None or mid >= lo) and (hi is None or mid <= hi)):
            labels.append(a["label"])
        else:
            notes.append(f"{a['label']}㎡ KB {mid / 10000:.2f}억 범위 밖")
    if not labels:
        return "drop", "kb", "; ".join(notes) or "대상 평형 없음(KB 타입)"
    return "keep", "ok", "; ".join(notes)


def run_kb(name, refresh=False, dry=False, reselect=False):
    """fixed_list 프로필은 고정 목록 단지만 KB 평형 시세(·없으면 타입)를 받는다(구 전체 훑기 없음). 고정 목록을 다시 고르는 것은
    reselect(명령 --reselect)일 때만: 구 전체를 훑어 세대수·사용승인일을 통과한 단지로 목록을 바꾼다."""
    import realestate_kb
    cfg = load_profile(name)
    if cfg.get("fixed_list") and not reselect:
        con = connect(name)
        n = con.execute("SELECT COUNT(*) FROM profile_fixed").fetchone()[0]
        con.close()
        if not n:
            raise ProfileError("고정 단지 목록이 비어 있음 — 목록을 고르려면 kb <이름> --reselect 를 직접 실행")
    locks = [S._Lock(S.TRADES_LOCK_PATH, cfg["lock_wait_sec"]), S._Lock(S.KB_LOCK_PATH, cfg["lock_wait_sec"])]
    for lk in locks:
        if not lk.acquire():
            for x in locks:
                x.release()
            print(f"다른 부동산 작업이 진행 중({os.path.basename(lk.path)}) — 잠금 대기 시간 초과로 이번 KB 단계는 건너뜀", flush=True)
            return 4
    try:
        if cfg.get("fixed_list") and not reselect:
            return _run_kb_fixed(cfg, realestate_kb, refresh)
        rc = _run_kb(cfg, realestate_kb, refresh, dry)
        if rc == 0 and cfg.get("fixed_list") and not dry:
            con = connect(name)
            n = save_fixed(con, cfg, datetime.now().strftime("%Y-%m-%d"))
            con.close()
            print(f"고정 단지 목록을 다시 고름: {n}곳", flush=True)
        return rc
    finally:
        for lk in locks:
            lk.release()


def fixed_rows(con):
    return [dict(zip(("kb_no", "lawd_cd", "name", "households", "approval_date", "selected_on"), r)) for r in
            con.execute("SELECT kb_no, lawd_cd, name, households, approval_date, selected_on FROM profile_fixed ORDER BY lawd_cd, name")]


def save_fixed(con, cfg, day):
    """세대수·사용승인일 조건을 통과한 단지(설정한 구 안)로 고정 목록을 통째로 바꾼다. 고른 단지 수."""
    rows = con.execute("""SELECT c.kb_no, c.lawd_cd, c.name, c.households, p.approval_date FROM scan_complexes c
                          JOIN profile_complexes p ON p.kb_no=c.kb_no""").fetchall()
    keep = [r for r in rows if r[1] in cfg["districts"] and stage_for(dict(cfg, kb_filter=False), r[3], r[4], {})[1] == "ok"]
    with con:
        con.execute("DELETE FROM profile_fixed")
        con.executemany("INSERT INTO profile_fixed VALUES (?,?,?,?,?,?)", [(*r, day) for r in keep])
    return len(keep)


def _run_kb_fixed(cfg, realestate_kb, refresh):
    """고정 목록 단지만: 타입(네이버 번호)이 없으면 typInfo, 평형 시세가 20시간 지났으면 mpriByType. 단지 목록·기본정보 요청 없음.
    kb_filter 가 꺼져 있으면 KB 일반가는 표의 참고 값일 뿐 거르지 않는다."""
    con = connect(cfg["profile"])
    kb = realestate_kb.KB()
    t0 = time.time()
    counts = {"list": 0, "main": 0, "type": 0, "price": 0}
    fixed = fixed_rows(con)
    try:
        with con:
            con.execute(f"UPDATE scan_complexes SET stage='drop', stage_note='고정 목록 밖' WHERE stage='keep' AND kb_no NOT IN "
                        f"({','.join('?' * len(fixed))})", [f["kb_no"] for f in fixed])
        for f in fixed:
            kb_no = f["kb_no"]
            has_types, price_at, prices = con.execute("SELECT types IS NOT NULL, price_at, kb_prices FROM scan_complexes WHERE kb_no=?",
                                                      (kb_no,)).fetchone()
            if refresh or not has_types:
                counts["type"] += 1
                tinfo, err = _kb_get(kb, realestate_kb, "/land-complex/complex/typInfo", kb_no, "타입 정보")
                if not err:
                    tinfo = tinfo or []
                    codes = [str(t.get("네이버단지코드")) for t in tinfo if t.get("네이버단지코드")]
                    types = [{"excl": t.get("전용면적"), "name": t.get("주택형타입내용"), "households": S._int(t.get("세대수"))} for t in tinfo]
                    with con:
                        con.execute("UPDATE scan_complexes SET naver_no=?, types=? WHERE kb_no=?",
                                    (max(set(codes), key=codes.count) if codes else None, json.dumps(types, ensure_ascii=False), kb_no))
            prices = json.loads(prices or "{}")
            if refresh or not S._fresh(price_at, hours=S.PRICE_TTL_HOURS):
                counts["price"] += 1
                items, err = _kb_get(kb, realestate_kb, "/land-complex/complex/mpriByType", kb_no, "평형 시세")
                if not err:
                    prices = S.kb_prices_for(cfg, items or [])
                    with con:
                        con.execute("UPDATE scan_complexes SET kb_prices=?, price_at=? WHERE kb_no=?",
                                    (json.dumps(prices, ensure_ascii=False), S._now(), kb_no))
            hh, = con.execute("SELECT households FROM scan_complexes WHERE kb_no=?", (kb_no,)).fetchone()
            st, step, note = stage_for(cfg, hh, f["approval_date"], {a["label"]: prices[a["label"]] for a in cfg["areas"] if a["label"] in prices})
            naver_no = con.execute("SELECT naver_no FROM scan_complexes WHERE kb_no=?", (kb_no,)).fetchone()[0]
            if st == "keep" and not naver_no:
                st, step, note = "drop", "naver_no", "네이버 단지 번호 없음(KB)"
            labels = [a["label"] for a in cfg["areas"]] if not cfg.get("kb_filter", True) else [a["label"] for a in cfg["areas"] if a["label"] in prices]
            _set_stage(con, kb_no, st, step, note, labels if st == "keep" else [])
    except realestate_kb.KBBlocked as e:
        print(f"KB 차단 응답으로 멈춤: {e} (요청 {kb.requests}회, {time.time() - t0:.0f}초)", flush=True)
        _write_stage_stat(cfg, {"at": S._now(), "requests": kb.requests, "seconds": round(time.time() - t0, 1), "blocked": str(e)[:200]})
        return 3
    secs = time.time() - t0
    print(f"KB 단계(고정 목록 {len(fixed)}곳) 끝: 요청 {kb.requests}회(단지 목록 {counts['list']}, 기본정보 {counts['main']}, "
          f"타입 {counts['type']}, 시세 {counts['price']}), {secs:.0f}초", flush=True)
    _write_stage_stat(cfg, {"at": S._now(), "requests": kb.requests, "seconds": round(secs, 1), "detail": counts})
    n = refresh_basis(con, cfg)
    print(f"기준가 계산: 단지 {n}개", flush=True)
    est = estimate(con, cfg)
    print(f"네이버 조회 대상 단지 {est['complexes']}개, 예상 요청 약 {est['requests']}회(상한 {cfg['max_naver_requests']}회)", flush=True)
    return 0


def _kb_get(kb, realestate_kb, path, kb_no, what):
    try:
        return kb.get(path, {"단지기본일련번호": kb_no}), None
    except realestate_kb.KBBlocked:
        raise
    except realestate_kb.KBError as e:
        print(f"  KB {kb_no} {what} 실패: {e}", flush=True)
        return None, str(e)


def _save_info(con, kb_no, m):
    legal = str(m.get("법정동코드") or "")
    with con:
        con.execute("""UPDATE scan_complexes SET households=?, build_year=?, entrance=?, dong_name=?, name=COALESCE(?, name),
                       main_at=? WHERE kb_no=?""",
                    (S._int(m.get("총세대수")), S._int(m.get("준공년")), (m.get("현관구조") or "").strip() or None,
                     m.get("읍면동명"), m.get("단지명"), S._now(), kb_no))
        con.execute("""INSERT INTO profile_complexes (kb_no, approval_date, jibun, umd_cd, umd_nm, info_at) VALUES (?,?,?,?,?,?)
                       ON CONFLICT(kb_no) DO UPDATE SET approval_date=excluded.approval_date, jibun=excluded.jibun,
                       umd_cd=excluded.umd_cd, umd_nm=excluded.umd_nm, info_at=excluded.info_at""",
                    (kb_no, _approval(m), _jibun(m), legal[5:10] if len(legal) >= 10 else None, m.get("읍면동명"), S._now()))


def _run_kb(cfg, realestate_kb, refresh, dry):
    con = connect(cfg["profile"])
    kb = realestate_kb.KB()
    t0 = time.time()
    counts = {"list": 0, "main": 0, "type": 0, "price": 0}
    try:
        for lawd, gu in cfg["districts"].items():
            seeded = 0 if refresh else _seed_from_default(con, lawd)
            r0 = kb.requests
            if not seeded:
                S._kb_dongs(kb, con, lawd, refresh)
            counts["list"] += kb.requests - r0
            rows = con.execute("SELECT kb_no, main_at, households FROM scan_complexes WHERE lawd_cd=? ORDER BY legal_cd, kb_no", (lawd,)).fetchall()
            print(f"[{gu}] 아파트 단지 {len(rows)}개({'기본 스캔 값 복사' if seeded else 'KB 단지 목록'}) (요청 누계 {kb.requests})", flush=True)
            for kb_no, main_at, hh in rows:
                info = con.execute("SELECT info_at FROM profile_complexes WHERE kb_no=?", (kb_no,)).fetchone()
                need_main = refresh or not main_at or (not (info and info[0]) and (hh or 0) >= cfg["min_households"])
                if need_main:
                    counts["main"] += 1
                    m, err = _kb_get(kb, realestate_kb, "/land-complex/complex/main", kb_no, "기본정보")
                    if err:
                        continue
                    _save_info(con, kb_no, m or {})
                hh, = con.execute("SELECT households FROM scan_complexes WHERE kb_no=?", (kb_no,)).fetchone()
                pinfo = con.execute("SELECT approval_date FROM profile_complexes WHERE kb_no=?", (kb_no,)).fetchone()
                approval = pinfo[0] if pinfo else None
                minmode = cfg.get("judge_mode") == "min_price"
                if minmode:
                    info = _complex_info(con, kb_no, lawd, approval)
                    st, step, note, flags = stage_min(cfg, info, None)
                    if st == "drop":
                        _set_stage(con, kb_no, st, step, note, [], flags)
                        continue
                else:
                    st, step, note = stage_for(cfg, hh, approval, {a["label"]: {"mid": None} for a in cfg["areas"]})
                    if step in ("households", "approval"):
                        _set_stage(con, kb_no, st, step, note, [])
                        continue
                has_types, price_at = con.execute("SELECT types IS NOT NULL, price_at FROM scan_complexes WHERE kb_no=?", (kb_no,)).fetchone()
                if refresh or not has_types:
                    counts["type"] += 1
                    tinfo, err = _kb_get(kb, realestate_kb, "/land-complex/complex/typInfo", kb_no, "타입 정보")
                    if err:
                        continue
                    tinfo = tinfo or []
                    codes = [str(t.get("네이버단지코드")) for t in tinfo if t.get("네이버단지코드")]
                    types = [{"excl": t.get("전용면적"), "name": t.get("주택형타입내용"), "households": S._int(t.get("세대수"))} for t in tinfo]
                    with con:
                        con.execute("UPDATE scan_complexes SET naver_no=?, types=? WHERE kb_no=?",
                                    (max(set(codes), key=codes.count) if codes else None, json.dumps(types, ensure_ascii=False), kb_no))
                prices = json.loads(con.execute("SELECT kb_prices FROM scan_complexes WHERE kb_no=?", (kb_no,)).fetchone()[0] or "{}")
                if refresh or not S._fresh(price_at, hours=S.PRICE_TTL_HOURS) or not all(a["label"] in prices for a in cfg["areas"] if _has_area(con, kb_no, a)):
                    counts["price"] += 1
                    items, err = _kb_get(kb, realestate_kb, "/land-complex/complex/mpriByType", kb_no, "평형 시세")
                    if err:
                        continue
                    prices = S.kb_prices_for(cfg, items or [])
                    with con:
                        con.execute("UPDATE scan_complexes SET kb_prices=?, price_at=? WHERE kb_no=?",
                                    (json.dumps(prices, ensure_ascii=False), S._now(), kb_no))
                prices = {a["label"]: prices[a["label"]] for a in cfg["areas"] if a["label"] in prices}
                flags = None
                if minmode:
                    st, step, note, flags = stage_min(cfg, info, prices)
                else:
                    st, step, note = stage_for(cfg, hh, approval, prices)
                naver_no = con.execute("SELECT naver_no FROM scan_complexes WHERE kb_no=?", (kb_no,)).fetchone()[0]
                if st == "keep" and not naver_no:
                    st, step, note = "drop", "naver_no", "네이버 단지 번호 없음(KB)"
                labels = (flags or {}).get("labels") if minmode else [a["label"] for a in cfg["areas"] if a["label"] in prices]
                _set_stage(con, kb_no, st, step, note, labels if st == "keep" else [], flags)
            print(f"  → {district_counts(con, cfg, lawd)}", flush=True)
    except realestate_kb.KBBlocked as e:
        print(f"KB 차단 응답으로 멈춤: {e} (요청 {kb.requests}회, {time.time() - t0:.0f}초)", flush=True)
        _write_stage_stat(cfg, {"at": S._now(), "requests": kb.requests, "seconds": round(time.time() - t0, 1), "blocked": str(e)[:200]})
        return 3
    secs = time.time() - t0
    print(f"KB 단계 끝: 요청 {kb.requests}회(단지 목록 {counts['list']}, 기본정보 {counts['main']}, 타입 {counts['type']}, 시세 {counts['price']}), {secs:.0f}초", flush=True)
    _write_stage_stat(cfg, {"at": S._now(), "requests": kb.requests, "seconds": round(secs, 1), "detail": counts})
    if cfg.get("judge_mode") != "min_price":
        n = refresh_basis(con, cfg)
        print(f"기준가 계산: 단지 {n}개", flush=True)
    else:
        for lawd, gu in cfg["districts"].items():
            print(f"  [{gu}] {funnel_min(con, cfg, lawd)}", flush=True)
    est = estimate(con, cfg)
    print(f"네이버 조회 대상 단지 {est['complexes']}개, 예상 요청 약 {est['requests']}회(상한 {cfg['max_naver_requests']}회)", flush=True)
    return 0


def _has_area(con, kb_no, a):
    types = json.loads(con.execute("SELECT types FROM scan_complexes WHERE kb_no=?", (kb_no,)).fetchone()[0] or "[]")
    return any(S.area_for({"areas": [a]}, t.get("excl")) for t in types)


def _set_stage(con, kb_no, st, step, note, labels, flags=None):
    with con:
        con.execute("UPDATE scan_complexes SET stage=?, stage_note=?, labels=? WHERE kb_no=?", (st, note, json.dumps(labels), kb_no))
        con.execute("INSERT INTO profile_complexes (kb_no, filter_step) VALUES (?,?) ON CONFLICT(kb_no) DO UPDATE SET filter_step=excluded.filter_step",
                    (kb_no, step))
        if flags is not None:
            con.execute("UPDATE profile_complexes SET flags=? WHERE kb_no=?", (json.dumps(flags, ensure_ascii=False), kb_no))


def _stage_stat_path(cfg):
    return os.path.join(S.CACHE_DIR, f"realestate_scan_{cfg['profile']}_kb_last.json")


def _write_stage_stat(cfg, data):
    S._write_json(_stage_stat_path(cfg), data)


def district_counts(con, cfg, lawd):
    """전체 → 세대수 → 사용승인 → KB 거르기 후(네이버 조회 대상) 단지 수."""
    rows = con.execute("""SELECT p.filter_step, COUNT(*) FROM scan_complexes c LEFT JOIN profile_complexes p ON p.kb_no=c.kb_no
                          WHERE c.lawd_cd=? GROUP BY p.filter_step""", (lawd,)).fetchall()
    by = {k: v for k, v in rows}
    total = sum(by.values())
    big = total - by.get("households", 0) - by.get(None, 0)
    since = big - by.get("approval", 0)
    kept = by.get("ok", 0)
    return {"total": total, "households": big, "approval": since, "kb": since - by.get("kb", 0), "candidates": kept}


def _norm(s):
    return re.sub(r"\s+", "", s or "")


def _base_name(s):
    """끝의 '101동~116동'·'1단지'·'(2차)' 같은 나눔 표시를 뗀 이름."""
    return re.sub(r"(\(?\d+(단지|차)?\)?|\d+동~\d+동)$", "", _norm(s))


def _lot(j):
    return (j or "").strip().split("-")[0]


def _with_split_parts(rows, names):
    """맞춘 이름과 본번이 같고 나눔 표시를 뗀 이름이 같은 국토부 단지명을 더한다(국토부가 동 범위·단지로 나눠 적은 경우)."""
    lots = {_lot(j) for nm, j in rows if nm in names}
    bases = {_base_name(n) for n in names}
    extra = sorted({nm for nm, j in rows if nm not in names and _lot(j) in lots and _base_name(nm) in bases})
    return sorted(set(names) | set(extra)), extra


def match_molit(tcon, lawd, umd_cd, jibun, kb_name):
    """(status, names, note). 같은 구·같은 법정동에서 지번이 같거나 이름이 정확히 같은 국토부 단지명이 하나면 자동 결정.
    국토부가 한 단지를 여러 이름(1단지·2단지 등)으로 나눈 경우는 모두 합친다. 그 밖에 애매하면 'check'(매칭 확인 필요)."""
    if not umd_cd:
        return "check", [], "법정동 코드 없음(KB)"
    rows = tcon.execute("SELECT DISTINCT apt_nm, jibun FROM apt_trades WHERE lawd_cd=? AND umd_cd=? AND apt_nm IS NOT NULL",
                        (lawd, umd_cd)).fetchall()
    by_jibun = sorted({nm for nm, j in rows if jibun and (j or "").strip() == jibun})
    by_name = sorted({nm for nm, _ in rows if _norm(nm) == _norm(kb_name)})
    cands = sorted(set(by_jibun) | set(by_name))
    if len(cands) == 1:
        names, extra = _with_split_parts(rows, cands)
        note = "지번 일치" if by_jibun else "이름 일치"
        return "ok", names, note + (f" + 국토부가 나눠 적은 {len(extra)}개 합침(같은 본번)" if extra else "")
    if len(cands) > 1:
        if by_jibun and set(by_name) <= set(by_jibun) and len({_base_name(n) for n in by_jibun}) == 1:
            names, extra = _with_split_parts(rows, by_jibun)
            return "ok", names, f"국토부 {len(names)}개 이름 합침(같은 지번{'·같은 본번' if extra else ''})"
        return "check", cands, "후보 여러 개: " + ", ".join(cands)
    base = _norm(kb_name)
    split = sorted({nm for nm, _ in rows if base and _norm(nm).startswith(base) and SPLIT_SUFFIX.match(_norm(nm)[len(base):])})
    if len(split) >= 2:
        return "ok", split, f"국토부 {len(split)}개 단지로 나뉨(이름) 합침"
    return "check", [], "같은 법정동에 지번·이름이 맞는 국토부 단지 없음"


def _top_n(trades, n):
    return sorted(trades, key=lambda t: (-t["amount"], t["date"]))[:n]


def compute_basis(tcon, T, tcfg, lawd, names, area, fallback_n=None, mode="peak_avg", basis_from=None, upto=None):
    """mode 'peak_avg'(기본): 아래 _peak_basis 그대로. mode 'year_max': basis_from(YYYY-MM-DD)~upto 거래 중 최고가 1건이 기준가
    (보조 기준 없음, 그 기간 거래가 없을 때만 '기준 없음'). 이때 지금까지의 고점 평균가(보조 기준 포함)는 ref 에 참고로만 남긴다."""
    peak = _peak_basis(tcon, T, tcfg, lawd, names, area, fallback_n)
    if mode != "year_max":
        return peak
    cx = {"lawd_cd": lawd, "molit_names": names}
    trades = T._area_trades(tcon, cx, area, bool(tcfg.get("exclude_direct_deals", True)), T._rgst_from(tcon, lawd))
    hi = upto or datetime.now().strftime("%Y-%m-%d")
    yr = [t for t in trades if basis_from <= t["date"] <= hi]
    top = max(yr, key=lambda t: (t["amount"], t["date"])) if yr else None
    ref = {"status": peak["status"], "avg": peak["avg"] if peak["status"] in ("ok", "fallback") else None,
           "kind": "fallback" if peak["status"] == "fallback" else ("peak" if peak["status"] == "ok" else None),
           "count": peak.get("count"), "note": peak.get("note"), "avg_trades": peak.get("avg_trades") or []}
    return {"status": "ok" if top else "none", "kind": "year_max", "note": None if top else f"{basis_from[:4]}년 거래 없음",
            "avg": top["amount"] if top else None, "count": len(yr), "window_days": None, "fallback": None,
            "period": {"from": basis_from, "to": hi}, "period_trades": len(yr), "max_trade": _slim(top),
            "peak_year": peak.get("peak_year"), "recent": peak.get("recent"), "avg_trades": [], "diag": peak.get("diag"), "ref": ref}


def _slim(t):
    return {k: t.get(k) for k in ("date", "amount", "floor", "dong", "apt_nm", "area", "registered")} if t else None


def _peak_basis(tcon, T, tcfg, lawd, names, area, fallback_n=None):
    """매물 추적과 같은 규칙: baselines.period 안 최고가 계약일 앞뒤 30일(3건 미만이면 60일) 평균, 해제·직거래 제외.

    fallback_n 이 있으면(프로필 basis_fallback_top_n) 그 규칙으로 '기준 없음'일 때 기간 안 거래 금액 상위 n건 평균을
    보조 기준(status 'fallback')으로 쓴다. 기간 안 거래가 n건 미만이면 그대로 '기준 없음'. diag 는 기준 없음 원인 확인용
    (기간 안 건수, 최고가 계약일, 앞뒤 창 안 건수)."""
    cx = {"lawd_cd": lawd, "molit_names": names}
    trades = T._area_trades(tcon, cx, area, bool(tcfg.get("exclude_direct_deals", True)), T._rgst_from(tcon, lawd))
    period = (tcfg.get("baselines") or {}).get("period")
    b = T._baseline(trades, period, tcfg, False) if period else {"status": "no_period"}
    avg = (b.get("avg") or {}) if b.get("status") == "ok" else {}
    yr = [t for t in trades if t["date"][:4] == period["from"][:4]] if period else []
    top = max(yr, key=lambda t: (t["amount"], t["date"])) if yr else None
    recent = trades[-1] if trades else None
    slim = _slim
    in_p = [t for t in trades if T._in_period(t, period)] if period else []
    pk = max(in_p, key=lambda t: (t["amount"], t["date"])) if in_p else None
    days = [int(tcfg.get("peak_window_days", 30)), int(tcfg.get("peak_window_fallback_days", 60))]
    d0 = datetime.strptime(pk["date"], "%Y-%m-%d").date() if pk else None
    diag = {"period_trades": len(in_p), "peak": slim(pk),
            "windows": {str(d): sum(1 for t in in_p if abs((datetime.strptime(t["date"], "%Y-%m-%d").date() - d0).days) <= d) if pk else 0
                        for d in days}}
    if avg.get("status") != "ok" and fallback_n and len(in_p) >= int(fallback_n):
        best = _top_n(in_p, int(fallback_n))
        return {"status": "fallback", "note": f"고점 평균가 거래 부족 → 기간 안 거래 금액 상위 {int(fallback_n)}건 평균(보조)",
                "avg": int(round(sum(t["amount"] for t in best) / len(best))), "count": len(best), "window_days": None, "fallback": None,
                "period": {"from": period["from"], "to": period.get("to")}, "period_trades": b.get("count", 0),
                "peak_year": slim(top), "recent": slim(recent), "avg_trades": [slim(t) for t in best], "diag": diag}
    return {"status": "ok" if avg.get("status") == "ok" else "none",
            "note": None if avg.get("status") == "ok" else (avg.get("note") or b.get("note") or "거래 부족"),
            "avg": avg.get("avg"), "count": avg.get("count"), "window_days": avg.get("window_days"), "fallback": avg.get("fallback"),
            "period": {"from": period["from"], "to": period.get("to")} if period else None,
            "period_trades": b.get("count", 0), "peak_year": slim(top), "recent": slim(recent),
            "avg_trades": [slim(t) for t in (avg.get("trades") or [])], "diag": diag}


def refresh_basis(con, cfg):
    """조회 대상 단지마다 국토부 단지명을 맞추고 평형별 기준가를 다시 계산해 저장한다(실거래 DB 는 읽기만)."""
    import realestate_trades as T
    tcfg = T.load_config()
    tcon = sqlite3.connect(f"file:{T.DB_PATH}?mode=ro", uri=True, timeout=30)
    n = 0
    upto = cfg.get("basis_to") or _scan_day(con)
    try:
        rows = con.execute("""SELECT c.kb_no, c.lawd_cd, c.name, p.umd_cd, p.jibun FROM scan_complexes c JOIN profile_complexes p ON p.kb_no=c.kb_no
                              WHERE c.stage='keep'""").fetchall()
        for kb_no, lawd, name, umd, jibun in rows:
            st, names, note = match_molit(tcon, lawd, umd, jibun, name)
            basis = {a["label"]: compute_basis(tcon, T, tcfg, lawd, names, a, cfg.get("basis_fallback_top_n"), cfg.get("basis_mode", "peak_avg"),
                                               cfg.get("basis_from"), upto) for a in cfg["areas"]} if st == "ok" else {}
            with con:
                con.execute("UPDATE profile_complexes SET match_status=?, molit_names=?, match_note=?, basis=?, basis_at=? WHERE kb_no=?",
                            (st, json.dumps(names, ensure_ascii=False), note, json.dumps(basis, ensure_ascii=False), S._now(), kb_no))
            n += 1
    finally:
        tcon.close()
    return n


def _scan_day(con):
    """'스캔 시점' 날짜: 가장 최근 회차(버린 회차 제외)를 시작한 날, 회차가 없으면 오늘."""
    r = con.execute("SELECT started_at FROM scan_rounds WHERE status != 'abandoned' ORDER BY id DESC LIMIT 1").fetchone()
    return (r[0] or "")[:10] if r and r[0] else datetime.now().strftime("%Y-%m-%d")


def estimate(con, cfg):
    """예상 네이버 요청: 지난번 그 단지 요청 수, 없으면 평형 목록 1 + 매물 첫 쪽 1. 구마다 홈 1회."""
    cands = S.candidates(con, cfg)
    last = {no: req for no, req in con.execute("""SELECT naver_no, requests FROM scan_results r
                                                  WHERE status='ok' AND round_id=(SELECT MAX(round_id) FROM scan_results x WHERE x.naver_no=r.naver_no AND x.status='ok')""")}
    extra = lambda c: (2 * len(c["labels"]) if cfg.get("entrance_check") and (c["entrance"] or "") != "계단식" else 0)
    req = len({c["lawd_cd"] for c in cands}) + sum(last.get(c["naver_no"]) or (2 + extra(c)) for c in cands)
    return {"complexes": len(cands), "requests": req}


def scan_complex(fl, cfg, c, track_cfg):
    """대상 평형 타입의 매매 매물을 모두 받아 같은 집 합치기·세 낀·확인 필요·저층을 매물 추적 규칙으로 붙인다(현관구조 조회 없음)."""
    import realestate_listings as L
    groups = fl.call(L.PYEONG_API.format(c["naver_no"])) or []
    want = [a for a in cfg["areas"] if a["label"] in c["labels"]]
    types = {}
    for g in groups:
        for t in g.get("pyeongTypes") or []:
            ex = t.get("exclusiveArea")
            if t.get("number") is not None and ex is not None and any(a["excl_min"] <= float(ex) <= a["excl_max"] for a in want):
                types[t["number"]] = t
    if not types:
        return [], 0, "대상 평형 타입 없음(네이버)"
    check = bool(cfg.get("entrance_check"))
    kb_stair = (c.get("entrance") or "") == "계단식"
    ents = {}
    if check:
        for no, t in types.items():
            if kb_stair:
                ents[no] = "계단식"
                continue
            d = fl.call(S.PYEONG_DETAIL_API.format(c["naver_no"], no)) or {}
            ents[no] = S.ENTRANCE_CODES.get(str(d.get("entranceType") or ""))
        types = {no: dict(t, entrance=ents[no]) for no, t in types.items()}
        corridor = [no for no, e in ents.items() if e == "복도식"]
        if corridor and len(corridor) == len(types):
            return [], 0, "대상 평형 타입 모두 복도식(네이버)"
        types = {no: t for no, t in types.items() if no not in corridor}
    raw = fl.sale_articles(c["naver_no"], list(types))
    kw, mv = track_cfg.get("tenant_keywords", []), track_cfg.get("movein_keywords", [])
    units = L.merge_units([L.parse_group(it, kw, mv) for it in raw], {}, int(track_cfg.get("low_floor_max", 3)))
    out = []
    for u in units:
        a = S.area_for(cfg, u.get("excl_area"))
        if not a:
            continue
        ent = None
        if check:
            ent, _src = S.type_entrance({"entrance": "계단식"}, u, types, c.get("entrance"))
            if ent == "복도식":
                continue
        out.append(dict(u, unit_id=f"naver-{u['rep_article_no']}", area_label=a["label"], entrance=ent, struct_check=check and ent is None))
    return out, len(units), ",".join(sorted({str(e) for e in ents.values()})) if check else ""


def run_naver(name, new=False, dry=False, only=None):
    import realestate_listings as L
    cfg = load_profile(name)
    track_cfg = S._read_json(S.TRACK_CONFIG_PATH, {})
    con = connect(name)
    cands = S.candidates(con, cfg)
    if only:
        cands = [c for c in cands if c["naver_no"] == str(only)]
    if not cands:
        print("네이버 조회 대상 단지가 없음 — kb 단계를 먼저 실행")
        return 2
    est = estimate(con, cfg)
    print(f"네이버 조회 대상 단지 {est['complexes']}개, 예상 요청 약 {est['requests']}회(상한 {cfg['max_naver_requests']}회)", flush=True)
    if est["requests"] > cfg["max_naver_requests"] and not only:
        print(f"예상 네이버 요청 {est['requests']}회가 상한 {cfg['max_naver_requests']}회를 넘어 멈춤", flush=True)
        return 2
    cfg_round = dict(cfg)
    trades_lock = S._Lock(S.TRADES_LOCK_PATH, cfg["lock_wait_sec"])
    if not trades_lock.acquire():
        print("실거래 수집이 진행 중 — 잠금 대기 시간 초과로 이번 네이버 단계는 건너뜀", flush=True)
        return 4
    try:
        return S._run_naver(L, cfg_round, track_cfg, con, cands, new, dry, scan_fn=scan_complex, notify=False,
                            kb_last_path=_stage_stat_path(cfg), condition=condition_text(cfg))
    finally:
        trades_lock.release()


def _eok(v):
    return None if v is None else round(v / 10000, 2)


def _pct(price, basis):
    return None if price is None or not basis else (price / basis - 1) * 100


def judge(cfg, area, price, basis):
    """(판정, 하락률 %) 판정: ok(충족) · undecided(호가 범위 안, 기준가 없음) · out(호가 범위 밖) · short(하락률 미달). 반올림 전 값으로."""
    lo, hi = S.to_manwon(area["price_min_eok"]), S.to_manwon(area["price_max_eok"])
    pct = _pct(price, basis)
    in_range = lo <= price <= hi
    if not in_range:
        return "out", pct
    if not basis:
        return "undecided", None
    return ("ok" if price <= basis * (1 - cfg["basis_discount"]) else "short"), pct


def _money(v):
    v = int(round(v))
    if v >= 10000:
        e, m = divmod(v, 10000)
        return f"{e}억" + (f" {m:,}만원" if m else "")
    if v and v % 1000 == 0:
        return f"{v // 1000}천만원"
    return f"{v:,}만원"


def near_kind(cfg, area, price, basis):
    """아깝게 미달 분류(반올림 전 값). ('가', 사유, 모자란 정도): 호가 범위 안, 기준가 대비 -near_pct% 이상 -할인율 미만.
    ('나', …): 기준가 대비 -할인율 이상인데 호가가 상한 초과 상한+near_over_eok 이하. 해당 없으면 None."""
    if not basis or price is None:
        return None
    lo, hi = S.to_manwon(area["price_min_eok"]), S.to_manwon(area["price_max_eok"])
    pct = _pct(price, basis)
    need = cfg["basis_discount"] * 100
    deep = price <= basis * (1 - cfg["basis_discount"])
    if lo <= price <= hi and not deep and pct <= -float(cfg["near_pct"]):
        return "가", "하락률 부족", f"하락률 {need + pct:.1f}%p 부족"
    if deep and hi < price <= hi + S.to_manwon(cfg["near_over_eok"]):
        return "나", "호가 범위 초과", f"호가 {_money(price - hi)} 초과"
    return None


def _shown_round(con):
    have = {r[1] for r in con.execute("PRAGMA table_info(scan_rounds)")}
    cols = ", ".join(c if c in have else f"NULL AS {c}" for c in
                     ("id", "started_at", "finished_at", "status", "condition_text", "message", "kb_requests", "naver_requests", "kb_seconds", "naver_seconds"))
    last = con.execute(f"SELECT {cols} FROM scan_rounds WHERE status != 'abandoned' ORDER BY id DESC LIMIT 1").fetchone()
    return dict(zip(("id", "started_at", "finished_at", "status", "condition_text", "message", "kb_requests", "naver_requests",
                     "kb_seconds", "naver_seconds"), last)) if last else None


def payload(name, con=None):
    """대시보드·MCP·시트용 결과. complexes(충족 단지, 기준가 대비 % 오름차순), undecided(하락률 판정 불가),
    near(아깝게 미달, 가·나 구분 줄마다 사유·모자란 정도), all_rows(조회 대상 단지·평형 전부)."""
    cfg = load_profile(name)
    own = con is None
    if own:
        path = db_path(name)
        if not os.path.exists(path):
            if cfg.get("judge_mode") == "min_price":
                return payload_min(cfg, None)
            return {"profile": name, "title": cfg["title"], "condition_text": condition_text(cfg), "round": None,
                    "complexes": [], "undecided": [], "near": [], "all_rows": [], "fixed": [], "fixed_selected_on": None,
                    "diff": {"prev": None, "prev_at": None, "new": [], "removed": [], "changed": [], "relisted": 0, "relisted_units": []}, "funnel": {}}
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        return _payload(cfg, con)
    finally:
        if own:
            con.close()


def _payload(cfg, con):
    if cfg.get("judge_mode") == "min_price":
        return payload_min(cfg, con)
    rnd = _shown_round(con)
    base = {"profile": cfg["profile"], "title": cfg["title"], "condition_text": condition_text(cfg), "round": rnd,
            "basis_mode": cfg.get("basis_mode", "peak_avg"), "ref_label": ref_label(cfg),
            "basis_rule": basis_rule_text(cfg), "funnel": {gu: district_counts(con, cfg, lawd) for lawd, gu in cfg["districts"].items()}}
    if not rnd:
        return dict(base, complexes=[], undecided=[], near=[], all_rows=[], fixed=[], fixed_selected_on=None,
                    diff={"prev": None, "prev_at": None, "new": [], "removed": [], "changed": [], "relisted": 0, "relisted_units": []})
    rid = rnd["id"]
    res = {no: (st, req) for no, st, req in con.execute("SELECT naver_no, status, requests FROM scan_results WHERE round_id=?", (rid,))}
    base["round"].update({"complexes_tried": len(res), "complexes_done": sum(1 for s, _ in res.values() if s == "ok")})
    rows = con.execute("""SELECT c.kb_no, c.lawd_cd, c.dong_name, c.name, c.households, c.build_year, c.naver_no, c.kb_prices, c.labels,
                                 p.approval_date, p.match_status, p.molit_names, p.match_note, p.basis
                          FROM scan_complexes c JOIN profile_complexes p ON p.kb_no=c.kb_no WHERE c.stage='keep' AND c.naver_no IS NOT NULL""").fetchall()
    kinds = {"가": f"호가 범위 안, 기준가 대비 -{cfg['near_pct']:g}% 이상 -{cfg['basis_discount'] * 100:g}% 미만",
             "나": f"기준가 대비 -{cfg['basis_discount'] * 100:g}% 이상, 호가 상한 초과 {_money(S.to_manwon(cfg['near_over_eok']))} 이내"}
    units_by = {}
    for r in con.execute("""SELECT naver_no, area_label, dong, floor_text, floor, direction, price, price_max, tenant, tenant_check, low_floor,
                                   rep_article_no, exposure_date, type_name, excl_area FROM scan_units WHERE round_id=? ORDER BY price""", (rid,)):
        units_by.setdefault((r[0], r[1]), []).append(dict(zip(("naver_no", "area_label", "dong", "floor_text", "floor", "direction", "price",
                                                                "price_max", "tenant", "check", "low", "rep_article_no", "exposure_date",
                                                                "type_name", "excl_area"), r)))
    complexes, undecided, near, all_rows = [], [], [], []
    for kb_no, lawd, dong, nm, hh, by, no, kbp, labels, appr, mst, mnames, mnote, basis in rows:
        basis = json.loads(basis or "{}")
        kbp = json.loads(kbp or "{}")
        scanned = res.get(no, (None, None))[0] == "ok"
        for a in cfg["areas"]:
            if a["label"] not in json.loads(labels or "[]"):
                continue
            b = basis.get(a["label"]) or {}
            bavg = b.get("avg") if mst == "ok" and b.get("status") in ("ok", "fallback") else None
            reason = None if bavg else ("매칭 확인 필요" if mst != "ok" else "기준 없음")
            units = []
            for u in units_by.get((no, a["label"]), []):
                verdict, pct = judge(cfg, a, u["price"], bavg)
                nk = near_kind(cfg, a, u["price"], bavg)
                units.append(dict(u, verdict=verdict, pct=pct, url=S.ARTICLE_LINK.format(u["rep_article_no"]) if u.get("rep_article_no") else None,
                                  direction_ko=DIR_KO.get(u.get("direction") or "", u.get("direction")),
                                  near_kind=nk[0] if nk else None, near_reason=nk[1] if nk else None, near_gap=nk[2] if nk else None))
            ok = [u for u in units if u["verdict"] == "ok"]
            mins = [u for u in units if u["price"] is not None]
            ref = b.get("ref") if mst == "ok" else None
            ref_avg = (ref or {}).get("avg")
            kind = None if not bavg else ("year_max" if b.get("kind") == "year_max" else ("fallback" if b.get("status") == "fallback" else "peak"))
            row = {"kb_no": kb_no, "naver_no": no, "gu": cfg["districts"].get(lawd, ""), "dong_name": dong, "name": nm, "households": hh,
                   "build_year": by, "approval_date": appr, "area_label": a["label"], "kb_mid": (kbp.get(a["label"]) or {}).get("mid"),
                   "match_status": mst, "molit_names": json.loads(mnames or "[]"), "match_note": mnote,
                   "basis": bavg, "basis_count": b.get("count"), "basis_window": b.get("window_days"), "basis_status": reason or "ok",
                   "basis_kind": kind, "basis_trade": b.get("max_trade") if kind == "year_max" else None,
                   "basis_trades": (b.get("avg_trades") or []) if bavg else [], "basis_diag": b.get("diag"),
                   "ref_basis": ref_avg, "ref_kind": (ref or {}).get("kind"), "ref_trades": (ref or {}).get("avg_trades") or [],
                   "ref_count": (ref or {}).get("count"), "has_ref": ref is not None,
                   "peak_year": b.get("peak_year"), "recent": b.get("recent"), "scanned": scanned,
                   "naver_url": S.COMPLEX_LINK.format(no), "units_total": len(units),
                   "min_all_price": min(u["price"] for u in mins) if mins else None,
                   "min_all_pct": _pct(min(u["price"] for u in mins), bavg) if mins else None,
                   "ref_min_all_pct": _pct(min(u["price"] for u in mins), ref_avg) if mins else None}
            all_rows.append(row)
            if ok:
                ten = [u["price"] for u in ok if u["tenant"]]
                complexes.append(dict(row, count=len(ok), min_price=ok[0]["price"], min_pct=_pct(ok[0]["price"], bavg),
                                      ref_min_pct=_pct(ok[0]["price"], ref_avg),
                                      tenant_min_price=min(ten) if ten else None, units=ok))
            if reason and [u for u in units if u["verdict"] == "undecided"]:
                und = [u for u in units if u["verdict"] == "undecided"]
                undecided.append(dict(row, reason=reason, count=len(und), min_price=und[0]["price"], units=und))
            for k in ("가", "나"):
                nu = [u for u in units if u["near_kind"] == k]
                if not nu:
                    continue
                best = min(nu, key=lambda u: (u["pct"], u["price"])) if k == "가" else min(nu, key=lambda u: (u["price"], u["pct"]))
                near.append(dict(row, kind=k, kind_text=kinds[k], reason=best["near_reason"], gap=best["near_gap"], count=len(nu),
                                 min_price=min(u["price"] for u in nu), best_price=best["price"], best_pct=best["pct"], units=nu))
    complexes.sort(key=lambda r: (r["min_pct"], r["min_price"]))
    near.sort(key=lambda r: (r["kind"], r["best_pct"], r["best_price"]))
    undecided.sort(key=lambda r: (r["gu"], r["name"] or ""))
    fixed = fixed_rows(con) if con.execute("SELECT name FROM sqlite_master WHERE name='profile_fixed'").fetchone() else []
    by_kb = {r["kb_no"]: r for r in all_rows}
    meta = {r[0]: r[1:] for r in con.execute("SELECT kb_no, lawd_cd, name, households, build_year, kb_prices FROM scan_complexes")}
    fx = []
    for f in fixed:
        r = by_kb.get(f["kb_no"])
        lawd, nm, hh, by, kbp = meta.get(f["kb_no"], (f["lawd_cd"], f["name"], f["households"], None, None))
        fx.append({"kb_no": f["kb_no"], "lawd_cd": lawd, "gu": cfg["districts"].get(lawd, ""), "name": nm, "households": hh, "build_year": by,
                   "kb_mid": {a["label"]: (json.loads(kbp or "{}").get(a["label"]) or {}).get("mid") for a in cfg["areas"]},
                   "scanned": bool(r and r["scanned"]), "min_price": r["min_all_price"] if r else None, "min_pct": r["min_all_pct"] if r else None,
                   "units_total": r["units_total"] if r else 0, "basis": r["basis"] if r else None, "basis_kind": r["basis_kind"] if r else None,
                   "basis_status": r["basis_status"] if r else "조회 안 함", "basis_trade": r["basis_trade"] if r else None,
                   "ref_basis": r["ref_basis"] if r else None, "ref_kind": r["ref_kind"] if r else None,
                   "ref_min_pct": r["ref_min_all_pct"] if r else None, "has_ref": bool(r and r["has_ref"])})
    order = {lawd: i for i, lawd in enumerate(cfg["districts"])}
    fx.sort(key=lambda x: (order.get(x["lawd_cd"], 99), x["name"] or ""))
    return dict(base, complexes=complexes, undecided=undecided, near=near, all_rows=all_rows, fixed=fx,
                fixed_selected_on=fixed[0]["selected_on"] if fixed else None, diff=unit_diff(con, cfg, rid))


def unit_diff(con, cfg, rid):
    """지난 완료 회차 대비 매물 변화(대상 평형 매물 전부). 두 회차 모두 정상 조회한 단지만 비교한다(조회 실패를 '빠짐'으로 보지 않음).
    매물 번호가 아니라 내용으로 맞춘다(match_units). {"prev", "prev_at", "new", "removed", "changed"(이전 → 현재 호가),
    "relisted"(층 표기만 다른 같은 매물 = 재등록 추정 건수), "relisted_units"}"""
    empty = {"prev": None, "prev_at": None, "new": [], "removed": [], "changed": [], "relisted": 0, "relisted_units": []}
    prev = S.prev_done_round(con, rid) if rid else None
    if not prev:
        return empty
    ok = lambda r: {x[0] for x in con.execute("SELECT naver_no FROM scan_results WHERE round_id=? AND status='ok'", (r,))}
    both = ok(rid) & ok(prev)
    names = {no: (cfg["districts"].get(lawd, ""), nm) for no, lawd, nm in con.execute("SELECT naver_no, lawd_cd, name FROM scan_complexes WHERE naver_no IS NOT NULL")}
    cols = ("naver_no", "unit_id", "area_label", "type_name", "excl_area", "dong", "floor_text", "floor", "direction", "price", "rep_article_no")
    get = lambda r: [dict(zip(cols, x)) for x in con.execute(f"SELECT {', '.join(cols)} FROM scan_units WHERE round_id=? ORDER BY price, unit_id", (r,)) if x[0] in both]
    m = match_units(get(prev), get(rid))
    mk = lambda u, **k: dict(u, gu=names.get(u["naver_no"], ("", ""))[0], name=names.get(u["naver_no"], ("", ""))[1],
                             url=S.ARTICLE_LINK.format(u["rep_article_no"]) if u.get("rep_article_no") else None, **k)
    order = lambda u: (u["price"], u["gu"], u["name"] or "")
    at = con.execute("SELECT finished_at FROM scan_rounds WHERE id=?", (prev,)).fetchone()[0]
    return {"prev": prev, "prev_at": at, "new": sorted((mk(u) for u in m["new"]), key=order),
            "removed": sorted((mk(u) for u in m["removed"]), key=order),
            "changed": sorted((mk(u, prev_price=o["price"], prev_floor_text=o.get("floor_text")) for o, u in m["changed"]), key=order),
            "relisted": len(m["relisted"]),
            "relisted_units": sorted((mk(u, prev_floor_text=o.get("floor_text")) for o, u in m["relisted"]), key=order)}


def _unit_key(u, *fields):
    return tuple(u.get(f) for f in ("naver_no", "dong", "type_name", "excl_area", "direction") + fields)


def _floor_key(u):
    return u.get("floor_text") or (str(u["floor"]) if u.get("floor") is not None else "")


def match_units(old, cur):
    """두 회차 매물을 번호가 아니라 내용으로 맞춘다. 단계마다 같은 조건 매물이 여러 건이면 건수로 맞춘다.
    1) 단지·동·타입·향·호가·층 표기 같음 → 변화 없음  2) 층 표기만 다름 → 같은 매물, 재등록 추정
    3) 단지·동·타입·향·층 같고 호가만 다름 → 호가 변경(이전, 현재)  4) 나머지 → 새로 들어옴 / 빠짐."""
    old, cur = list(old), list(cur)
    same, relisted, changed = [], [], []

    def pair(key, out):
        nonlocal old, cur
        pool = {}
        for i, u in enumerate(old):
            pool.setdefault(key(u), []).append(i)
        used_o, used_c = set(), set()
        for j, u in enumerate(cur):
            q = pool.get(key(u))
            if q:
                i = q.pop(0)
                used_o.add(i)
                used_c.add(j)
                out.append((old[i], u))
        old = [u for i, u in enumerate(old) if i not in used_o]
        cur = [u for j, u in enumerate(cur) if j not in used_c]

    pair(lambda u: _unit_key(u, "price") + (_floor_key(u),), same)
    pair(lambda u: _unit_key(u, "price"), relisted)
    old.sort(key=lambda u: (u.get("price") or 0))
    cur.sort(key=lambda u: (u.get("price") or 0))
    pair(lambda u: _unit_key(u) + (_floor_key(u),), changed)
    return {"same": same, "relisted": relisted, "changed": changed, "new": cur, "removed": old}


def ref_label(cfg):
    """year_max 프로필의 참고 열 이름(지금까지 쓰던 고점 평균가). peak_avg 면 None."""
    if (cfg or {}).get("basis_mode") != "year_max":
        return None
    import realestate_trades as T
    p = (T.load_config().get("baselines") or {}).get("period") or {}
    return f"{p.get('label', '')} 고점 평균가"


def basis_rule_text(cfg=None):
    import realestate_trades as T
    tcfg = T.load_config()
    p = (tcfg.get("baselines") or {}).get("period") or {}
    if (cfg or {}).get("basis_mode") == "year_max":
        lab = "·".join(f"{a['label']}㎡" for a in cfg["areas"])
        y = cfg["basis_from"][:4]
        n = cfg.get("basis_fallback_top_n")
        return (f"기준가 = 그 단지 전용 {lab}대(타입 여럿이면 모두) {cfg['basis_from']}~{cfg.get('basis_to') or '스캔 시점'} 실거래 중 최고가 1건, "
                f"해제·직거래 제외, 보조 기준 없음, {y}년 거래가 없으면 '기준 없음'. 기준가 거래의 계약일·층을 함께 적고 등기 전이면 '등기 전'"
                f"(뒤늦게 해제될 수 있음). 참고 열 '{p.get('label', '')} 고점 평균가'(최고가 계약일 앞뒤 {tcfg.get('peak_window_days', 30)}일 평균"
                + (f", 모자라면 상위 {int(n)}건 평균 보조" if n else "") + ")는 판정에 쓰지 않음")
    text = (f"기준가 = {p.get('label', '')}({p.get('from')}~{p.get('to')}) 고점 평균가: 그 기간 최고가 거래 계약일 앞뒤 "
            f"{tcfg.get('peak_window_days', 30)}일 안 거래 평균, {tcfg.get('peak_window_min_trades', 3)}건 미만이면 "
            f"{tcfg.get('peak_window_fallback_days', 60)}일")
    n = (cfg or {}).get("basis_fallback_top_n")
    if n:
        text += (f", 그래도 모자라면 보조 기준(그 기간 거래 금액 상위 {int(n)}건 평균, '보조' 표시), "
                 f"기간 안 거래가 {int(n)}건 미만이면 '기준 없음'")
    else:
        text += ", 그래도 모자라면 '기준 없음'"
    return text + ". 해제·직거래 제외"


def _floor(u):
    return u.get("floor_text") or (f"{u['floor']}층" if u.get("floor") is not None else "")


def _type(u):
    ex = u.get("excl_area")
    return f"{u.get('type_name') or ''} (전용 {ex:g}㎡)".strip() if ex is not None else (u.get("type_name") or "")


def _basis_cell(r):
    return None if r["basis"] is None else (f"{r['basis'] / 10000:.2f} 보조" if r.get("basis_kind") == "fallback" else round(r["basis"] / 10000, 2))


def _basis_trade_text(r):
    """year_max 기준가 거래: '계약일 층'(+ 등기 전)."""
    t = r.get("basis_trade")
    if not t:
        return ""
    return f"{t['date']} {t.get('floor') or '-'}층" + (" 등기 전" if t.get("registered") is False else "")


def _trades_text(ts):
    return " / ".join(f"{t['date']} {t.get('floor') or '-'}층 {t['amount'] / 10000:.2f}억" for t in ts or [])


def _reg_text(r):
    t = r.get("basis_trade") or {}
    return {True: "등기", False: "등기 전"}.get(t.get("registered"), "" if not t else "등기 정보 없음")


def _ref_cell(r):
    """참고 열(지금까지 쓰던 고점 평균가). 보조 기준이면 '보조' 표시, 없으면 '기준 없음'."""
    v = r.get("ref_basis")
    if v is None:
        return "기준 없음"
    return f"{v / 10000:.2f} 보조" if r.get("ref_kind") == "fallback" else round(v / 10000, 2)


def _basis_trades_text(r):
    return " / ".join(f"{t['date']} {t.get('floor') or '-'}층 {t['amount'] / 10000:.2f}억" for t in r.get("basis_trades") or [])


def _sheet_values(cfg, p):
    e = _eok
    pc = lambda v: None if v is None else round(v, 1)
    head = ["구", "동", "단지명", "세대수", "준공연도", "KB 일반가(억)", "기준가(억)", "기준가 거래 건수", "2026년 최고가(억)", "최고가 계약월",
            "충족 매물 수", "최저 호가(억)", "기준가 대비(%)", "세 낀 매물 최저 호가(억)", "최근 실거래(억)", "최근 실거래 일자", "네이버 단지 링크",
            "보조 기준에 쓴 거래(계약일 층 금액)"]
    cx = [head] + [[r["gu"], r["dong_name"], r["name"], r["households"], r["build_year"], e(r["kb_mid"]), _basis_cell(r), r["basis_count"],
                    e((r["peak_year"] or {}).get("amount")), ((r["peak_year"] or {}).get("date") or "")[:7], r["count"], e(r["min_price"]),
                    pc(r["min_pct"]), e(r["tenant_min_price"]), e((r["recent"] or {}).get("amount")), (r["recent"] or {}).get("date"),
                    r["naver_url"], _basis_trades_text(r) if r.get("basis_kind") == "fallback" else ""] for r in p["complexes"]]
    ym = cfg.get("basis_mode") == "year_max"
    if ym:
        rl = f"참고: {p.get('ref_label') or '고점 평균가'}(억)"
        head = ["구", "동", "단지명", "세대수", "준공연도", "KB 일반가(억)", "기준가(억)", "기준가 거래(계약일 층)", "등기",
                "충족 매물 수", "최저 호가(억)", "기준가 대비(%)", "세 낀 매물 최저 호가(억)", "최근 실거래(억)", "최근 실거래 일자",
                rl, "참고 대비(%)", "네이버 단지 링크"]
        cx = [head] + [[r["gu"], r["dong_name"], r["name"], r["households"], r["build_year"], e(r["kb_mid"]), e(r["basis"]),
                        _basis_trade_text(r), _reg_text(r), r["count"], e(r["min_price"]), pc(r["min_pct"]), e(r["tenant_min_price"]),
                        e((r["recent"] or {}).get("amount")), (r["recent"] or {}).get("date"), _ref_cell(r), pc(r.get("ref_min_pct")),
                        r["naver_url"]] for r in p["complexes"]]
    if not p["complexes"]:
        cx.append(["충족 단지 없음"])
    uh = ["구", "단지명", "타입", "동", "층", "향", "호가(억)", "기준가(억)", "기준가 대비(%)", "세 낀", "딱지", "최초 등록(묶음 기준)", "매물 링크"]
    if ym:
        uh = uh[:8] + ["기준가 거래(계약일 층)"] + uh[8:] + [rl]
    tags = lambda u: ", ".join(x for x in ("저층" if u["low"] else "", "확인 필요" if u["check"] else "") if x)
    us = [uh]
    for r in p["complexes"]:
        for u in r["units"]:
            row = [r["gu"], r["name"], _type(u), u["dong"], _floor(u), u["direction_ko"], e(u["price"]), _basis_cell(r), pc(u["pct"]),
                   "세 낀" if u["tenant"] else "일반", tags(u), u["exposure_date"], u["url"]]
            us.append(row[:8] + [_basis_trade_text(r)] + row[8:] + [_ref_cell(r)] if ym else row)
    if len(us) == 1:
        us.append(["충족 매물 없음"])
    nh = ["구분", "구", "단지명", "미달 사유", "모자란 정도", "타입", "동", "층", "향", "호가(억)", "기준가(억)", "기준가 대비(%)",
          "세 낀", "딱지", "매물 링크", "보조 기준에 쓴 거래(계약일 층 금액)"]
    if ym:
        nh = nh[:11] + ["기준가 거래(계약일 층)"] + nh[11:15] + [rl]
    ns = [nh]
    for r in p["near"]:
        for u in r["units"]:
            row = [f"{r['kind']}) {r['kind_text']}", r["gu"], r["name"], u["near_reason"], u["near_gap"], _type(u), u["dong"], _floor(u),
                   u["direction_ko"], e(u["price"]), _basis_cell(r), pc(u["pct"]), "세 낀" if u["tenant"] else "일반", tags(u), u["url"],
                   _basis_trades_text(r) if r.get("basis_kind") == "fallback" else ""]
            ns.append(row[:11] + [_basis_trade_text(r)] + row[11:15] + [_ref_cell(r)] if ym else row)
    if len(ns) == 1:
        ns.append(["아깝게 미달 매물 없음"])
    rnd = p["round"] or {}
    info = [["항목", "내용"], ["스캔 일시", rnd.get("finished_at") or rnd.get("started_at") or ""], ["회차 상태", rnd.get("status") or ""],
            ["조건", p["condition_text"]], ["판정", f"전용 {', '.join(a['label'] for a in cfg['areas'])}㎡ 매물이 호가 범위 안이고 "
                                                 f"호가 ≤ 기준가 × {1 - cfg['basis_discount']:g} 이면 충족(반올림 전 값으로 판정)"],
            ["아깝게 미달", f"가) 호가 범위 안, 기준가 대비 -{cfg['near_pct']:g}% 이상 -{cfg['basis_discount'] * 100:g}% 미만 / "
                         f"나) 기준가 대비 -{cfg['basis_discount'] * 100:g}% 이상, 호가가 상한 초과 {_money(S.to_manwon(cfg['near_over_eok']))} 이내"],
            ["기준가 정의", p["basis_rule"]],
            *([["등기 전", "기준가 거래가 등기 전이면 '등기 전'. 최고가 1건은 뒤늦게 해제될 수 있어 다음 회차에 기준가가 바뀔 수 있음"]] if ym else []),
            ["자료 출처", "단지·세대수·사용승인일·KB 일반가: KB부동산(api.kbland.kr 비공식) / 실거래: 국토교통부 아파트 매매 실거래가 / "
                      "매물: 네이버 부동산(fin.land.naver.com)"],
            ["같은 집·세 낀·딱지", "같은 집 합치기·세 낀 매물(설명 키워드)·확인 필요(입주 가능 표기)·저층 딱지는 매물 추적과 같은 규칙"], [],
            [f"참고: {p.get('ref_label')}에 보조 기준(상위 거래 평균)을 쓴 단지 — 판정에 쓰지 않음"] if ym else ["보조 기준을 쓴 단지"],
            ["구", "단지명", "평형", "보조 기준가(억)", "쓴 거래(계약일 층 금액)", "기간 안 거래 수", "최고가 계약일", "앞뒤 30일 건수", "앞뒤 60일 건수"]]
    fb = [r for r in p.get("all_rows") or [] if (r.get("ref_kind") if ym else r.get("basis_kind")) == "fallback"]
    for r in fb:
        d = r.get("basis_diag") or {}
        w = d.get("windows") or {}
        info.append([r["gu"], r["name"], f"{r['area_label']}㎡", e(r["ref_basis"] if ym else r["basis"]),
                     _trades_text(r.get("ref_trades")) if ym else _basis_trades_text(r), d.get("period_trades"),
                     (d.get("peak") or {}).get("date"), w.get("30"), w.get("60")])
    if not fb:
        info.append(["없음"])
    info += [[], ["하락률 판정 불가 단지"],
             ["구", "단지명", "사유", "호가 범위 안 매물 수", "최저 호가(억)", "기간 안 거래 수", "최고가 계약일", "앞뒤 30일 건수", "앞뒤 60일 건수",
              "국토부 매칭 메모", "네이버 단지 링크"]]
    for r in p["undecided"]:
        d = r.get("basis_diag") or {}
        w = d.get("windows") or {}
        info.append([r["gu"], r["name"], r["reason"], r["count"], e(r["min_price"]), d.get("period_trades"), (d.get("peak") or {}).get("date"),
                     w.get("30"), w.get("60"), r["match_note"] or "", r["naver_url"]])
    if not p["undecided"]:
        info.append(["없음"])
    if p.get("fixed"):
        lab = cfg["areas"][0]["label"]
        info += [[], [f"고정 단지 목록 {len(p['fixed'])}곳", f"목록을 고른 날짜 {p.get('fixed_selected_on') or ''}",
                      "세대수·사용승인일 조건으로 한 번 고른 목록. 매주 이 단지 전부의 매물을 받는다(KB 일반가는 참고만)"],
                 ["구", "단지명", "세대수", "준공연도", f"KB {lab}㎡ 일반가(억)", f"{lab}㎡ 최저 호가(억)", "기준가(억)", "최저 호가 기준가 대비(%)",
                  f"{lab}㎡ 매물 수", "비고"] + (["기준가 거래(계약일 층)", "등기", rl, "참고 대비(%)"] if ym else [])]
        for f in p["fixed"]:
            info.append([f["gu"], f["name"], f["households"], f["build_year"], e(f["kb_mid"].get(lab)), e(f["min_price"]),
                         _basis_cell(f) if f["basis"] is not None else "기준 없음", pc(f["min_pct"]), f["units_total"],
                         "" if f["scanned"] else "이번 회차 조회 안 됨"]
                        + ([_basis_trade_text(f), _reg_text(f), _ref_cell(f), pc(f.get("ref_min_pct"))] if ym else []))
    dd = p.get("diff") or {}
    info += [[], ["지난주 대비", f"비교 회차: {dd.get('prev_at') or '없음(첫 회차)'}",
                  "두 회차 모두 정상 조회한 단지의 대상 평형 매물만 비교. 매물 번호가 아니라 단지·동·타입·향·호가(·층)로 맞춤: "
                  "모두 같으면 변화 없음, 층 표기만 다르면 재등록 추정(건수만), 층까지 같고 호가만 다르면 호가 바뀜"]]
    dh = ["구분", "구", "단지명", "타입", "동", "층", "이전 호가(억)", "현재 호가(억)", "매물 링크"]
    info.append(dh)
    for k, label in (("new", "새로 들어옴"), ("removed", "빠짐"), ("changed", "호가 바뀜")):
        for u in dd.get(k) or []:
            prev = u.get("prev_price") if k == "changed" else (u["price"] if k == "removed" else None)
            now = None if k == "removed" else u["price"]
            info.append([label, u["gu"], u["name"], _type(u), u["dong"], u.get("floor_text") or "", e(prev), e(now), u.get("url")])
    if not any(dd.get(k) for k in ("new", "removed", "changed")):
        info.append(["변화 없음" if dd.get("prev") else "비교할 지난 회차 없음"])
    if dd.get("prev"):
        info.append(["재등록 추정", f"{dd.get('relisted') or 0}건", "층 표기만 다른 같은 매물(중개사가 내렸다 다시 올린 것으로 추정). 변화로 세지 않음"])
    return {"후보 단지": cx, "충족 매물": us, "아깝게 미달": ns, "조건·기준": info}


def _gc():
    import gspread
    key = os.path.join(S._BD, "portfolio-sync-key.json")
    if not os.path.exists(key):
        raise ProfileError("portfolio-sync-key.json 없음")
    return gspread.service_account(filename=key)


def _env_set(name, value):
    path = os.path.join(S._BD, ".env")
    with open(path, "r", encoding="utf-8") as f:
        lines = f.read().splitlines()
    if any(l.split("=", 1)[0].strip() == name for l in lines):
        return False
    with open(path, "a", encoding="utf-8") as f:
        f.write(("" if not lines or lines[-1] == "" else "\n") + f"{name}={value}\n")
    return True


def _owner_email(gc):
    sid = os.getenv("REALESTATE_SHEET_ID", "").strip()
    if not sid:
        return None
    for p in gc.open_by_key(sid).list_permissions():
        if p.get("role") == "owner" and p.get("emailAddress"):
            return p["emailAddress"]
    return None


def ensure_sheet(cfg):
    """(시트 ID, 새로 만들었는지). 없으면 서비스 계정으로 만들고 기존 부동산 시트 소유자에게 편집 공유, 링크 보기 공개."""
    from dotenv import load_dotenv
    load_dotenv(os.path.join(S._BD, ".env"), override=True)
    env = cfg.get("sheet_env")
    if not env:
        raise ProfileError("프로필에 sheet_env 가 없음")
    sid = os.getenv(env, "").strip()
    protected = {os.getenv(k, "").strip() for k in ("REALESTATE_SHEET_ID", "HOLDINGS_SHEET_ID")} - {""}
    if sid:
        if sid in protected:
            raise ProfileError(f"{env} 가 기존 부동산 시트나 투자총괄표와 같음 — 쓰지 않음")
        return sid, False
    gc = _gc()
    owner = _owner_email(gc)
    sh = gc.create(cfg.get("sheet_title") or cfg["title"])
    if owner:
        sh.share(owner, perm_type="user", role="writer", notify=False)
    sh.share(None, perm_type="anyone", role="reader")
    _env_set(env, sh.id)
    os.environ[env] = sh.id
    return sh.id, True


def write_sheet(cfg, p):
    """시트의 SHEET_TABS 탭만 통째로 바꾼다. 다른 탭은 건드리지 않는다(처음 만든 시트의 기본 탭과 내용 없는 '시트1'만 지움)."""
    sid, created = ensure_sheet(cfg)
    sh = _gc().open_by_key(sid)
    data = _sheet_values(cfg, p)
    existing = {ws.title: ws for ws in sh.worksheets()}
    for title in SHEET_TABS:
        values = data[title]
        ncols = max(len(r) for r in values)
        values = [[("" if v is None else v) for v in r] + [""] * (ncols - len(r)) for r in values]
        ws = existing.get(title)
        if ws is None:
            ws = sh.add_worksheet(title=title, rows=len(values) + 10, cols=ncols)
        else:
            ws.clear()
            ws.resize(rows=len(values) + 10, cols=ncols)
        ws.update(values=values, range_name="A1", value_input_option="RAW")
        ws.freeze(rows=1)
    for t, ws in existing.items():
        if t in SHEET_TABS or len(sh.worksheets()) <= 1:
            continue
        if created or (t in ("시트1", "Sheet1") and not any(any(c for c in r) for r in ws.get_all_values())):
            sh.del_worksheet(ws)
    return sid, created


def write_failure_line(cfg, when, reason):
    """실패·멈춘 주: 시트는 지우지 않고 '조건·기준' 탭 맨 위에 실패 일시·사유 한 줄만 넣는다."""
    sid, _ = ensure_sheet(cfg)
    ws = _gc().open_by_key(sid).worksheet("조건·기준")
    ws.insert_row(["스캔 실패", when, reason[:300], "아래는 지난 결과 그대로"], index=1, value_input_option="RAW")


def failure_text(cfg, when, reason, sheet_note):
    return "\n".join([f"[부동산] {cfg['title']} 스캔 실패", f"일시 {when}", f"사유 {reason}", sheet_note])


def diff_text(p):
    dd = p.get("diff") or {}
    if not dd.get("prev"):
        return "지난주 대비: 비교할 지난 회차 없음"
    line = (f"지난주 대비 매물: 새로 {len(dd['new'])} · 빠짐 {len(dd['removed'])} · 호가 바뀜 {len(dd['changed'])}"
            + (f" · 재등록 추정 {dd.get('relisted') or 0}(변화로 안 셈)" if dd.get("relisted") else ""))
    hi = max(S.to_manwon(a["price_max_eok"]) + S.to_manwon(p.get("near_over_eok", 0.5)) for a in p.get("areas") or [{"price_max_eok": 0}])
    picks = [u for u in dd["new"] if u["price"] <= hi][:3]
    picks += [u for u in dd["changed"] if u["price"] < u["prev_price"] and u["price"] <= hi][:3]
    for u in picks:
        was = f"{u['prev_price'] / 10000:.2f}억 → " if u.get("prev_price") else "새 매물 "
        line += f"\n· {u['gu'].replace('구', '')} {u['name']} {u.get('type_name') or ''} {u.get('floor_text') or ''} {was}{u['price'] / 10000:.2f}억"
    return line


def summary_text(cfg, p, sheet_note=""):
    rnd = p["round"] or {}
    st = {"done": "완료", "paused": "멈춤(다음 실행에서 이어받음)", "blocked": "차단 응답으로 멈춤", "running": "진행 중"}.get(rnd.get("status"), rnd.get("status"))
    near_n = len({(r["naver_no"], r["area_label"]) for r in p["near"]})
    lines = [f"[부동산] {cfg['title']} 스캔 {st} — 충족 {len(p['complexes'])}곳 · 아깝게 미달 {near_n}곳", p["condition_text"]]
    for r in p["complexes"][:10]:
        lines.append(f"· {r['gu'].replace('구', '')} {r['name']} 최저 {r['min_price'] / 10000:.2f}억 (기준가 대비 {r['min_pct']:.1f}%, {r['count']}건)")
    for k in ("가", "나"):
        rows = [r for r in p["near"] if r["kind"] == k]
        if rows:
            lines.append(f"아깝게 미달 {k}) {len(rows)}곳: " + ", ".join(
                f"{r['name']} {r['best_price'] / 10000:.2f}억({r['best_pct']:.1f}%, {r['gap']})" for r in rows[:6]))
    if p["undecided"]:
        lines.append(f"하락률 판정 불가 {len(p['undecided'])}곳: " + ", ".join(r["name"] for r in p["undecided"][:8]))
    if "diff" in p:
        lines.append(diff_text(dict(p, areas=cfg["areas"], near_over_eok=cfg["near_over_eok"])))
    if rnd.get("message"):
        lines.append(f"메모: {rnd['message']}")
    lines.append(f"요청 KB {rnd.get('kb_requests') if rnd.get('kb_requests') is not None else '-'}회 · 네이버 {rnd.get('naver_requests') or 0}회")
    if sheet_note:
        lines.append(sheet_note)
    lines.append("대시보드 '부동산 매물 추적' 탭의 카드에서 확인")
    return "\n".join(lines)


def run_report(name, no_sheet=False, no_telegram=False, fail_reason=None):
    """기준가를 다시 계산하고 시트·텔레그램. 회차가 완료가 아니거나 fail_reason(예약 스크립트가 단계 실패를 넘김)이 있으면
    시트는 지난 결과를 두고 '조건·기준' 맨 위에 실패 줄만 넣고, 텔레그램은 실패 알림 1건."""
    cfg = load_profile(name)
    minmode = cfg.get("judge_mode") == "min_price"
    con = connect(name)
    try:
        if not minmode:
            refresh_basis(con, cfg)
        p = _payload(cfg, con)
    finally:
        con.close()
    rnd = p["round"] or {}
    if not fail_reason and rnd.get("status") != "done":
        fail_reason = f"회차 상태 {rnd.get('status') or '없음'}" + (f": {rnd['message']}" if rnd.get("message") else "")
    if fail_reason:
        when = datetime.now().strftime("%Y-%m-%d %H:%M")
        sheet_note = "시트: 지난 결과 유지" if cfg.get("sheet_env") else "시트 없음(카드만)"
        if not no_sheet and cfg.get("sheet_env"):
            try:
                write_failure_line(cfg, when, fail_reason)
                sheet_note += ", '조건·기준' 맨 위에 실패 줄 추가"
            except Exception as e:
                sheet_note += f"(실패 줄 쓰기 실패: {type(e).__name__})"
        print(f"실패 처리: {fail_reason} · {sheet_note}", flush=True)
        if not no_telegram:
            import realestate_trades as T
            T.tg_send(failure_text(cfg, when, fail_reason, sheet_note))
        return 1
    sheet_note = ""
    if minmode:
        unhidden = unhide_matched(cfg, p)
        n = len({r["naver_no"] for r in p["complexes"]})
        print(f"충족 {n}곳(평형 {len(p['complexes'])}줄), 아깝게 제외 {len(p['near'])}줄, 커뮤니티 확인 필요 {len(p['community'])}줄, "
              f"공공택지 의심 {len(p['public_suspect'])}곳, 숨김에서 꺼냄 {', '.join(unhidden) or '없음'}", flush=True)
        if not no_telegram:
            import realestate_trades as T
            T.tg_send(summary_text_min(cfg, p, unhidden))
        return 0
    if not no_sheet:
        try:
            sid, created = write_sheet(cfg, p)
            sheet_note = "시트 갱신 완료(4개 탭)"
            print(f"시트 갱신 {'(새로 만듦) ' if created else ''}탭 {', '.join(SHEET_TABS)}", flush=True)
        except Exception as e:
            sheet_note = f"시트 갱신 실패: {type(e).__name__}: {str(e)[:160]}"
            print(sheet_note, flush=True)
    print(f"충족 {len(p['complexes'])}곳, 판정 불가 {len(p['undecided'])}곳, 아깝게 미달 {len(p['near'])}줄", flush=True)
    if not no_telegram:
        import realestate_trades as T
        T.tg_send(summary_text(cfg, p, sheet_note))
    return 0


def condition_text_min(cfg):
    """judge_mode min_price 조건 문구."""
    gu = "·".join(v.replace("구", "") for v in cfg["districts"].values())
    labs = "·".join(a["label"] for a in sorted(cfg["areas"], key=lambda a: a["excl_min"]))
    a0 = cfg["areas"][0]
    text = (f"{gu} · {cfg['min_households']:,}세대 이상 · {labs}㎡ 단지·평형별 최저 호가 {a0['price_min_eok']:g}~{a0['price_max_eok']:g}억")
    since = cfg.get("approval_by_district") or {}
    if since:
        gs = "·".join(cfg["districts"].get(l, l).replace("구", "") for l in since)
        text += f" · {gs} {min(since.values())[:4]}년 이후 준공"
    if cfg.get("entrance_check"):
        text += " · 복도식 제외"
    if cfg.get("legal_dongs"):
        text += " · 입지(법정동) 거르기"
    return text


def _complex_info(con, kb_no, lawd, approval):
    hh, dong, name, ent = con.execute("SELECT households, dong_name, name, entrance FROM scan_complexes WHERE kb_no=?", (kb_no,)).fetchone()
    umd = con.execute("SELECT umd_nm FROM profile_complexes WHERE kb_no=?", (kb_no,)).fetchone()
    return {"hh": hh, "dong": dong or (umd[0] if umd else None), "name": name, "entrance": ent, "lawd": lawd, "approval": approval}


def location_of(cfg, lawd, dong):
    """법정동 입지: 'ok'(통과 목록), 'deny'(제외 목록), 'check'(두 목록에 없음 → 입지 확인 필요). 설정이 없으면 'ok'."""
    ld = cfg.get("legal_dongs")
    if not ld:
        return "ok"
    d = _norm(dong)
    if d and d in {_norm(x) for x in (ld.get("deny") or {}).get(lawd, [])}:
        return "deny"
    allow = {_norm(x) for x in (ld.get("allow") or {}).get(lawd, [])}
    if "*" in allow or (d and d in allow):
        return "ok"
    return "check"


def stage_min(cfg, info, prices):
    """judge_mode min_price 의 단지 거르기. (stage, filter_step, note, flags). prices 가 None 이면 KB 시세 앞 단계까지만.
    순서: 세대수 → 공공택지(이름 목록·키워드) → 입지(법정동) → 연식(구별, 미달이면 커뮤니티 확인 필요 표시만) → 단지 전체 복도식(KB) → KB 일반가."""
    flags = {"location": None, "community": False, "labels": []}
    hh, name = info["hh"], info["name"] or ""
    if hh is None or hh < cfg["min_households"]:
        return "drop", "households", f"세대수 {hh}", flags
    if _norm(name) in {_norm(x) for x in cfg.get("exclude_names") or []}:
        return "drop", "public_known", "공공택지(제외 목록)", flags
    kw = [k for k in cfg.get("public_keywords") or [] if k and k in name]
    if kw:
        return "drop", "public_suspect", f"공공택지 의심({', '.join(kw)})", flags
    loc = location_of(cfg, info["lawd"], info["dong"])
    if loc == "deny":
        return "drop", "location", f"입지 제외({info['dong']})", flags
    flags["location"] = loc
    note = []
    since = (cfg.get("approval_by_district") or {}).get(info["lawd"])
    ap = info.get("approval")
    if since and (not ap or (ap if len(ap) == 10 else ap + "-12-31") < since):
        flags["community"] = True
        note.append(f"준공 {ap or '모름'} — 커뮤니티 확인 필요")
    if (info.get("entrance") or "").strip() == "복도식":
        return "drop", "entrance", "단지 전체 복도식(KB)", flags
    if prices is None:
        return "keep", "pre", "; ".join(note), flags
    st, step, kb_note = stage_for(dict(cfg, min_approval_date=None, kb_filter=True), hh, ap, prices)
    if st == "drop":
        return st, step, kb_note, flags
    flags["labels"] = [a["label"] for a in cfg["areas"] if a["label"] in prices and _kb_in(a, prices[a["label"]])]
    return "keep", "ok", "; ".join(note + ([kb_note] if kb_note else [])), flags


def _kb_in(a, p):
    mid = (p or {}).get("mid")
    lo, hi = S.to_manwon(a.get("kb_min_eok")), S.to_manwon(a.get("kb_max_eok"))
    return mid is None or ((lo is None or mid >= lo) and (hi is None or mid <= hi))


def _flags(v):
    try:
        return json.loads(v) if v else {}
    except ValueError:
        return {}


def funnel_min(con, cfg, lawd, satisfied=None):
    """구별 단지 수: 전체 → 1,000세대 이상 → 입지·공공택지·연식 통과(커뮤니티 확인 필요는 따로) → KB 거르기 후 → 충족."""
    rows = con.execute("""SELECT p.filter_step, p.flags FROM scan_complexes c LEFT JOIN profile_complexes p ON p.kb_no=c.kb_no
                          WHERE c.lawd_cd=?""", (lawd,)).fetchall()
    gone = {None, "households", "public_known", "public_suspect", "location"}
    big = [r for r in rows if r[0] not in (None, "households")]
    rest = [r for r in rows if r[0] not in gone]
    comm = [r for r in rest if _flags(r[1]).get("community")]
    pre = [r for r in rest if not _flags(r[1]).get("community")]
    kb = [r for r in pre if r[0] == "ok"]
    out = {"total": len(rows), "households": len(big),
           "public": sum(1 for r in rows if r[0] in ("public_known", "public_suspect")),
           "location_out": sum(1 for r in rows if r[0] == "location"), "pre": len(pre), "community": len(comm), "kb": len(kb)}
    if satisfied is not None:
        out["satisfied"] = satisfied
    return out


def judge_min(cfg, area, prices):
    """최저 호가 판정. ('ok'|'near'|'out', kind, gap). near 가: 최저 호가 < 하한이지만 범위 안 매물 있음, 나: 상한 < 최저 ≤ 상한 + near_over_eok."""
    if not prices:
        return "none", None, None
    lo, hi = S.to_manwon(area["price_min_eok"]), S.to_manwon(area["price_max_eok"])
    mn = min(prices)
    if lo <= mn <= hi:
        return "ok", None, None
    if mn < lo:
        n = sum(1 for p in prices if lo <= p <= hi)
        return ("near", "가", f"최저 {_money(mn)} — 범위 안 매물 {n}건") if n else ("out", None, None)
    if mn <= hi + S.to_manwon(cfg["near_over_eok"]):
        return "near", "나", f"상한 {_money(mn - hi)} 초과"
    return "out", None, None


def payload_min(cfg, con, rid=None):
    """judge_mode min_price 결과. complexes(충족 단지·평형, 카드에 합치는 줄), near(아깝게 제외 가·나), community(커뮤니티 확인 필요),
    public_suspect(공공택지 의심), location_check(입지 확인 필요인 충족 줄), not_scanned, funnel."""
    base = {"profile": cfg["profile"], "title": cfg["title"], "condition_text": condition_text(cfg), "judge_mode": "min_price",
            "card_tag": cfg.get("card_tag"), "round": None, "complexes": [], "near": [], "community": [], "public_suspect": [],
            "location_check": [], "not_scanned": [], "all_rows": [], "funnel": {},
            "near_text": {"가": f"최저 호가가 하한 미만이지만 범위 안 매물이 있음",
                          "나": f"최저 호가가 상한 초과 {_money(S.to_manwon(cfg['near_over_eok']))} 이내"}}
    if con is None:
        return base
    rnd = _shown_round(con) if rid is None else None
    if rid is not None:
        row = con.execute("SELECT id, started_at, finished_at, status, condition_text, message, kb_requests, naver_requests, kb_seconds, naver_seconds "
                          "FROM scan_rounds WHERE id=?", (rid,)).fetchone()
        rnd = dict(zip(("id", "started_at", "finished_at", "status", "condition_text", "message", "kb_requests", "naver_requests",
                        "kb_seconds", "naver_seconds"), row)) if row else None
    base["public_suspect"] = [{"gu": cfg["districts"].get(l, ""), "dong_name": d, "name": n, "households": h, "build_year": b, "note": note}
                              for l, d, n, h, b, note in con.execute(
                                  """SELECT c.lawd_cd, c.dong_name, c.name, c.households, c.build_year, c.stage_note FROM scan_complexes c
                                     JOIN profile_complexes p ON p.kb_no=c.kb_no WHERE p.filter_step='public_suspect' ORDER BY c.lawd_cd, c.name""")
                              if l in cfg["districts"]]
    if not rnd:
        base["funnel"] = {gu: funnel_min(con, cfg, lawd) for lawd, gu in cfg["districts"].items()}
        return base
    rid = rnd["id"]
    res = {no: (st, at) for no, st, at in con.execute("SELECT naver_no, status, fetched_at FROM scan_results WHERE round_id=?", (rid,))}
    rnd.update({"complexes_tried": len(res), "complexes_done": sum(1 for st, _ in res.values() if st == "ok")})
    units_by = {}
    for r in con.execute("""SELECT naver_no, area_label, dong, floor_text, floor, direction, price, price_max, tenant, tenant_check, low_floor,
                                   struct_check, entrance, rep_article_no, exposure_date, type_name, excl_area FROM scan_units WHERE round_id=?
                            ORDER BY price, dong, floor""", (rid,)):
        u = dict(zip(("naver_no", "area_label", "dong", "floor_text", "floor", "direction", "price", "price_max", "tenant", "check", "low",
                      "struct_check", "entrance", "rep_article_no", "exposure_date", "type_name", "excl_area"), r))
        u.update(tenant=bool(u["tenant"]), check=bool(u["check"]), low=bool(u["low"]), struct_check=bool(u["struct_check"]),
                 url=S.ARTICLE_LINK.format(u["rep_article_no"]) if u.get("rep_article_no") else None,
                 direction_ko=DIR_KO.get(u.get("direction") or "", u.get("direction")))
        units_by.setdefault((r[0], r[1]), []).append(u)
    rows = con.execute("""SELECT c.kb_no, c.lawd_cd, c.dong_name, c.name, c.households, c.build_year, c.naver_no, c.kb_prices, c.labels, c.entrance,
                                 p.approval_date, p.flags
                          FROM scan_complexes c JOIN profile_complexes p ON p.kb_no=c.kb_no WHERE c.stage='keep' AND c.naver_no IS NOT NULL""").fetchall()
    out = {"complexes": [], "near": [], "community": [], "not_scanned": [], "all_rows": []}
    seen = set()
    for kb_no, lawd, dong, nm, hh, by, no, kbp, labels, ent, appr, fl in rows:
        if lawd not in cfg["districts"] or no in seen:
            continue
        seen.add(no)
        fl = _flags(fl)
        kbp = json.loads(kbp or "{}")
        st, at = res.get(no, (None, None))
        if st != "ok":
            out["not_scanned"].append({"gu": cfg["districts"][lawd], "name": nm, "naver_no": no, "status": st or "조회 안 함"})
            continue
        for a in cfg["areas"]:
            if a["label"] not in json.loads(labels or "[]"):
                continue
            us = units_by.get((no, a["label"]), [])
            prices = [u["price"] for u in us]
            verdict, kind, gap = judge_min(cfg, a, prices)
            ten = [u["price"] for u in us if u["tenant"]]
            r = {"kb_no": kb_no, "naver_no": no, "lawd_cd": lawd, "gu": cfg["districts"][lawd], "dong_name": dong, "name": nm, "households": hh,
                 "build_year": by, "approval_date": appr, "area_label": a["label"], "kb_mid": (kbp.get(a["label"]) or {}).get("mid"),
                 "kb_entrance": ent, "location": fl.get("location"), "loc_check": fl.get("location") == "check",
                 "community": bool(fl.get("community")), "count": len(us), "units_total": len(us),
                 "min_price": min(prices) if prices else None, "tenant_min_price": min(ten) if ten else None,
                 "struct_check": any(u["struct_check"] for u in us), "low_min": bool(us and us[0]["low"]),
                 "verdict": verdict, "kind": kind, "gap": gap, "units": us, "naver_url": S.COMPLEX_LINK.format(no), "fetched_at": at}
            out["all_rows"].append(r)
            if r["community"]:
                out["community"].append(r)
            elif verdict == "ok":
                out["complexes"].append(r)
            elif verdict == "near":
                out["near"].append(r)
    out["complexes"].sort(key=lambda r: (r["min_price"], float(r["area_label"]), r["name"] or ""))
    out["near"].sort(key=lambda r: (r["kind"], r["min_price"], r["name"] or ""))
    out["community"].sort(key=lambda r: (r["gu"], r["name"] or "", float(r["area_label"])))
    sat = {}
    for r in out["complexes"]:
        sat.setdefault(r["lawd_cd"], set()).add(r["naver_no"])
    base.update(out, round=rnd, location_check=[r for r in out["complexes"] if r["loc_check"]],
                funnel={gu: funnel_min(con, cfg, lawd, len(sat.get(lawd, ()))) for lawd, gu in cfg["districts"].items()})
    return base


def card_rows(name):
    """기본 후보 카드에 합칠 줄(card_merge 프로필만). 마지막으로 끝난 회차(없으면 가장 최근 회차)의 충족 단지·평형."""
    cfg = load_profile(name)
    if not cfg.get("card_merge"):
        return None
    path = db_path(name)
    if not os.path.exists(path):
        return {"profile": name, "tag": cfg.get("card_tag") or name, "condition_text": condition_text(cfg), "round": None, "rows": []}
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        done = con.execute("SELECT MAX(id) FROM scan_rounds WHERE status='done'").fetchone()[0]
        p = payload_min(cfg, con, done) if done else payload_min(cfg, con)
        last = _shown_round(con)
    finally:
        con.close()
    pend = last if last and p["round"] and last["id"] > p["round"]["id"] else None
    return {"profile": name, "tag": cfg.get("card_tag") or name, "condition_text": p["condition_text"], "round": p["round"],
            "pending": {k: pend[k] for k in ("id", "started_at", "status", "message")} if pend else None, "rows": p["complexes"]}


def unhide_matched(cfg, p, path=None):
    """unhide_if_matched 에 적은 이름의 단지가 이번 결과에서 충족이면 기본 후보 카드 숨김 목록에서 꺼낸다. 꺼낸 단지 이름 목록."""
    want = {_norm(x) for x in cfg.get("unhide_if_matched") or []}
    hits = {r["naver_no"]: r["name"] for r in p.get("complexes") or [] if _norm(r["name"]) in want}
    if not hits:
        return []
    path = path or S.HIDDEN_PATH
    d = S._read_json(path, {}) or {}
    items = d.setdefault("complexes", {})
    out = [hits[no] for no in hits if items.pop(no, None) is not None]
    if out:
        S._write_json(path, d)
    return sorted(out)


def summary_text_min(cfg, p, unhidden=()):
    rnd = p["round"] or {}
    st = {"done": "완료", "paused": "멈춤(다음 실행에서 이어받음)", "blocked": "차단 응답으로 멈춤", "running": "진행 중"}.get(rnd.get("status"), rnd.get("status"))
    cx = {r["naver_no"] for r in p["complexes"]}
    lines = [f"[부동산] {cfg['title']} 스캔 {st} — 충족 {len(cx)}곳(평형 {len(p['complexes'])}줄)", p["condition_text"]]
    for r in p["complexes"][:12]:
        tag = " · ".join(x for x in ("입지 확인 필요" if r["loc_check"] else "", "구조 확인 필요" if r["struct_check"] else "") if x)
        lines.append(f"· {r['gu'].replace('구', '')} {r['name']} {r['area_label']}㎡ 최저 {r['min_price'] / 10000:.2f}억" + (f" ({tag})" if tag else ""))
    if len(p["complexes"]) > 12:
        lines.append(f"… 외 {len(p['complexes']) - 12}줄")
    for k in ("가", "나"):
        rows = [r for r in p["near"] if r["kind"] == k]
        if rows:
            lines.append(f"아깝게 제외 {k}) {len(rows)}줄: " + ", ".join(f"{r['name']} {r['area_label']}㎡ {r['min_price'] / 10000:.2f}억" for r in rows[:6]))
    if p["community"]:
        lines.append(f"커뮤니티 확인 필요 {len({r['naver_no'] for r in p['community']})}곳(카드에 안 넣음)")
    if p["public_suspect"]:
        lines.append(f"공공택지 의심 {len(p['public_suspect'])}곳(카드에 안 넣음)")
    if unhidden:
        lines.append("숨김에서 꺼냄: " + ", ".join(unhidden))
    if rnd.get("message"):
        lines.append(f"메모: {rnd['message']}")
    lines.append(f"요청 KB {rnd.get('kb_requests') if rnd.get('kb_requests') is not None else '-'}회 · 네이버 {rnd.get('naver_requests') or 0}회")
    lines.append("대시보드 '부동산 매물 추적' 탭의 후보 단지 카드에서 확인('" + (cfg.get("card_tag") or cfg["profile"]) + "' 딱지)")
    return "\n".join(lines)


def status(name):
    cfg = load_profile(name)
    con = connect(name)
    for lawd, gu in cfg["districts"].items():
        print(gu, district_counts(con, cfg, lawd))
    print(estimate(con, cfg))
    for r in con.execute("SELECT id, started_at, finished_at, status, message FROM scan_rounds ORDER BY id DESC LIMIT 3"):
        print(r)
    return 0


def main():
    p = argparse.ArgumentParser(description="프로필 후보 스캔(기본 후보 스캔·매물 추적과 별개)")
    p.add_argument("stage", choices=["kb", "naver", "report", "status"])
    p.add_argument("profile")
    p.add_argument("--refresh", action="store_true")
    p.add_argument("--new", action="store_true")
    p.add_argument("--dry-run", dest="dry_run", action="store_true")
    p.add_argument("--only", default=None)
    p.add_argument("--no-sheet", action="store_true")
    p.add_argument("--no-telegram", action="store_true")
    p.add_argument("--reselect", action="store_true", help="kb 단계: 고정 단지 목록을 구 전체 훑기로 다시 고름(직접 실행할 때만)")
    p.add_argument("--fail-reason", default=None)
    a = p.parse_args()
    try:
        if a.stage == "kb":
            return run_kb(a.profile, refresh=a.refresh, dry=a.dry_run, reselect=a.reselect)
        if a.stage == "naver":
            return run_naver(a.profile, new=a.new, dry=a.dry_run, only=a.only)
        if a.stage == "report":
            return run_report(a.profile, no_sheet=a.no_sheet, no_telegram=a.no_telegram, fail_reason=a.fail_reason)
        return status(a.profile)
    except ProfileError as e:
        print(f"멈춤: {e}", flush=True)
        return 2


if __name__ == "__main__":
    sys.exit(main())
