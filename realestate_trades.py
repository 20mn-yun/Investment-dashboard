"""국토교통부 아파트 매매 실거래가 상세 자료 수집(공공데이터포털 15126468).

설정(realestate_config.json)에 있는 구(lawd_cd)만 월 단위로 받아 cache/realestate.db 에 저장한다.
API 에 거래 고유 번호가 없고 동 정보가 등기 뒤에 채워지므로, (구, 계약월) 한 달 치 응답을 받을 때마다
그 달의 저장분을 통째로 새 응답으로 바꾼다. 그래서 다시 받아도 중복되지 않고, 나중에 해제된 거래도 반영된다.

  --backfill --from=200601 [--to=YYYYMM] [--lawd=11440] [--max-calls=N]  처음 전체 받기(끊겨도 이어받음)
  --update [--months=3]                                                최근 몇 달 다시 받기
  --list-names 검색어 [--lawd=11440]                                   저장된 실제 단지명(aptNm) 후보
"""
import argparse
import json
import os
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime

import requests
from dotenv import load_dotenv

_BD = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_BD, ".env"))

API_KEY = os.environ.get("DATA_GO_KR_API_KEY")
API_URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev"
CONFIG_PATH = os.path.join(_BD, "realestate_config.json")
CACHE_DIR = os.path.join(_BD, "cache")
DB_PATH = os.path.join(CACHE_DIR, "realestate.db")
PROGRESS_PATH = os.path.join(CACHE_DIR, "realestate_trades_progress.json")
DART_CFG_PATH = os.path.join(_BD, "dart_monitor_config.json")

CALL_INTERVAL = 1.0
RETRY_WAIT = 2
PER_SECOND_WAIT = 10
MAX_RETRY = 3
NUM_ROWS = 1000
OK_CODES = {"00", "000"}
KEY_CODES = {"20", "30", "31", "32"}
LIMIT_CODES = {"22"}
PER_SECOND_CODES = {"23"}

_calls = {"n": 0}


class FetchStop(Exception):
    """재시도하지 않고 이번 실행을 멈춰야 하는 실패. kind: key | limit | response"""

    def __init__(self, kind, message):
        if API_KEY:
            message = message.replace(API_KEY, "[키 가림]")
        super().__init__(message)
        self.kind = kind


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def config_lawds(cfg=None):
    cfg = cfg if cfg is not None else load_config()
    return sorted({c["lawd_cd"] for c in cfg.get("complexes", []) if c.get("lawd_cd")})


def tg_creds():
    token = os.environ.get("TELEGRAM_TOKEN_GENERAL")
    try:
        with open(DART_CFG_PATH, "r", encoding="utf-8") as f:
            chat_id = (json.load(f).get("telegram_chat_ids") or {}).get("general")
    except (OSError, ValueError):
        chat_id = None
    return (token, chat_id) if token and chat_id else (None, None)


def tg_send(text):
    token, chat_id = tg_creds()
    if not token or not chat_id:
        print("텔레그램 설정 없음 — 발송 생략")
        return False
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}, timeout=15)
        return bool(r.ok and r.json().get("ok"))
    except (requests.RequestException, ValueError) as e:
        print(f"텔레그램 발송 실패: {type(e).__name__}")
        return False


def _result_code(root):
    code = root.findtext("./header/resultCode")
    msg = root.findtext("./header/resultMsg")
    if code is None:
        code = root.findtext(".//returnReasonCode")
        msg = root.findtext(".//returnAuthMsg") or root.findtext(".//errMsg")
    return (code or "").strip(), (msg or "").strip()


def _error_body(res):
    try:
        root = ET.fromstring(res.content)
    except ET.ParseError:
        return "", " ".join(res.text.split())[:200]
    code, msg = _result_code(root)
    name = (root.findtext(".//errMsg") or "").strip()
    return code, " ".join(x for x in (name, msg) if x and x != code)


