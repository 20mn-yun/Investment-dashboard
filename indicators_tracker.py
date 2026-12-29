"""주요 지표 수집 모듈 (대시보드 '주요 지표' 탭 백엔드).

지표 목록은 indicators.json에서 읽는다 (source: kis_investor | yfinance | ecos | fred | dbnomics | manual).
manual 중 source_params.auto=ism_prnewswire(ISM 제조업·서비스 PMI)는 ism_pmi.py 가 PR Newswire
ISM 보도자료에서 자동 수집하고, indicators_manual.json 수기 값은 자동 값이 없는 달만 남는다.
저장: cache/indicators_history.json — {지표id: {"YYYY-MM-DD": 값 또는 {필드: 값}}}
파생값(이평·누적)은 저장하지 않는다 (표시 계층에서 계산).

CLI:
  python3 indicators_tracker.py --backfill   # KIS 2회 조회(≥490영업일) + yfinance 2y + ECOS 2y
  python3 indicators_tracker.py --update     # KIS 1회 조회, 신규 날짜 추가 + 최근 3영업일 덮어쓰기
"""

import os
import re
import sys
import json
import argparse
from datetime import datetime, date, timedelta

import requests
from dotenv import load_dotenv

# cwd 무관하게 동작: 파일 위치 기준 절대경로
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
load_dotenv(os.path.join(BASE_DIR, ".env"))

import kis_api  # 인증(get_access_token/APP_KEY/APP_SECRET/BASE_URL) 재사용 — 토큰 캐시도 kis_api의 절대경로 사용

CONFIG_PATH = os.path.join(BASE_DIR, "indicators.json")
CACHE_DIR = os.path.join(BASE_DIR, "cache")
HISTORY_PATH = os.path.join(CACHE_DIR, "indicators_history.json")

KIS_INVESTOR_URL = f"{kis_api.BASE_URL}/uapi/domestic-stock/v1/quotations/inquire-investor-daily-by-market"
KIS_INVESTOR_TR_ID = "FHPTJ04040000"
# 확정 파라미터 (진단 세션 실측). ISCD_1이 'KSP'가 아니면 에러 없이 전 금액 0 반환 — 절대 변경 금지
KIS_INVESTOR_PARAMS = {
    "FID_COND_MRKT_DIV_CODE": "U",
    "FID_INPUT_ISCD": "0001",
    "FID_INPUT_ISCD_1": "KSP",
    "FID_INPUT_ISCD_2": "0001",
}
KIS_INVESTOR_FIELDS = ("frgn_ntby_tr_pbmn", "orgn_ntby_tr_pbmn", "prsn_ntby_tr_pbmn")
KIS_UPDATE_OVERWRITE_DAYS = 3        # 잠정치→확정치 대비 최근 N영업일 덮어쓰기
BACKFILL_MIN_ROWS = 490

ECOS_URL = "https://ecos.bok.or.kr/api/StatisticSearch/{key}/json/kr/1/{limit}/{stat}/{cycle}/{start}/{end}/{item}"


def log(msg):
    print(f"[indicators] {msg}", flush=True)


# ===== 설정·저장 =====

def load_indicators():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    return [i for i in cfg.get("indicators", []) if i.get("enabled", True)]


def load_history():
    if not os.path.exists(HISTORY_PATH):
        return {}
    try:
        with open(HISTORY_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"history 로드 실패, 빈 상태로 시작: {type(e).__name__}: {e}")
        return {}


def save_history(hist):
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = HISTORY_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False)
    os.replace(tmp, HISTORY_PATH)


def _fmt(d):
    return f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 and d.isdigit() else d


# ===== 날짜 키 정규화 규약 =====
# 캐시 키: 일별·주별 → "YYYY-MM-DD", 월별 → "YYYY-MM", 분기별 → "YYYY-Qn".
# 소스별 원본 형식을 freq에 맞춰 변환한다 (FRED 월별 "YYYY-MM-01" → "YYYY-MM",
# FRED 분기 "YYYY-01-01"(분기 첫 달) → "YYYY-Q1", ECOS "YYYYQn"/"YYYYMM"/"YYYYMMDD", DBnomics "YYYY-Qn"/"YYYY-MM").
_Q_RE = re.compile(r"^(\d{4})[-]?Q([1-4])$")
_YM_RE = re.compile(r"^(\d{4})-?(\d{2})$")
_YMD_RE = re.compile(r"^(\d{4})-?(\d{2})-?(\d{2})$")


