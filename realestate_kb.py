"""KB부동산 시세(하한·일반·상한) 수집.

출처는 kbland.kr 화면이 쓰는 api.kbland.kr 의 비공식 주소다(키·로그인 없이 일반 HTTP). 추적 단지의 설정 평형만 받는다.
KB 단지 번호(단지기본일련번호)가 비어 있으면 법정동 단지 목록에서 이름이 맞는 후보를 고르고,
typInfo 의 네이버단지코드가 설정의 네이버 단지 번호와 같은 후보가 정확히 하나일 때만 설정에 넣는다.
같은 평형에 타입이 여럿이면 타입별 값을 모두 저장하고, 대표값은 시세가 있는 타입 중 세대수가 가장 많은 타입으로 한다.
요청은 순차로, 사이에 1초 이상 쉰다. 403·429·연결 강제 종료면 재시도하지 않고 회차를 멈춘다.
그 밖의 실패는 그 단지만 건너뛰고 끝에 모아서 알린다.

사용:
  python3 realestate_kb.py --once                 추적 단지 전체
  python3 realestate_kb.py --once --only KEY      한 단지(설정의 key 또는 네이버 단지 번호)
  python3 realestate_kb.py --dry-run [--only KEY] 받아서 보여 주기만(DB·설정·알림 없음)
"""
import argparse
import fcntl
import json
import os
import random
import re
import sqlite3
import sys
import time
from datetime import datetime

import requests
from dotenv import load_dotenv

_BD = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_BD, ".env"))

from watchlist import atomic_write_json

CONFIG_PATH = os.path.join(_BD, "realestate_config.json")
CACHE_DIR = os.path.join(_BD, "cache")
DB_PATH = os.path.join(CACHE_DIR, "realestate.db")
SUMMARY_PATH = os.path.join(CACHE_DIR, "realestate_kb_summary.json")
STATE_PATH = os.path.join(CACHE_DIR, "realestate_kb_state.json")
LOCK_PATH = os.path.join(CACHE_DIR, "realestate_kb.lock")
API = "https://api.kbland.kr"
KB_LINK = "https://kbland.kr/c/{}"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
REQ_INTERVAL = 1.0
REQ_JITTER = 0.6
BLOCK_STATUSES = (403, 429)
FAIL_ALERT_HOURS = 6
APT_KIND = "01"


class KBError(Exception):
    pass


class KBBlocked(KBError):
    """차단·제한 응답(403·429·연결 강제 종료). 재시도하지 않고 회차를 멈춘다."""


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def load_config():
    cfg = _read_json(CONFIG_PATH, {"complexes": []})
    cfg.setdefault("complexes", [])
    return cfg


def parse_kb_no(text):
    """KB 단지 번호 또는 kbland.kr/c/번호 주소에서 번호만 뽑는다. 못 뽑으면 None, 빈 값이면 ''."""
    s = str(text or "").strip()
    if not s:
        return ""
    m = re.search(r"kbland\.kr/c/(\d{1,10})", s)
    if m:
        return m.group(1)
    return s if re.fullmatch(r"\d{1,10}", s) else None