def _call(lawd_cd, deal_ymd, page):
    last = ""
    for attempt in range(MAX_RETRY):
        _calls["n"] += 1
        try:
            res = requests.get(API_URL, params={"serviceKey": API_KEY, "LAWD_CD": lawd_cd, "DEAL_YMD": deal_ymd,
                                                "pageNo": page, "numOfRows": NUM_ROWS}, timeout=60)
        except requests.RequestException as e:
            last = f"{type(e).__name__}"
            print(f"[realestate_trades] 예외 {last} {lawd_cd}-{deal_ymd} p{page} 시도={attempt + 1}/{MAX_RETRY}", flush=True)
            time.sleep(RETRY_WAIT)
            continue
        if res.status_code in (401, 403, 429):
            code, msg = _error_body(res)
            kind = "limit" if res.status_code == 429 or code in LIMIT_CODES else "key"
            raise FetchStop(kind, f"HTTP {res.status_code} {code} {msg}".strip())
        if res.status_code != 200:
            last = f"HTTP {res.status_code}"
            print(f"[realestate_trades] {last} {lawd_cd}-{deal_ymd} p{page} 시도={attempt + 1}/{MAX_RETRY}", flush=True)
            time.sleep(RETRY_WAIT)
            continue
        try:
            root = ET.fromstring(res.content)
        except ET.ParseError:
            last = f"XML 아님: {res.text[:120].strip()}"
            print(f"[realestate_trades] {last} {lawd_cd}-{deal_ymd} p{page} 시도={attempt + 1}/{MAX_RETRY}", flush=True)
            time.sleep(RETRY_WAIT)
            continue
        code, msg = _result_code(root)
        if code in OK_CODES:
            time.sleep(CALL_INTERVAL)
            return root
        if code in KEY_CODES:
            raise FetchStop("key", f"resultCode={code} {msg}")
        if code in LIMIT_CODES:
            raise FetchStop("limit", f"resultCode={code} {msg}")
        last = f"resultCode={code} {msg}"
        print(f"[realestate_trades] {last} {lawd_cd}-{deal_ymd} p{page} 시도={attempt + 1}/{MAX_RETRY}", flush=True)
        time.sleep(PER_SECOND_WAIT if code in PER_SECOND_CODES else RETRY_WAIT)
    raise FetchStop("response", f"{lawd_cd}-{deal_ymd} p{page} {MAX_RETRY}회 실패: {last}")


def fetch_month(lawd_cd, deal_ymd):
    """(구, 계약월) 한 달 치 거래 전부. 페이지가 여러 장이면 끝까지 받고, 받은 건수가 totalCount 와 다르면 실패."""
    items, page, total = [], 1, None
    while True:
        root = _call(lawd_cd, deal_ymd, page)
        body = root.find("body")
        if body is None:
            raise FetchStop("response", f"{lawd_cd}-{deal_ymd} p{page} 응답에 body 없음")
        t = int((body.findtext("totalCount") or "0").strip() or 0)
        total = t if total is None else total
        got = [{c.tag: (c.text or "").strip() for c in it} for it in body.iterfind("items/item")]
        items.extend(got)
        if len(items) >= total or not got:
            break
        page += 1
    if len(items) != total:
        raise FetchStop("response", f"{lawd_cd}-{deal_ymd} 받은 건수 {len(items)} ≠ totalCount {total}")
    return items