def normalize_period(raw, freq):
    """원본 기간 문자열을 freq(D/W/M/Q)별 캐시 키 규약으로 변환. 인식 불가 시 ValueError."""
    s = str(raw).strip()
    if freq == "Q":
        m = _Q_RE.match(s)
        if m:
            return f"{m.group(1)}-Q{m.group(2)}"
        m = _YMD_RE.match(s) or _YM_RE.match(s)
        if m:                                     # 분기 첫 달 날짜(FRED) 또는 YYYY-MM → 분기
            month = int(m.group(2))
            return f"{m.group(1)}-Q{(month - 1) // 3 + 1}"
    elif freq == "M":
        m = _YMD_RE.match(s) or _YM_RE.match(s)
        if m:
            return f"{m.group(1)}-{m.group(2)}"
    elif freq in ("D", "W"):
        m = _YMD_RE.match(s)
        if m:
            return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    raise ValueError(f"기간 형식 인식 불가: {raw!r} (freq={freq})")


# ===== KIS 투자자매매동향 =====

def fetch_kis_investor(base_date):
    """기준일(YYYYMMDD)부터 역순 300영업일 코스피 투자자별 순매수. {YYYY-MM-DD: {field: int(백만원)}}.

    검증 실패(rt_cd≠0 / 빈 응답 / 투자자 금액 전량 0)는 예외 — 전량 0은 파라미터 오설정의 조용한 실패 신호.
    """
    token = kis_api.get_access_token()
    headers = {
        "content-type": "application/json; charset=utf-8",
        "authorization": f"Bearer {token}",
        "appkey": kis_api.APP_KEY,
        "appsecret": kis_api.APP_SECRET,
        "tr_id": KIS_INVESTOR_TR_ID,
        "custtype": "P",
    }
    params = dict(KIS_INVESTOR_PARAMS)
    params["FID_INPUT_DATE_1"] = base_date
    params["FID_INPUT_DATE_2"] = base_date
    r = requests.get(KIS_INVESTOR_URL, headers=headers, params=params, timeout=30)
    r.raise_for_status()
    body = r.json()
    if body.get("rt_cd") != "0":
        raise RuntimeError(f"KIS 투자자동향 실패 base={base_date}: rt_cd={body.get('rt_cd')} "
                           f"msg_cd={body.get('msg_cd')} msg1={body.get('msg1')}")
    rows = body.get("output") or []
    if not rows:
        raise RuntimeError(f"KIS 투자자동향 빈 응답 base={base_date}")

    out = {}
    nonzero = 0
    for rec in rows:
        d = rec.get("stck_bsop_date")
        if not d:
            continue
        vals = {}
        for f in KIS_INVESTOR_FIELDS:
            v = int(rec.get(f) or 0)
            vals[f] = v
            if v != 0:
                nonzero += 1
        out[_fmt(d)] = vals
    if nonzero == 0:
        raise RuntimeError(f"KIS 투자자동향 전량 0 응답 base={base_date} ({len(rows)}건) — "
                           f"파라미터 오설정 의심(FID_INPUT_ISCD_1=KSP 확인). 캐시 저장 안 함")
    return out


def _kis_field_ids(indicators):
    """kis_investor 지표 → {지표id: [필드...]}"""
    return {i["id"]: i["source_params"]["fields"] for i in indicators if i["source"] == "kis_investor"}


def _store_kis(hist, indicators, data, overwrite_recent=0):
    """data({날짜: {필드: 값}})를 지표별로 저장. overwrite_recent>0이면 캐시 기존 날짜 중
    data에 포함된 최근 N영업일은 덮어쓰고, 그 외 기존 날짜는 유지(신규 날짜만 추가)."""
    field_map = _kis_field_ids(indicators)
    if not field_map:
        return 0
    added = 0
    for ind_id, fields in field_map.items():
        series = hist.setdefault(ind_id, {})
        existing = set(series)
        recent_allowed = set(sorted(data)[-overwrite_recent:]) if overwrite_recent else set()
        for d, vals in data.items():
            if overwrite_recent and d in existing and d not in recent_allowed:
                continue
            value = vals[fields[0]] if len(fields) == 1 else {f: vals[f] for f in fields}
            if d not in existing:
                added += 1
            series[d] = value
    return added // max(1, len(field_map))


