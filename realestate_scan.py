"""후보 단지 스캔: 여러 구의 대단지를 한 번 훑어 조건에 맞는 네이버 매매 매물이 있는 단지·평형을 찾는다.

기존 추적 단지(realestate_config.json)·매물 표(listings)·알림과는 따로 돈다. 결과는 cache/realestate_scan.db 에만 쓴다.
조건은 realestate_scan_config.json(개인 설정, git 제외. 본보기는 realestate_scan_config.example.json).

단계
  kb     (대시보드 파이썬) KB 법정동 단지 목록 → 단지 기본정보(세대수·현관구조·준공) → 대단지만 KB 평형 시세·네이버 단지 번호.
         KB시세로 넉넉하게 거르고, 단지 전체가 복도식이면 뺀다. 요청은 순차, 사이 1초 이상. 403·429·연결 강제 종료면 멈춘다.
  naver  (.venv-realestate 파이썬) 남은 단지를 구 단위로 Chrome(front-api)으로 조회해 매물 단위로 판정한다.
         매일 매물 수집과 같은 잠금 파일을 구마다 잡고, 18시 수집 시간대(quiet_window)에는 멈춘다.
         403·429면 재시도하지 않고 멈추며, 다음 실행은 못 받은 단지부터 이어받는다.

사용(한 번에): sh scripts/realestate_scan.sh [--new]
  python3 realestate_scan.py kb [--refresh]
  .venv-realestate/bin/python realestate_scan.py naver [--new] [--dry-run] [--only 네이버단지번호]
  python3 realestate_scan.py status
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta

_BD = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(_BD, "realestate_scan_config.json")
EXAMPLE_PATH = os.path.join(_BD, "realestate_scan_config.example.json")
TRACK_CONFIG_PATH = os.path.join(_BD, "realestate_config.json")
CACHE_DIR = os.path.join(_BD, "cache")
DB_PATH = os.path.join(CACHE_DIR, "realestate_scan.db")
LISTINGS_LOCK_PATH = os.path.join(CACHE_DIR, "realestate_listings.lock")
COMPLEX_LINK = "https://fin.land.naver.com/complexes/{}"
ARTICLE_LINK = "https://fin.land.naver.com/articles/{}"
PYEONG_DETAIL_API = "/front-api/v1/complex/pyeong?complexNumber={}&pyeongTypeNumber={}"
APT_KIND = "01"
NO_DATA = "33210"
DONG_FIRST, DONG_STEP, DONG_MISS_STOP, DONG_LAST = 10100, 100, 8, 19900
MAIN_TTL_DAYS = 30
PRICE_TTL_DAYS = 7
ENTRANCE_CODES = {"10": "계단식", "20": "복도식"}


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def load_config():
    cfg = _read_json(CONFIG_PATH, None)
    if cfg is None:
        raise SystemExit(f"설정 파일이 없음: {os.path.basename(CONFIG_PATH)} (본보기 {os.path.basename(EXAMPLE_PATH)} 를 복사해 채우기)")
    cfg.setdefault("districts", {})
    cfg.setdefault("areas", [])
    cfg.setdefault("min_households", 1000)
    cfg.setdefault("entrance", "계단식")
    cfg.setdefault("pause_between_complexes_sec", 3)
    cfg.setdefault("max_naver_requests", 2000)
    cfg.setdefault("quiet_window", ["17:40", "18:40"])
    cfg.setdefault("lock_wait_sec", 900)
    for a in cfg["areas"]:
        a["label"] = str(a["label"])
        a.setdefault("excl_min", float(a["label"]))
        a.setdefault("excl_max", float(a["label"]) + 1.0)
    return cfg


def to_manwon(eok):
    return None if eok is None else int(round(float(eok) * 10000))


def area_for(cfg, excl):
    try:
        v = float(excl)
    except (TypeError, ValueError):
        return None
    for a in cfg["areas"]:
        if a["excl_min"] <= v <= a["excl_max"]:
            return a
    return None


def condition_text(cfg):
    gu = "·".join(v.replace("구", "") for v in cfg["districts"].values())
    parts = [f"{a['label']}㎡ {a['price_min_eok']}~{a['price_max_eok']}억" for a in sorted(cfg["areas"], key=lambda a: a["excl_min"])]
    return f"{gu} · {cfg['min_households']:,}세대 이상 아파트 · {' / '.join(parts)} · {cfg['entrance']}"


def connect():
    os.makedirs(CACHE_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS scan_dongs (
            legal_cd TEXT PRIMARY KEY, lawd_cd TEXT NOT NULL, apt_count INTEGER, fetched_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS scan_complexes (
            kb_no TEXT PRIMARY KEY, lawd_cd TEXT NOT NULL, legal_cd TEXT, dong_name TEXT, name TEXT,
            households INTEGER, build_year INTEGER, entrance TEXT, main_at TEXT,
            naver_no TEXT, types TEXT, kb_prices TEXT, price_at TEXT,
            stage TEXT, stage_note TEXT, labels TEXT
        );
        CREATE TABLE IF NOT EXISTS scan_rounds (
            id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL,
            conditions TEXT, condition_text TEXT, message TEXT, notified INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS scan_results (
            round_id INTEGER NOT NULL, naver_no TEXT NOT NULL, kb_no TEXT, status TEXT NOT NULL,
            requests INTEGER, seconds REAL, groups INTEGER, matched INTEGER, message TEXT, fetched_at TEXT NOT NULL,
            entrance TEXT, PRIMARY KEY (round_id, naver_no)
        );
        CREATE TABLE IF NOT EXISTS scan_units (
            round_id INTEGER NOT NULL, naver_no TEXT NOT NULL, area_label TEXT NOT NULL, unit_id TEXT NOT NULL,
            dong TEXT, floor_text TEXT, floor INTEGER, direction TEXT, price INTEGER NOT NULL, price_max INTEGER,
            tenant INTEGER, tenant_check INTEGER, low_floor INTEGER, type_name TEXT, excl_area REAL,
            entrance TEXT, struct_check INTEGER, rep_article_no TEXT, article_nos TEXT, exposure_date TEXT,
            PRIMARY KEY (round_id, naver_no, unit_id)
        );
        CREATE INDEX IF NOT EXISTS idx_scan_units ON scan_units(round_id, naver_no);
    """)
    con.commit()
    return con


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _fresh(ts, days):
    if not ts:
        return False
    try:
        return datetime.now() - datetime.fromisoformat(ts) < timedelta(days=days)
    except ValueError:
        return False