class KB:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept": "application/json, text/plain, */*",
                               "Referer": "https://kbland.kr/", "Origin": "https://kbland.kr"})
        self.requests = 0
        self._last = 0.0

    def get(self, path, params):
        wait = REQ_INTERVAL + random.uniform(0, REQ_JITTER) - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()
        self.requests += 1
        try:
            r = self.s.get(API + path, params=params, timeout=20)
        except requests.exceptions.ConnectionError as e:
            text = str(e)
            if any(k in text for k in ("reset", "Reset", "aborted", "RemoteDisconnected")):
                raise KBBlocked(f"{path} 연결 강제 종료: {text[:120]}")
            raise KBError(f"{path} 연결 실패: {text[:120]}")
        except requests.exceptions.RequestException as e:
            raise KBError(f"{path} 요청 실패: {type(e).__name__}")
        finally:
            self._last = time.time()
        if r.status_code in BLOCK_STATUSES:
            raise KBBlocked(f"{path} 차단 응답 HTTP {r.status_code}")
        if r.status_code != 200:
            raise KBError(f"{path} HTTP {r.status_code}")
        try:
            d = r.json()
        except ValueError:
            raise KBError(f"{path} JSON 아님: {' '.join(r.text[:100].split())}")
        head, body = d.get("dataHeader") or {}, d.get("dataBody") or {}
        if str(head.get("resultCode")) != "10000" or str(body.get("resultCode")) != "11000":
            raise KBError(f"{path} 결과 코드 {head.get('resultCode')}/{body.get('resultCode')}: {body.get('message') or head.get('message')}")
        return body.get("data")


def _norm(s):
    s = re.sub(r"\(.*?\)", "", s or "")
    s = re.sub(r"\s+", "", s).lower()
    return s.replace("e편한세상", "이편한세상")


def resolve(kb, cx):
    """(번호 또는 None, 설명)"""
    legal = f"{cx.get('lawd_cd') or ''}{cx.get('umd_cd') or ''}"
    if len(legal) != 10:
        return None, "법정동 코드 없음"
    rows = kb.get("/land-complex/complexComm/hscmList", {"법정동코드": legal}) or []
    name = _norm(cx.get("name"))
    cands = [r for r in rows if r.get("매물종별구분") == APT_KIND and name and
             (_norm(r.get("단지명")) == name or name in _norm(r.get("단지명")) or _norm(r.get("단지명")) in name)]
    if not cands:
        return None, f"법정동 단지 {len(rows)}개 중 이름이 맞는 후보 없음"
    hit = []
    for c in cands:
        types = kb.get("/land-complex/complex/typInfo", {"단지기본일련번호": c["단지기본일련번호"]}) or []
        if any(str(t.get("네이버단지코드")) == str(cx.get("naver_complex_no")) for t in types):
            hit.append(c)
    names = ", ".join(f"{c.get('단지명')}" for c in cands)
    if len(hit) == 1:
        return str(hit[0]["단지기본일련번호"]), f"이름 후보 {len(cands)}개({names}) 중 네이버 번호 일치 1개"
    return None, f"이름 후보 {len(cands)}개({names}) 중 네이버 번호 일치 {len(hit)}개"


def _area_of(cx, excl):
    try:
        v = float(excl)
    except (TypeError, ValueError):
        return None
    for a in cx.get("areas", []):
        if a.get("excl_min") is not None and a["excl_min"] <= v <= a["excl_max"]:
            return a
    return None


def _ymd(s):
    s = str(s or "")
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if re.fullmatch(r"\d{8}", s) else None


def collect(kb, cx, kb_no):
    items = kb.get("/land-complex/complex/mpriByType", {"단지기본일련번호": kb_no}) or []
    out = {}
    for a in cx.get("areas", []):
        label = str(a.get("label"))
        types = []
        for t in items:
            if _area_of(cx, t.get("전용면적")) is not a:
                continue
            provided = str(t.get("시세제공여부")) == "1"
            types.append({"type": t.get("주택형타입내용"), "area_serial": t.get("면적일련번호"), "excl_area": float(t.get("전용면적")),
                          "households": t.get("세대수"), "provided": provided,
                          "low": t.get("매매하한가") if provided else None, "mid": t.get("매매일반거래가") if provided else None,
                          "high": t.get("매매상한가") if provided else None})
        priced = [t for t in types if t["provided"] and t["mid"]]
        rep = max(priced, key=lambda t: (t["households"] or 0, -(t["area_serial"] or 0)), default=None)
        price_date = base_date = None
        if rep:
            info = kb.get("/land-price/price/BasePrcInfoNew", {"단지기본일련번호": kb_no, "면적일련번호": rep["area_serial"]}) or {}
            s0 = (info.get("시세") or [{}])[0]
            price_date, base_date = _ymd(s0.get("시세기준년월일")), _ymd(s0.get("기준년월일"))
        for t in types:
            t["is_rep"] = rep is t
        out[label] = {"rep": dict(rep) if rep else None, "types": types, "price_date": price_date, "base_date": base_date,
                      "rule": "시세가 있는 타입 중 세대수가 가장 많은 타입"}
    return out


def connect():
    os.makedirs(CACHE_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.execute("""CREATE TABLE IF NOT EXISTS kb_prices (
        complex_key TEXT NOT NULL, kb_complex_no TEXT NOT NULL, area_label TEXT NOT NULL, area_serial INTEGER NOT NULL,
        type_name TEXT, excl_area REAL, households INTEGER, provided INTEGER, is_rep INTEGER,
        low INTEGER, mid INTEGER, high INTEGER, price_date TEXT NOT NULL, base_date TEXT, fetched_at TEXT NOT NULL,
        PRIMARY KEY (complex_key, area_serial, price_date))""")
    return con


def save(con, cx, kb_no, areas, now):
    n = 0
    with con:
        for label, a in areas.items():
            if not a["price_date"]:
                continue
            for t in a["types"]:
                con.execute("INSERT OR REPLACE INTO kb_prices VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (cx["key"], kb_no, label, t["area_serial"], t["type"], t["excl_area"], t["households"], int(t["provided"]),
                             int(t["is_rep"]), t["low"], t["mid"], t["high"], a["price_date"], a["base_date"], now))
                n += 1
    return n


def _set_kb_no(key, kb_no):
    cfg = load_config()
    for c in cfg["complexes"]:
        if c.get("key") == key and not c.get("kb_complex_no"):
            c["kb_complex_no"] = kb_no
            atomic_write_json(CONFIG_PATH, cfg)
            return True
    return False


def tg_send(text):
    import realestate_trades
    return realestate_trades.tg_send(text)


def fail_alert(reason, dry):
    state = _read_json(STATE_PATH, {"fail_alerts": {}})
    key = re.sub(r"\d+", "#", reason)[:80]
    last = state["fail_alerts"].get(key)
    if last and time.time() - last < FAIL_ALERT_HOURS * 3600:
        print(f"  같은 실패 알림을 {FAIL_ALERT_HOURS}시간 안에 보냈으므로 생략")
        return
    if dry:
        print(f"  (dry-run) 보낼 알림: [부동산] KB시세 수집 실패: {reason}")
        return
    ok = tg_send(f"[부동산] KB시세 수집 실패: {reason}")
    print(f"  실패 알림 발송: {'성공' if ok else '실패'}")
    state["fail_alerts"][key] = time.time()
    os.makedirs(CACHE_DIR, exist_ok=True)
    atomic_write_json(STATE_PATH, state)


def run(dry=False, only=None):
    cfg = load_config()
    cxs = [c for c in cfg["complexes"] if not only or only in (c.get("key"), str(c.get("naver_complex_no")))]
    if not cxs:
        print("수집할 단지 없음")
        return 0
    now = datetime.now().isoformat(timespec="seconds")
    t0 = time.time()
    kb = KB()
    summary = _read_json(SUMMARY_PATH, {"complexes": {}})
    con = None if dry else connect()
    skipped, stop, done, code = [], None, 0, 0
    try:
        for cx in cxs:
            c0, r0 = time.time(), kb.requests
            kb_no = str(cx.get("kb_complex_no") or "")
            try:
                if not kb_no:
                    found, why = resolve(kb, cx)
                    print(f"[{cx['name']}] KB 단지 번호 찾기: {why}" + (f" → {found}" if found else " → 비워 둠"), flush=True)
                    if not found:
                        skipped.append((cx["name"], f"KB 단지 번호를 정하지 못함({why})"))
                        code = 1
                        continue
                    kb_no = found
                    if not dry:
                        _set_kb_no(cx["key"], kb_no)
                areas = collect(kb, cx, kb_no)
            except KBBlocked as e:
                stop = f"{cx['name']} {e}"
                print(f"[{cx['name']}] 차단 — 회차 중단: {e}", flush=True)
                code = 1
                break
            except KBError as e:
                print(f"[{cx['name']}] 실패(이 단지만 건너뜀): {e}", flush=True)
                skipped.append((cx["name"], str(e)))
                code = 1
                continue
            secs = round(time.time() - c0, 1)
            parts = []
            for label, a in areas.items():
                rep = a["rep"]
                parts.append(f"{label}㎡ " + (f"{rep['type']}타입({rep['households']}세대) 일반 {rep['mid']} 하한 {rep['low']} 상한 {rep['high']}"
                                              f" · 타입 {len(a['types'])}개 · 시세기준 {a['price_date']} 기준 {a['base_date']}" if rep else "시세 없음"))
            print(f"[{cx['name']}] KB {kb_no} · 요청 {kb.requests - r0}회 · {secs}초 · " + " / ".join(parts), flush=True)
            done += 1
            if not dry:
                n = save(con, cx, kb_no, areas, now)
                summary["complexes"][cx["key"]] = {"name": cx["name"], "kb_complex_no": kb_no, "kb_url": KB_LINK.format(kb_no),
                                                   "collected_at": now, "areas": areas}
                print(f"  저장 {n}행", flush=True)
    finally:
        if con:
            con.close()
    if not dry and done:
        summary["updated_at"] = now
        atomic_write_json(SUMMARY_PATH, summary)
    lst = "; ".join(f"{n}: {m}" for n, m in skipped)
    if stop:
        fail_alert(f"차단 응답으로 회차 중단 — {stop}" + (f" / 앞서 건너뛴 단지 {len(skipped)}곳 — {lst}" if skipped else ""), dry)
    elif skipped:
        fail_alert(f"단지 {len(skipped)}곳 건너뜀(나머지 {done}곳은 받음) — {lst}", dry)
    print(f"회차 끝: 단지 {done}/{len(cxs)}개, 요청 {kb.requests}회, {time.time() - t0:.1f}초, 종료 코드 {code}")
    return code


def main():
    ap = argparse.ArgumentParser(description="KB시세 수집")
    ap.add_argument("--once", action="store_true", help="한 회차 수집(저장·알림)")
    ap.add_argument("--dry-run", action="store_true", help="받아서 보여 주기만")
    ap.add_argument("--only", help="설정의 key 또는 네이버 단지 번호")
    a = ap.parse_args()
    if not (a.once or a.dry_run):
        ap.print_help()
        return 2
    os.makedirs(CACHE_DIR, exist_ok=True)
    lock = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("다른 KB시세 수집이 진행 중 — 이번 실행은 건너뜀")
        return 4
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] KB시세 {'dry-run' if a.dry_run else '수집'} 시작", flush=True)
    return run(dry=a.dry_run, only=a.only)


if __name__ == "__main__":
    sys.exit(main())