def backfill_kis(hist, indicators):
    """오늘 기준 1회 + 가장 오래된 날짜 전일 기준 2회 → 약 600영업일. 중복 날짜는 최신 조회 결과로 덮어씀."""
    today = date.today().strftime("%Y%m%d")
    log(f"KIS 1차 조회 base={today}")
    first = fetch_kis_investor(today)
    oldest = min(first)
    prev = (datetime.strptime(oldest, "%Y-%m-%d").date() - timedelta(days=1)).strftime("%Y%m%d")
    log(f"KIS 1차 {len(first)}건 ({oldest} ~ {max(first)}), 2차 조회 base={prev}")
    second = fetch_kis_investor(prev)
    log(f"KIS 2차 {len(second)}건 ({min(second)} ~ {max(second)})")
    merged = dict(second)
    merged.update(first)          # 최신 조회(1차)가 우선
    _store_kis(hist, indicators, merged, overwrite_recent=0)
    n = len(hist.get(next(iter(_kis_field_ids(indicators))), {}))
    log(f"KIS 병합 {len(merged)}건 → 캐시 {n}건")
    if n < BACKFILL_MIN_ROWS:
        log(f"경고: KIS 저장 {n}건 < {BACKFILL_MIN_ROWS}건")
    return len(merged)


def update_kis(hist, indicators):
    """오늘 기준 1회 조회 → 캐시에 없는 날짜 추가 + 캐시에 있는 최근 3영업일 덮어쓰기."""
    today = date.today().strftime("%Y%m%d")
    log(f"KIS 갱신 조회 base={today}")
    data = fetch_kis_investor(today)
    added = _store_kis(hist, indicators, data, overwrite_recent=KIS_UPDATE_OVERWRITE_DAYS)
    recent = sorted(data)[-KIS_UPDATE_OVERWRITE_DAYS:]
    log(f"KIS 갱신: 신규 {added}건 추가, 최근 {KIS_UPDATE_OVERWRITE_DAYS}영업일({recent[0]}~{recent[-1]}) 덮어쓰기")
    return added


# ===== yfinance =====

def fetch_yfinance(ticker, period="2y"):
    """일봉 종가 {YYYY-MM-DD: float}. 오늘 날짜 행(미마감 장중가)은 제외."""
    import yfinance as yf
    df = yf.Ticker(ticker).history(period=period, interval="1d", auto_adjust=True)
    if df is None or df.empty:
        raise RuntimeError(f"yfinance 빈 응답: {ticker}")
    today = date.today().isoformat()
    out = {}
    for ts, v in df["Close"].dropna().items():
        d = ts.strftime("%Y-%m-%d")
        if d >= today:
            continue                # 오늘 행은 장중가 → 제외
        out[d] = round(float(v), 6)
    return out


def collect_yfinance(hist, indicators, period="2y"):
    for ind in indicators:
        if ind["source"] != "yfinance":
            continue
        ticker = ind["source_params"]["ticker"]
        try:
            data = fetch_yfinance(ticker, period=period)
        except Exception as e:
            log(f"yfinance {ind['id']}({ticker}) 실패, 건너뜀: {type(e).__name__}: {e}")
            continue
        series = hist.setdefault(ind["id"], {})
        before = len(series)
        series.update(data)
        log(f"yfinance {ind['id']}({ticker}): 수신 {len(data)}건 ({min(data)} ~ {max(data)}), 캐시 {before}→{len(series)}건")


# ===== ECOS =====

def _ecos_time(d, cycle):
    """ECOS 조회구간 문자열: D→YYYYMMDD, M→YYYYMM, Q→YYYYQn."""
    if cycle == "Q":
        return f"{d.year}Q{(d.month - 1) // 3 + 1}"
    if cycle == "M":
        return d.strftime("%Y%m")
    return d.strftime("%Y%m%d")


def fetch_ecos(api_key, stat_code, item_code, cycle, start, end, freq="D"):
    """ECOS StatisticSearch: {정규화 키: float}. TIME은 cycle별(D:YYYYMMDD, M:YYYYMM, Q:YYYYQn) → normalize_period."""
    url = ECOS_URL.format(key=api_key, limit=10000, stat=stat_code, cycle=cycle,
                          start=start, end=end, item=item_code)
    r = requests.get(url, timeout=30)
    r.raise_for_status()
    body = r.json()
    if "RESULT" in body:                       # 에러 응답 형식
        res = body["RESULT"]
        raise RuntimeError(f"ECOS 오류 {res.get('CODE')}: {res.get('MESSAGE')}")
    rows = (body.get("StatisticSearch") or {}).get("row") or []
    if not rows:
        raise RuntimeError(f"ECOS 빈 응답 stat={stat_code} item={item_code} {start}~{end}")
    out = {}
    for row in rows:
        t = row.get("TIME", "")
        v = row.get("DATA_VALUE")
        if v in (None, "", "-"):
            continue
        out[normalize_period(t, freq)] = float(v)
    return out, rows[0].get("ITEM_NAME1")


def _lookback_years(freq, default=2):
    """주기별 수집 룩백(년): 파생(YoY 3년 표시) 여유 포함."""
    return {"D": default, "W": 3, "M": 6, "Q": 8}.get(freq, default)