def _tg_send(text):
    import realestate_listings
    return realestate_listings.tg_send(text)


def _fail_alert(stage, reason, dry):
    print(f"차단·중단: {reason}", flush=True)
    if not dry:
        _tg_send(f"[부동산] 후보 스캔 중단({stage})\n{reason}\n재시도하지 않음 — 다음 실행은 못 받은 단지부터 이어받음")


def _kb_dongs(kb, con, lawd, refresh):
    rows = con.execute("SELECT legal_cd FROM scan_dongs WHERE lawd_cd=? ORDER BY legal_cd", (lawd,)).fetchall()
    fresh = con.execute("SELECT MIN(fetched_at) FROM scan_dongs WHERE lawd_cd=?", (lawd,)).fetchone()[0]
    if rows and not refresh and _fresh(fresh, MAIN_TTL_DAYS):
        return [r[0] for r in rows], 0
    import realestate_kb
    found, miss, code = [], 0, DONG_FIRST
    while code <= DONG_LAST and miss < DONG_MISS_STOP:
        legal = f"{lawd}{code:05d}"
        try:
            items = kb.get("/land-complex/complexComm/hscmList", {"법정동코드": legal}) or []
        except realestate_kb.KBBlocked:
            raise
        except realestate_kb.KBError as e:
            if NO_DATA not in str(e):
                raise
            items = None
        if items is None:
            miss += 1
        else:
            miss = 0
            apts = [r for r in items if r.get("매물종별구분") == APT_KIND]
            found.append((legal, apts))
        code += DONG_STEP
    with con:
        con.execute("DELETE FROM scan_dongs WHERE lawd_cd=?", (lawd,))
        for legal, apts in found:
            con.execute("INSERT INTO scan_dongs VALUES (?,?,?,?)", (legal, lawd, len(apts), _now()))
            for r in apts:
                kb_no = str(r["단지기본일련번호"])
                con.execute("""INSERT INTO scan_complexes (kb_no, lawd_cd, legal_cd, name) VALUES (?,?,?,?)
                               ON CONFLICT(kb_no) DO UPDATE SET lawd_cd=excluded.lawd_cd, legal_cd=excluded.legal_cd, name=excluded.name""",
                            (kb_no, lawd, legal, r.get("단지명")))
    return [f[0] for f in found], len(found)