def _int(v):
    try:
        return int(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _float(v):
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _yymmdd(v):
    v = (v or "").strip()
    parts = v.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    return f"20{parts[0]}-{parts[1]}-{parts[2]}"


def to_row(lawd_cd, deal_ymd, it, fetched_at):
    y, m, d = _int(it.get("dealYear")), _int(it.get("dealMonth")), _int(it.get("dealDay"))
    deal_date = f"{y:04d}-{m:02d}-{d:02d}" if y and m and d else None
    gbn = it.get("dealingGbn") or ""
    return (
        lawd_cd, deal_ymd, it.get("aptSeq") or None, it.get("aptNm") or "", it.get("umdNm") or None,
        it.get("umdCd") or None, it.get("jibun") or None, _int(it.get("buildYear")),
        it.get("aptDong") or None, _int(it.get("floor")), _float(it.get("excluUseAr")),
        deal_date, _int(it.get("dealAmount")), gbn or None, 1 if gbn == "직거래" else 0,
        1 if (it.get("cdealType") or "").strip() else 0, _yymmdd(it.get("cdealDay")), _yymmdd(it.get("rgstDate")),
        json.dumps(it, ensure_ascii=False), fetched_at,
    )


def connect():
    os.makedirs(CACHE_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS apt_trades (
            id INTEGER PRIMARY KEY,
            lawd_cd TEXT NOT NULL,
            deal_ymd TEXT NOT NULL,
            apt_seq TEXT,
            apt_nm TEXT NOT NULL,
            umd_nm TEXT,
            umd_cd TEXT,
            jibun TEXT,
            build_year INTEGER,
            apt_dong TEXT,
            floor INTEGER,
            excl_area REAL,
            deal_date TEXT,
            amount INTEGER,
            dealing_gbn TEXT,
            is_direct INTEGER NOT NULL,
            cancelled INTEGER NOT NULL,
            cancel_date TEXT,
            rgst_date TEXT,
            raw TEXT NOT NULL,
            fetched_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_apt_trades_month ON apt_trades(lawd_cd, deal_ymd);
        CREATE INDEX IF NOT EXISTS idx_apt_trades_name ON apt_trades(lawd_cd, apt_nm);
        CREATE TABLE IF NOT EXISTS trade_months (
            lawd_cd TEXT NOT NULL,
            deal_ymd TEXT NOT NULL,
            total INTEGER NOT NULL,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (lawd_cd, deal_ymd)
        );
    """)
    return con


def save_month(con, lawd_cd, deal_ymd, items):
    now = datetime.now().isoformat(timespec="seconds")
    rows = [to_row(lawd_cd, deal_ymd, it, now) for it in items]
    with con:
        con.execute("DELETE FROM apt_trades WHERE lawd_cd=? AND deal_ymd=?", (lawd_cd, deal_ymd))
        con.executemany(
            "INSERT INTO apt_trades (lawd_cd, deal_ymd, apt_seq, apt_nm, umd_nm, umd_cd, jibun, build_year, apt_dong, "
            "floor, excl_area, deal_date, amount, dealing_gbn, is_direct, cancelled, cancel_date, rgst_date, raw, fetched_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        con.execute("INSERT OR REPLACE INTO trade_months (lawd_cd, deal_ymd, total, fetched_at) VALUES (?,?,?,?)",
                    (lawd_cd, deal_ymd, len(rows), now))
    return len(rows)


def months_between(start, end):
    y, m = int(start[:4]), int(start[4:])
    ey, em = int(end[:4]), int(end[4:])
    out = []
    while (y, m) <= (ey, em):
        out.append(f"{y:04d}{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _this_month():
    return datetime.now().strftime("%Y%m")


def _load_progress(params):
    if not os.path.exists(PROGRESS_PATH):
        return {"params": params, "done": []}
    with open(PROGRESS_PATH, "r", encoding="utf-8") as f:
        prog = json.load(f)
    if prog.get("params") != params:
        return {"params": params, "done": []}
    return prog


def _save_progress(prog):
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(PROGRESS_PATH, "w", encoding="utf-8") as f:
        json.dump(prog, f, ensure_ascii=False)


def _check_key():
    if not API_KEY:
        raise FetchStop("key", "DATA_GO_KR_API_KEY 가 .env 에 없음")


def backfill(lawds, start, end=None, max_calls=None):
    _check_key()
    end = min(end or _this_month(), _this_month())
    months = months_between(start, end)
    jobs = [(l, ym) for l in lawds for ym in months]
    params = {"lawds": lawds, "from": start, "to": end}
    prog = _load_progress(params)
    done = set(prog["done"])
    left = [j for j in jobs if f"{j[0]}-{j[1]}" not in done]
    print(f"[realestate_trades] 백필 대상: 구 {', '.join(lawds)} / {start}~{end} {len(months)}개월 / 전체 {len(jobs)}건, "
          f"남은 {len(left)}건" + (f" / 이번 실행 호출 예산 {max_calls}회" if max_calls else ""), flush=True)
    _calls["n"] = 0
    t0 = time.time()
    n_rows = 0
    for i, (lawd, ym) in enumerate(left, 1):
        if max_calls and _calls["n"] >= max_calls:
            print(f"[realestate_trades] 호출 예산 소진({_calls['n']}회): {len(done)}/{len(jobs)}건 완료. 같은 명령으로 이어받기", flush=True)
            return {"status": "budget", "done": len(done), "total": len(jobs)}
        items = fetch_month(lawd, ym)
        con = connect()
        try:
            n_rows += save_month(con, lawd, ym, items)
        finally:
            con.close()
        done.add(f"{lawd}-{ym}")
        prog["done"] = sorted(done)
        _save_progress(prog)
        if i % 12 == 0 or i == len(left):
            print(f"[realestate_trades] {len(done)}/{len(jobs)}건 ({lawd}-{ym}까지, 이번 실행 {n_rows}행, 호출 {_calls['n']}회, "
                  f"{time.time() - t0:.0f}s)", flush=True)
    if os.path.exists(PROGRESS_PATH):
        os.remove(PROGRESS_PATH)
    print(f"[realestate_trades] 백필 완료: {len(jobs)}건, 이번 실행 {n_rows}행, 호출 {_calls['n']}회", flush=True)
    return {"status": "done", "done": len(jobs), "total": len(jobs), "rows": n_rows}


def update(lawds, months=3):
    _check_key()
    end = _this_month()
    y, m = int(end[:4]), int(end[4:])
    for _ in range(months - 1):
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    yms = months_between(f"{y:04d}{m:02d}", end)
    print(f"[realestate_trades] 갱신: 구 {', '.join(lawds)} / {yms[0]}~{yms[-1]}", flush=True)
    con = connect()
    try:
        for lawd in lawds:
            for ym in yms:
                before = con.execute("SELECT COUNT(*), COALESCE(SUM(cancelled),0) FROM apt_trades WHERE lawd_cd=? AND deal_ymd=?",
                                     (lawd, ym)).fetchone()
                n = save_month(con, lawd, ym, fetch_month(lawd, ym))
                after_c = con.execute("SELECT COALESCE(SUM(cancelled),0) FROM apt_trades WHERE lawd_cd=? AND deal_ymd=?",
                                      (lawd, ym)).fetchone()[0]
                print(f"  {lawd}-{ym}: {before[0]} → {n}건 (해제 {before[1]} → {after_c})", flush=True)
    finally:
        con.close()
    return {"status": "done", "months": yms}


def list_names(query, lawd=None):
    q = (query or "").replace(" ", "")
    con = connect()
    try:
        sql = ("SELECT lawd_cd, apt_nm, umd_nm, apt_seq, jibun, build_year, COUNT(*), MIN(deal_date), MAX(deal_date) "
               "FROM apt_trades WHERE REPLACE(apt_nm,' ','') LIKE ?")
        args = [f"%{q}%"]
        if lawd:
            sql += " AND lawd_cd=?"
            args.append(lawd)
        sql += " GROUP BY lawd_cd, apt_nm, umd_nm, apt_seq ORDER BY lawd_cd, umd_nm, apt_nm"
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def _fail(e):
    reason = str(e)
    print(f"[realestate_trades] 실패({getattr(e, 'kind', type(e).__name__)}): {reason}", flush=True)
    if getattr(e, "kind", "") == "limit":
        print("[realestate_trades] 일일 호출 한도에 걸려 멈춤. 한도가 초기화된 뒤(다음 날) 같은 명령을 다시 실행하면 이어받는다.", flush=True)
    tg_send(f"[부동산] 실거래가 수집 실패: {reason}")
    return {"key": 2, "limit": 3}.get(getattr(e, "kind", ""), 1)


def main():
    p = argparse.ArgumentParser(description="국토교통부 아파트 매매 실거래가 수집 (realestate_config.json 의 구만)")
    p.add_argument("--backfill", action="store_true")
    p.add_argument("--update", action="store_true")
    p.add_argument("--list-names", dest="list_names", default=None)
    p.add_argument("--from", dest="start", default="200601")
    p.add_argument("--to", dest="end", default=None)
    p.add_argument("--lawd", default=None)
    p.add_argument("--months", type=int, default=3)
    p.add_argument("--max-calls", dest="max_calls", type=int, default=None)
    a = p.parse_args()

    if a.list_names is not None:
        rows = list_names(a.list_names, a.lawd)
        print(f"'{a.list_names}' 단지명 후보 {len(rows)}개")
        for r in rows:
            print(f"  [{r[0]}] {r[1]} | {r[2]} {r[4] or ''} | aptSeq {r[3]} | 건축 {r[5]} | {r[6]}건 {r[7]}~{r[8]}")
        return 0
    if not (a.backfill or a.update):
        p.print_help()
        return 0
    try:
        lawds = [a.lawd] if a.lawd else config_lawds()
        if not lawds:
            raise FetchStop("response", "realestate_config.json 에 lawd_cd 가 있는 단지가 없음")
        if a.backfill:
            backfill(lawds, a.start, a.end, a.max_calls)
        else:
            update(lawds, a.months)
    except FetchStop as e:
        return _fail(e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