def _merge_series(hist, ind_id, data, label):
    """수신 데이터를 캐시에 덮어쓰기 병합(과거치 개정 반영). 빈 데이터면 기존 캐시 유지."""
    if not data:
        log(f"{label}: 수신 0건 — 기존 캐시 유지")
        return
    series = hist.setdefault(ind_id, {})
    before = len(series)
    series.update(data)
    log(f"{label}: 수신 {len(data)}건 ({min(data)} ~ {max(data)}), 캐시 {before}→{len(series)}건")


def collect_ecos(hist, indicators, years=2):
    targets = [i for i in indicators if i["source"] == "ecos"]
    if not targets:
        return
    key = os.environ.get("ECOS_API_KEY", "").strip()
    if not key:
        for ind in targets:
            log(f"경고: ECOS_API_KEY 없음 — {ind['id']}({ind['name']}) 건너뜀 (.env에 ECOS_API_KEY 추가 필요)")
        return
    end = date.today()
    for ind in targets:
        p = ind["source_params"]
        cycle = p.get("cycle", "D")
        freq = ind.get("freq", "D")
        start = end - timedelta(days=365 * (years if freq == "D" else _lookback_years(freq)))
        try:
            data, item_name = fetch_ecos(key, p["stat_code"], p["item_code"], cycle,
                                         _ecos_time(start, cycle), _ecos_time(end, cycle), freq=freq)
        except Exception as e:
            log(f"ECOS {ind['id']} 실패, 건너뜀: {type(e).__name__}: {e}")
            continue
        _merge_series(hist, ind["id"], data, f"ECOS {ind['id']}({p['stat_code']}/{p['item_code']} '{item_name}')")


# ===== FRED =====

FRED_URL = "https://api.stlouisfed.org/fred/series/observations"


def fetch_fred(api_key, series_id, freq, start):
    """FRED observations: {정규화 키: float}. 결측('.')은 건너뜀."""
    r = requests.get(FRED_URL, params={"series_id": series_id, "api_key": api_key, "file_type": "json",
                                       "observation_start": start.isoformat(), "sort_order": "asc"}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"FRED HTTP {r.status_code}: {r.text[:200]}")
    obs = r.json().get("observations") or []
    if not obs:
        raise RuntimeError(f"FRED 빈 응답 {series_id}")
    out = {}
    for o in obs:
        if o.get("value") in (None, "", "."):
            continue
        out[normalize_period(o["date"], freq)] = float(o["value"])
    return out


def collect_fred(hist, indicators):
    targets = [i for i in indicators if i["source"] == "fred"]
    if not targets:
        return
    key = os.environ.get("FRED_API_KEY", "").strip()
    if not key:
        for ind in targets:
            log(f"경고: FRED_API_KEY 없음 — {ind['id']}({ind['name']}) 건너뜀 (.env에 FRED_API_KEY 추가 필요)")
        return
    for ind in targets:
        sid = ind["source_params"]["series_id"]
        freq = ind.get("freq", "M")
        start = date.today() - timedelta(days=365 * _lookback_years(freq, 6))
        try:
            data = fetch_fred(key, sid, freq, start)
        except Exception as e:
            log(f"FRED {ind['id']}({sid}) 실패, 건너뜀: {type(e).__name__}: {e}")
            continue
        _merge_series(hist, ind["id"], data, f"FRED {ind['id']}({sid}, {freq})")


# ===== DBnomics =====

DBNOMICS_URL = "https://api.db.nomics.world/v22/series/{provider}/{dataset}/{series}"


def fetch_dbnomics(provider, dataset, series, freq, start_key):
    """DBnomics 공개 API(키 불필요): {정규화 키: float}. start_key(정규화 키) 이상만."""
    r = requests.get(DBNOMICS_URL.format(provider=provider, dataset=dataset, series=series),
                     params={"observations": 1}, timeout=40)
    if r.status_code != 200:
        raise RuntimeError(f"DBnomics HTTP {r.status_code}: {r.text[:200]}")
    docs = (r.json().get("series") or {}).get("docs") or []
    if not docs or not docs[0].get("period"):
        raise RuntimeError(f"DBnomics 빈 응답 {provider}/{dataset}/{series}")
    d = docs[0]
    out = {}
    for p, v in zip(d["period"], d["value"]):
        if v in (None, "NA", ""):
            continue
        k = normalize_period(p, freq)
        if k >= start_key:
            out[k] = float(v)
    return out