def _int(v):
    try:
        return int(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def kb_prices_for(cfg, items):
    """평형 라벨별 KB 대표 시세(시세가 있는 타입 중 세대수 최다). {label: {"mid", "types": n}}"""
    out = {}
    for a in cfg["areas"]:
        types = [t for t in items if area_for(cfg, t.get("전용면적")) is a]
        if not types:
            continue
        priced = [t for t in types if str(t.get("시세제공여부")) == "1" and t.get("매매일반거래가")]
        rep = max(priced, key=lambda t: (t.get("세대수") or 0, -(t.get("면적일련번호") or 0)), default=None)
        out[a["label"]] = {"mid": _int(rep.get("매매일반거래가")) if rep else None, "types": len(types),
                           "households": sum(_int(t.get("세대수")) or 0 for t in types)}
    return out


def stage_decision(cfg, households, entrance, prices):
    """(stage, note, labels). stage = keep | drop"""
    if households is None or households < cfg["min_households"]:
        return "drop", f"세대수 {households}", []
    if (entrance or "").strip() == "복도식":
        return "drop", "단지 전체 복도식(KB)", []
    labels, notes = [], []
    for a in cfg["areas"]:
        p = prices.get(a["label"])
        if not p:
            continue
        mid = p.get("mid")
        lo, hi = to_manwon(a.get("kb_min_eok")), to_manwon(a.get("kb_max_eok"))
        if mid is None or ((lo is None or mid >= lo) and (hi is None or mid <= hi)):
            labels.append(a["label"])
        else:
            notes.append(f"{a['label']}㎡ KB {mid / 10000:.2f}억 범위 밖")
    if not prices:
        return "drop", "대상 평형 없음(KB 타입)", []
    if not labels:
        return "drop", "; ".join(notes) or "대상 평형 없음", []
    return "keep", "; ".join(notes), labels


def run_kb(refresh=False, dry=False):
    import realestate_kb
    cfg = load_config()
    con = connect()
    kb = realestate_kb.KB()
    t0 = time.time()
    stats = {}
    try:
        for lawd, gu in cfg["districts"].items():
            dongs, probed = _kb_dongs(kb, con, lawd, refresh)
            rows = con.execute("SELECT kb_no, main_at FROM scan_complexes WHERE lawd_cd=? ORDER BY legal_cd, kb_no", (lawd,)).fetchall()
            print(f"[{gu}] 법정동 {len(dongs)}개, 아파트 단지 {len(rows)}개 (요청 누계 {kb.requests})", flush=True)
            for kb_no, main_at in rows:
                if refresh or not _fresh(main_at, MAIN_TTL_DAYS):
                    try:
                        m = kb.get("/land-complex/complex/main", {"단지기본일련번호": kb_no}) or {}
                    except realestate_kb.KBBlocked:
                        raise
                    except realestate_kb.KBError as e:
                        print(f"  KB {kb_no} 기본정보 실패: {e}", flush=True)
                        continue
                    with con:
                        con.execute("""UPDATE scan_complexes SET households=?, build_year=?, entrance=?, dong_name=?, name=COALESCE(?, name),
                                       main_at=? WHERE kb_no=?""",
                                    (_int(m.get("총세대수")), _int(m.get("준공년")), (m.get("현관구조") or "").strip() or None,
                                     m.get("읍면동명"), m.get("단지명"), _now(), kb_no))
                hh, ent, price_at = con.execute("SELECT households, entrance, price_at FROM scan_complexes WHERE kb_no=?", (kb_no,)).fetchone()
                if hh is None or hh < cfg["min_households"] or (ent or "") == "복도식":
                    st, note, labels = stage_decision(cfg, hh, ent, {"x": 1})
                    with con:
                        con.execute("UPDATE scan_complexes SET stage=?, stage_note=?, labels='[]' WHERE kb_no=?", (st, note, kb_no))
                    continue
                if refresh or not _fresh(price_at, PRICE_TTL_DAYS):
                    try:
                        items = kb.get("/land-complex/complex/mpriByType", {"단지기본일련번호": kb_no}) or []
                        tinfo = kb.get("/land-complex/complex/typInfo", {"단지기본일련번호": kb_no}) or []
                    except realestate_kb.KBBlocked:
                        raise
                    except realestate_kb.KBError as e:
                        print(f"  KB {kb_no} 평형 시세 실패: {e}", flush=True)
                        continue
                    codes = [str(t.get("네이버단지코드")) for t in tinfo if t.get("네이버단지코드")]
                    naver_no = max(set(codes), key=codes.count) if codes else None
                    types = [{"excl": t.get("전용면적"), "name": t.get("주택형타입내용"), "households": _int(t.get("세대수"))} for t in tinfo]
                    with con:
                        con.execute("UPDATE scan_complexes SET naver_no=?, types=?, kb_prices=?, price_at=? WHERE kb_no=?",
                                    (naver_no, json.dumps(types, ensure_ascii=False), json.dumps(kb_prices_for(cfg, items), ensure_ascii=False),
                                     _now(), kb_no))
                prices_json, naver_no = con.execute("SELECT kb_prices, naver_no FROM scan_complexes WHERE kb_no=?", (kb_no,)).fetchone()
                st, note, labels = stage_decision(cfg, hh, ent, json.loads(prices_json or "{}"))
                if st == "keep" and not naver_no:
                    st, note = "drop", "네이버 단지 번호 없음(KB)"
                with con:
                    con.execute("UPDATE scan_complexes SET stage=?, stage_note=?, labels=? WHERE kb_no=?",
                                (st, note, json.dumps(labels), kb_no))
            stats[gu] = kb_stats(con, cfg, lawd)
            print(f"  → {stats[gu]}", flush=True)
    except realestate_kb.KBBlocked as e:
        _fail_alert("KB", str(e), dry)
        print(f"KB 요청 {kb.requests}회, {time.time() - t0:.0f}초", flush=True)
        return 3
    print(f"KB 단계 끝: 요청 {kb.requests}회, {time.time() - t0:.0f}초", flush=True)
    est = estimate(con, cfg)
    print(f"네이버 조회 대상 단지 {est['complexes']}개, 예상 요청 약 {est['requests']}회", flush=True)
    return 0


def kb_stats(con, cfg, lawd):
    total = con.execute("SELECT COUNT(*) FROM scan_complexes WHERE lawd_cd=?", (lawd,)).fetchone()[0]
    big = con.execute("SELECT COUNT(*) FROM scan_complexes WHERE lawd_cd=? AND households>=?", (lawd, cfg["min_households"])).fetchone()[0]
    keep = con.execute("SELECT COUNT(*) FROM scan_complexes WHERE lawd_cd=? AND stage='keep'", (lawd,)).fetchone()[0]
    return {"total": total, "big": big, "keep": keep}


def candidates(con, cfg):
    order = {lawd: i for i, lawd in enumerate(cfg["districts"])}
    rows = con.execute("""SELECT kb_no, lawd_cd, naver_no, name, entrance, labels FROM scan_complexes
                          WHERE stage='keep' AND naver_no IS NOT NULL""").fetchall()
    out, seen = [], set()
    for kb_no, lawd, no, name, ent, labels in sorted(rows, key=lambda r: (order.get(r[1], 99), r[3] or "")):
        if lawd not in order or no in seen:
            continue
        seen.add(no)
        out.append({"kb_no": kb_no, "lawd_cd": lawd, "naver_no": no, "name": name, "entrance": ent, "labels": json.loads(labels or "[]")})
    return out


def estimate(con, cfg):
    cands = candidates(con, cfg)
    req = 1
    for c in cands:
        req += 2 + (0 if (c["entrance"] or "") == cfg["entrance"] else 2 * len(c["labels"]))
    return {"complexes": len(cands), "requests": req}


def _in_quiet(cfg, now=None):
    w = cfg.get("quiet_window") or []
    if len(w) != 2:
        return False
    t = (now or datetime.now()).strftime("%H:%M")
    return w[0] <= t < w[1]


def _open_round(con, cfg, new):
    row = con.execute("SELECT id FROM scan_rounds WHERE finished_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
    if row and not new:
        return row[0], False
    with con:
        if row:
            con.execute("UPDATE scan_rounds SET finished_at=?, status='abandoned' WHERE id=?", (_now(), row[0]))
        cur = con.execute("INSERT INTO scan_rounds (started_at, status, conditions, condition_text) VALUES (?,?,?,?)",
                          (_now(), "running", json.dumps(cfg, ensure_ascii=False), condition_text(cfg)))
    return cur.lastrowid, True


def type_entrance(cfg, unit, types_by_no, kb_entrance):
    """(현관구조 또는 None, 출처). 단지 전체가 계단식(KB)이면 그 값을 쓴다."""
    if (kb_entrance or "") == cfg["entrance"]:
        return kb_entrance, "kb"
    try:
        ex = float(unit.get("excl_area"))
    except (TypeError, ValueError):
        return None, "none"
    suffix = re.sub(r"^[\d.]+", "", unit.get("type_name") or "")
    near = [t for t in types_by_no.values() if t.get("exclusiveArea") is not None and abs(float(t["exclusiveArea"]) - ex) < 0.06]
    if suffix:
        same = [t for t in near if (t.get("nameType") or "") == suffix]
        near = same or near
    vals = {t.get("entrance") for t in near}
    if len(vals) == 1 and None not in vals:
        return vals.pop(), "naver"
    return None, "none"


def judge_units(cfg, units, types_by_no, kb_entrance):
    out = []
    for u in units:
        a = area_for(cfg, u.get("excl_area"))
        if not a:
            continue
        lo, hi = to_manwon(a["price_min_eok"]), to_manwon(a["price_max_eok"])
        if not (lo <= u["price"] <= hi):
            continue
        ent, src = type_entrance(cfg, u, types_by_no, kb_entrance)
        if ent is not None and ent != cfg["entrance"]:
            continue
        out.append(dict(u, area_label=a["label"], entrance=ent, struct_check=ent is None, entrance_source=src))
    return out


def _scan_complex(fl, cfg, c, track_cfg):
    import realestate_listings as L
    groups = fl.call(L.PYEONG_API.format(c["naver_no"])) or []
    want = [a for a in cfg["areas"] if a["label"] in c["labels"]]
    types = {}
    for g in groups:
        for t in g.get("pyeongTypes") or []:
            ex = t.get("exclusiveArea")
            if t.get("number") is not None and ex is not None and any(a["excl_min"] <= float(ex) <= a["excl_max"] for a in want):
                types[t["number"]] = dict(t, entrance=None)
    if not types:
        return [], 0, "대상 평형 타입 없음(네이버)"
    if (c["entrance"] or "") != cfg["entrance"]:
        for no, t in types.items():
            d = fl.call(PYEONG_DETAIL_API.format(c["naver_no"], no)) or {}
            t["entrance"] = ENTRANCE_CODES.get(str(d.get("entranceType") or ""))
    raw = fl.sale_articles(c["naver_no"], list(types))
    kw, mv = track_cfg.get("tenant_keywords", []), track_cfg.get("movein_keywords", [])
    units = L.merge_units([L.parse_group(it, kw, mv) for it in raw], {}, int(track_cfg.get("low_floor_max", 3)))
    for u in units:
        u["unit_id"] = f"naver-{u['rep_article_no']}"
    ents = sorted({str(t["entrance"]) for t in types.values()})
    return judge_units(cfg, units, types, c["entrance"]), len(units), ",".join(ents)


class _Lock:
    def __init__(self, wait):
        self.wait, self.f = wait, None

    def acquire(self):
        import fcntl
        os.makedirs(CACHE_DIR, exist_ok=True)
        self.f = open(LISTINGS_LOCK_PATH, "w")
        end = time.time() + self.wait
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                if time.time() >= end:
                    self.f.close()
                    self.f = None
                    return False
                time.sleep(5)

    def release(self):
        if self.f:
            self.f.close()
            self.f = None


def run_naver(new=False, dry=False, only=None):
    import realestate_listings as L
    cfg = load_config()
    track_cfg = _read_json(TRACK_CONFIG_PATH, {})
    con = connect()
    cands = candidates(con, cfg)
    if only:
        cands = [c for c in cands if c["naver_no"] == str(only)]
    if not cands:
        print("네이버 조회 대상 단지가 없음 — kb 단계를 먼저 실행")
        return 2
    est = estimate(con, cfg)
    if est["requests"] > cfg["max_naver_requests"] and not only:
        print(f"예상 네이버 요청 {est['requests']}회가 상한 {cfg['max_naver_requests']}회를 넘어 멈춤")
        return 2
    if dry:
        round_id = 0
    else:
        round_id, created = _open_round(con, cfg, new)
        print(f"회차 {round_id} {'새로 시작' if created else '이어받기'}", flush=True)
    done = {r[0] for r in con.execute("SELECT naver_no FROM scan_results WHERE round_id=? AND status='ok'", (round_id,))}
    todo = [c for c in cands if c["naver_no"] not in done]
    print(f"대상 {len(cands)}개 중 남은 단지 {len(todo)}개", flush=True)
    t0, total_req, stop, blocked = time.time(), 0, None, None
    lock = _Lock(cfg["lock_wait_sec"])
    by_gu = {}
    for c in todo:
        by_gu.setdefault(c["lawd_cd"], []).append(c)
    try:
        for lawd, items in by_gu.items():
            gu = cfg["districts"].get(lawd, lawd)
            if _in_quiet(cfg):
                stop = "매일 매물 수집 시간대라 멈춤"
                break
            if not lock.acquire():
                stop = "다른 매물 수집이 진행 중 — 잠금 대기 시간 초과로 멈춤"
                break
            try:
                with L.FinLand() as fl:
                    total_req += fl.requests
                    base = fl.requests
                    print(f"[{gu}] 단지 {len(items)}개", flush=True)
                    for i, c in enumerate(items):
                        if _in_quiet(cfg):
                            stop = "매일 매물 수집 시간대라 멈춤"
                            break
                        if i:
                            time.sleep(cfg["pause_between_complexes_sec"])
                        r0, s0 = fl.requests, time.time()
                        try:
                            hits, n_units, ent = _scan_complex(fl, cfg, c, track_cfg)
                            status, msg = "ok", ent
                        except L.BlockedError:
                            raise
                        except L.CollectError as e:
                            hits, n_units, status, msg, ent = [], 0, "failed", str(e)[:200], None
                        print(f"  {c['name']}: 집 {n_units}, 조건 충족 {len(hits)}, 요청 {fl.requests - r0}, {status} {msg if status != 'ok' else ''}", flush=True)
                        if not dry:
                            save_result(con, round_id, c, status, fl.requests - r0, time.time() - s0, n_units, hits, msg)
                    total_req += fl.requests - base
            finally:
                lock.release()
            if stop:
                break
    except L.BlockedError as e:
        blocked = str(e)
    except L.CollectError as e:
        stop = f"브라우저·홈 로드 실패: {str(e)[:150]}"
    secs = time.time() - t0
    left = len(todo) - (0 if dry else con.execute("SELECT COUNT(*) FROM scan_results WHERE round_id=? AND naver_no IN (%s) AND status='ok'"
                                                    % ",".join("?" * len(todo)), [round_id] + [c["naver_no"] for c in todo]).fetchone()[0])
    print(f"네이버 단계: 요청 약 {total_req}회, {secs:.0f}초, 못 받은 단지 {left if not dry else '-'}개", flush=True)
    if dry:
        return 0
    if blocked:
        with con:
            con.execute("UPDATE scan_rounds SET status='blocked', message=? WHERE id=?", (blocked[:300], round_id))
        _fail_alert("네이버", blocked, dry)
        return 3
    if stop:
        with con:
            con.execute("UPDATE scan_rounds SET status='paused', message=? WHERE id=?", (stop, round_id))
        print(stop)
        return 5
    failed = con.execute("SELECT COUNT(*) FROM scan_results WHERE round_id=? AND status!='ok'", (round_id,)).fetchone()[0]
    with con:
        con.execute("UPDATE scan_rounds SET status='done', finished_at=?, message=? WHERE id=?",
                    (_now(), f"실패 단지 {failed}개" if failed else "", round_id))
    send_summary(con, round_id, cfg)
    return 0


def save_result(con, round_id, c, status, requests, seconds, n_units, hits, msg):
    with con:
        con.execute("DELETE FROM scan_units WHERE round_id=? AND naver_no=?", (round_id, c["naver_no"]))
        con.execute("INSERT OR REPLACE INTO scan_results VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (round_id, c["naver_no"], c["kb_no"], status, requests, round(seconds, 1), n_units, len(hits), msg, _now(),
                     msg if status == "ok" else None))
        for u in hits:
            con.execute("INSERT OR REPLACE INTO scan_units VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (round_id, c["naver_no"], u["area_label"], u["unit_id"], u.get("dong"), u.get("floor_text"), u.get("floor"),
                         u.get("direction"), u["price"], u.get("price_max"), 1 if u.get("tenant") else 0, 1 if u.get("check") else 0,
                         1 if u.get("low") else 0, u.get("type_name"), u.get("excl_area"), u.get("entrance"), 1 if u["struct_check"] else 0,
                         u.get("rep_article_no"), json.dumps(u.get("article_nos") or []), u.get("exposure_date")))