def collect_dbnomics(hist, indicators):
    for ind in [i for i in indicators if i["source"] == "dbnomics"]:
        p = ind["source_params"]
        freq = ind.get("freq", "Q")
        start = date.today() - timedelta(days=365 * _lookback_years(freq, 6))
        start_key = normalize_period(start.isoformat(), freq)
        try:
            data = fetch_dbnomics(p["provider"], p["dataset"], p["series"], freq, start_key)
        except Exception as e:
            log(f"DBnomics {ind['id']} 실패, 건너뜀: {type(e).__name__}: {e}")
            continue
        _merge_series(hist, ind["id"], data, f"DBnomics {ind['id']}({p['provider']}/{p['dataset'][:24]}…/{p['series'][:20]}…, {freq})")


# ===== manual (수기 입력) =====

MANUAL_PATH = os.path.join(BASE_DIR, "indicators_manual.json")


def _has_auto(ind):
    return bool((ind.get("source_params") or {}).get("auto"))


def collect_manual(hist, indicators):
    """indicators_manual.json: {지표id: {"YYYY-MM": 값}}. 파일/항목 없으면 경고 후 건너뜀."""
    targets = [i for i in indicators if i["source"] == "manual"]
    if not targets:
        return
    if not os.path.exists(MANUAL_PATH):
        quiet = [i["id"] for i in targets if not _has_auto(i)]
        if quiet:
            log(f"경고: 수기 입력 파일 없음 ({MANUAL_PATH}) — {', '.join(quiet)} 건너뜀")
        return
    try:
        with open(MANUAL_PATH, "r", encoding="utf-8") as f:
            manual = json.load(f)
    except Exception as e:
        log(f"경고: 수기 입력 파일 파싱 실패 ({type(e).__name__}: {e}) — manual 지표 건너뜀")
        return
    for ind in targets:
        raw = manual.get(ind["id"])
        if not raw:
            if not _has_auto(ind):
                log(f"경고: 수기 입력 항목 없음/비어 있음 — {ind['id']}({ind['name']}) 건너뜀")
            continue
        freq = ind.get("freq", "M")
        data = {}
        for k, v in raw.items():
            if k.startswith("_") or v in (None, ""):
                continue
            try:
                data[normalize_period(k, freq)] = float(v)
            except (ValueError, TypeError) as e:
                log(f"경고: manual {ind['id']} 항목 무시 {k!r}: {e}")
        _merge_series(hist, ind["id"], data, f"manual {ind['id']}")


def collect_ism(hist, indicators):
    """ISM PMI 증분 수집(ism_pmi.collect). 수기 값 다음에 호출해 자동 값이 있는 달은 자동 값이 이긴다.
    실패는 로그만 — 다른 지표 수집·저장에 영향 없음."""
    if not any(_has_auto(i) for i in indicators):
        return
    try:
        import ism_pmi
        ism_pmi.collect(hist, indicators)
    except Exception as e:
        log(f"ISM PMI 수집 실패, 건너뜀: {type(e).__name__}: {e}")


# ===== 실행 =====

def run(mode):
    indicators = load_indicators()
    hist = load_history()
    log(f"모드={mode}, 활성 지표 {len(indicators)}개: {', '.join(i['id'] for i in indicators)}")

    # KIS: 실패 시 예외 전파(캐시 미저장) — 조용한 실패 금지
    if any(i["source"] == "kis_investor" for i in indicators):
        if mode == "backfill":
            backfill_kis(hist, indicators)
        else:
            update_kis(hist, indicators)

    # 이하 소스는 실패 격리: 한 소스/지표 실패가 다른 지표에 영향 없음, 빈 수신은 기존 캐시 유지
    collect_yfinance(hist, indicators, period="2y")
    collect_ecos(hist, indicators, years=2)
    collect_fred(hist, indicators)
    collect_dbnomics(hist, indicators)
    collect_manual(hist, indicators)
    collect_ism(hist, indicators)

    hist["_meta"] = {"updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "mode": mode}
    save_history(hist)
    log(f"저장 완료: {HISTORY_PATH}")
    for ind in indicators:
        s = hist.get(ind["id"], {})
        if s:
            ks = sorted(s)
            log(f"  {ind['id']:<20} {len(s):>4}건  {ks[0]} ~ {ks[-1]}")
        else:
            log(f"  {ind['id']:<20}    0건  (미수집)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="주요 지표 수집기")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--backfill", action="store_true", help="2년치 초기 수집")
    g.add_argument("--update", action="store_true", help="일일 증분 갱신")
    args = ap.parse_args()
    try:
        run("backfill" if args.backfill else "update")
    except Exception as e:
        log(f"실패: {type(e).__name__}: {e}")
        sys.exit(1)