def _eok1(v):
    return f"{int(round(v / 1000.0)) / 10:.1f}억"


def send_summary(con, round_id, cfg):
    rows = result_rows(con, round_id)
    n_cx = len({r["naver_no"] for r in rows})
    ok = con.execute("SELECT COUNT(*) FROM scan_results WHERE round_id=? AND status='ok'", (round_id,)).fetchone()[0]
    failed = con.execute("SELECT COUNT(*) FROM scan_results WHERE round_id=? AND status!='ok'", (round_id,)).fetchone()[0]
    lines = [f"[부동산] 후보 단지 스캔 끝 — 조건 충족 {n_cx}개 단지 · {len(rows)}개 평형",
             f"조회 {ok}개 단지{f' · 실패 {failed}개' if failed else ''}", condition_text(cfg)]
    for r in rows[:10]:
        lines.append(f"· {r['gu']} {r['name']} {r['area_label']}㎡ 최저 {_eok1(r['min_price'])} ({r['count']}건)")
    if len(rows) > 10:
        lines.append(f"… 외 {len(rows) - 10}개 — 대시보드 '부동산 매물 추적' 탭의 후보 단지 카드에서 확인")
    if _tg_send("\n".join(lines)):
        with con:
            con.execute("UPDATE scan_rounds SET notified=1 WHERE id=?", (round_id,))


def result_rows(con, round_id, cfg=None):
    cfg = cfg or _read_json(CONFIG_PATH, {}) or {}
    districts = cfg.get("districts") or {}
    q = """SELECT u.naver_no, u.area_label, COUNT(*), MIN(u.price), MIN(CASE WHEN u.tenant=1 THEN u.price END), MAX(u.struct_check),
                  c.kb_no, c.lawd_cd, c.dong_name, c.name, c.households, c.build_year, c.kb_prices, c.entrance
           FROM scan_units u LEFT JOIN scan_complexes c ON c.kb_no = (SELECT kb_no FROM scan_results r WHERE r.round_id=u.round_id AND r.naver_no=u.naver_no)
           WHERE u.round_id=? GROUP BY u.naver_no, u.area_label"""
    out = []
    for no, label, cnt, mn, tmn, chk, kb_no, lawd, dong, name, hh, by, prices, ent in con.execute(q, (round_id,)):
        kbp = (json.loads(prices or "{}").get(label) or {}).get("mid")
        out.append({"naver_no": no, "area_label": label, "count": cnt, "min_price": mn, "tenant_min_price": tmn, "struct_check": bool(chk),
                    "kb_no": kb_no, "lawd_cd": lawd, "gu": districts.get(lawd, ""), "dong_name": dong, "name": name, "households": hh,
                    "build_year": by, "kb_mid": kbp, "kb_entrance": ent, "naver_url": COMPLEX_LINK.format(no)})
    out.sort(key=lambda r: (r["min_price"], float(r["area_label"]), r["name"] or ""))
    return out


def status():
    cfg = load_config()
    con = connect()
    for lawd, gu in cfg["districts"].items():
        print(gu, kb_stats(con, cfg, lawd))
    print(estimate(con, cfg))
    for r in con.execute("SELECT id, started_at, finished_at, status, message FROM scan_rounds ORDER BY id DESC LIMIT 3"):
        print(r)
    return 0


def main():
    p = argparse.ArgumentParser(description="후보 단지 스캔(기존 추적·알림과 별개)")
    p.add_argument("stage", choices=["kb", "naver", "status"])
    p.add_argument("--refresh", action="store_true", help="kb: 보관 기간과 상관없이 KB 값을 다시 받기")
    p.add_argument("--new", action="store_true", help="naver: 이어받지 않고 새 회차 시작")
    p.add_argument("--dry-run", dest="dry_run", action="store_true")
    p.add_argument("--only", default=None)
    a = p.parse_args()
    if a.stage == "kb":
        return run_kb(refresh=a.refresh, dry=a.dry_run)
    if a.stage == "naver":
        return run_naver(new=a.new, dry=a.dry_run, only=a.only)
    return status()


if __name__ == "__main__":
    sys.exit(main())
