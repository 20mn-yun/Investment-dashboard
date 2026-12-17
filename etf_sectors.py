"""ETF 구성 종목 기준 섹터 지수와 기간별 지표를 계산해 cache/etf_sectors.json 에 저장한다.

cache/wics_sectors.json 과 같은 구조(last_updated, kr_wics, series)에 구성 종목 목록(members)을 더한다.
지수는 현재 구성 종목을 과거에도 그대로 적용하며, 비중 기준은 세 가지다.
cap(실제 시총), etf(ETF 내 비중을 합 1로 고친 값), capped(실제 시총에서 한 종목 25% 상한).
최상위 kr_wics·series 는 기본 기준(etf) 결과이고, modes 아래에 세 기준 각각의 kr_wics·series 가 있다.
WICS 기준 섹터는 ETF 비중이 없으므로 etf 기준에서도 실제 시총 비중을 쓴다.
"""
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

import kis_api
import stock_leaders as sl

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "etf_sector_config.json"
MEMBERS_PATH = BASE_DIR / "cache" / "etf_sector_members.json"
EXTRA_PRICES_PATH = BASE_DIR / "cache" / "etf_sector_extra_prices.json"
OUTPUT_PATH = BASE_DIR / "cache" / "etf_sectors.json"

MEMBERS_MAX_AGE_DAYS = 7
MIN_MEMBERS = 3
MODES = ("cap", "etf", "capped")
DEFAULT_MODE = "etf"
CAP_LIMIT = 0.25
CODE_RE = re.compile(r"^[0-9][0-9A-Z]{4}[0-9]$")
TAG = "[ETF섹터]"


def log(msg):
    """배치 로그(표준 출력)에 한 줄을 남긴다."""
    print(f"{TAG} {msg}", flush=True)


def load_config():
    """etf_sector_config.json 을 읽는다."""
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def _read_json(path):
    """JSON 파일을 읽는다. 없거나 깨졌으면 None."""
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


def _write_json(path, data, indent=None):
    """임시 파일에 쓴 뒤 바꿔 끼워, 쓰는 도중의 파일을 다른 곳이 읽지 않게 한다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=indent)
    os.replace(tmp, path)


def _to_float(v):
    """KIS 응답 문자열을 숫자로 바꾼다. 실패하면 0."""
    try:
        return float(str(v).replace(",", "").strip() or 0)
    except ValueError:
        return 0.0


def _kis_get(path, tr_id, params):
    """KIS 조회 API 를 GET 으로 부른다(조회 전용)."""
    headers = {
        "content-type": "application/json; charset=utf-8",
        "authorization": f"Bearer {kis_api.get_access_token()}",
        "appkey": kis_api.APP_KEY,
        "appsecret": kis_api.APP_SECRET,
        "tr_id": tr_id,
        "custtype": "P",
    }
    resp = requests.get(f"{kis_api.BASE_URL}{path}", headers=headers, params=params, timeout=15)
    return resp.json()


def fetch_etf_members(etf_code):
    """KIS ETF 구성종목시세(FHKST121600C0)로 주식 구성 종목(code, name, cap_eok, price, etf_weight)을 받는다.

    etf_weight 는 ETF 내 비중(%, etf_cnfg_issu_rlim)이다.
    """
    body = _kis_get(
        "/uapi/etfetn/v1/quotations/inquire-component-stock-price",
        "FHKST121600C0",
        {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": etf_code, "FID_COND_SCR_DIV_CODE": "11216"},
    )
    if body.get("rt_cd") != "0":
        raise RuntimeError(f"rt_cd={body.get('rt_cd')} {str(body.get('msg1', ''))[:40]}")
    merged = {}
    for row in body.get("output2") or []:
        code = (row.get("stck_shrn_iscd") or "").strip()
        if not CODE_RE.match(code):
            continue
        name = (row.get("hts_kor_isnm") or "").strip()
        if not name or "현금" in name or "선물" in name:
            continue
        if code not in merged:
            merged[code] = {
                "code": code,
                "name": name,
                "cap_eok": _to_float(row.get("hts_avls")),
                "price": _to_float(row.get("stck_prpr")),
                "etf_weight": _to_float(row.get("etf_cnfg_issu_rlim")),
            }
    return list(merged.values())


def _master_names():
    """KIS 종목 마스터에서 {종목코드: 이름} 을 만든다. 상장 여부 확인에도 쓴다."""
    names = {}
    for market in ("KOSPI", "KOSDAQ"):
        df = kis_api.download_kr_stock_master(market)
        name_col = df.columns[2]
        for code, name in zip(df["단축코드"], df[name_col]):
            names[str(code).strip()] = str(name).strip()
    return names


def fetch_wics_members(wics_code, names):
    """cache/stock_wics.json 의 WICS 중분류 구성 종목에 KIS 현재가(FHKST01010100)의 시가총액을 붙인다."""
    mapping = sl._load_wics_cache()
    codes = sorted(c for c, w in mapping.items() if w.get("wics_mcls_cd") == wics_code)
    members = []
    for code in codes:
        if code not in names:
            continue
        body = _kis_get(
            "/uapi/domestic-stock/v1/quotations/inquire-price",
            "FHKST01010100",
            {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code},
        )
        out = body.get("output") or {}
        if body.get("rt_cd") == "0":
            members.append({
                "code": code,
                "name": names[code],
                "cap_eok": _to_float(out.get("hts_avls")),
                "price": _to_float(out.get("stck_prpr")),
            })
        time.sleep(0.06)
    return members


def _member_problem(members):
    """구성 종목 목록이 쓸 수 없으면 이유를, 쓸 수 있으면 None 을 돌려준다."""
    if not members:
        return "빈 응답"
    if len(members) < MIN_MEMBERS:
        return f"구성 종목 {len(members)}개(3개 미만)"
    if all(m["cap_eok"] <= 0 for m in members):
        return "시가총액 전부 0"
    return None


def refresh_members(config, force=False):
    """섹터별 구성 종목 저장본을 읽고, 7일 이상 지났거나 없거나 force 면 다시 받는다.

    받기에 실패한 섹터는 이전 저장본을 그대로 두고 로그에 남긴다.
    """
    saved = _read_json(MEMBERS_PATH) or {}
    sectors = saved.get("sectors", {})
    now = time.time()
    names = None
    failed = []
    fetched = 0
    for sec in config["sectors"]:
        code = sec["code"]
        prev = sectors.get(code)
        fresh = prev and now - prev.get("fetched_ts", 0) < MEMBERS_MAX_AGE_DAYS * 86400
        has_weight = prev and (sec["source"] != "etf" or all("etf_weight" in m for m in prev.get("members", [])))
        if fresh and has_weight and not force:
            continue
        try:
            if sec["source"] == "etf":
                members = fetch_etf_members(sec["etf_code"])
            else:
                if names is None:
                    names = _master_names()
                members = fetch_wics_members(sec["wics_code"], names)
            problem = _member_problem(members)
        except Exception as e:
            problem = f"오류 {type(e).__name__}: {str(e)[:80]}"
        if problem:
            failed.append(code)
            log(f"구성 종목 받기 실패 {code} {sec['name']}: {problem} (이전 저장본 {'유지' if prev else '없음'})")
            continue
        sectors[code] = {
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
            "fetched_ts": now,
            "members": members,
        }
        fetched += 1
        time.sleep(0.1)
    data = {
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "failed": failed,
        "sectors": sectors,
    }
    if fetched or failed or not MEMBERS_PATH.exists():
        _write_json(MEMBERS_PATH, data, indent=1)
    log(f"구성 종목: 새로 받음 {fetched}, 실패 {len(failed)}, 저장본 {len(sectors)}섹터")
    return data


def _series_from_entry(entry, key):
    """가격 캐시 항목에서 pandas Series 를 만든다."""
    import pandas as pd
    dates = entry.get(f"{key}_dates")
    vals = entry.get(f"{key}_vals")
    if not dates:
        return None
    return pd.Series(vals, index=pd.DatetimeIndex(dates)).sort_index()


def load_prices(codes):
    """종가·거래대금을 모은다. 기존 주가 캐시는 읽기만 하고, 없는 종목은 별도 파일에 하루 한 번 받는다."""
    closes, dvols = sl._load_price_cache(max_age=0)
    closes = dict(closes or {})
    dvols = dict(dvols or {})
    main_codes = set(closes)
    need = sorted(c for c in codes if c not in main_codes)
    today = datetime.now().strftime("%Y-%m-%d")
    extra = _read_json(EXTRA_PRICES_PATH) or {}
    extra_data = extra.get("data", {}) if extra.get("date") == today else {}
    to_fetch = [c for c in need if c not in extra_data]
    if to_fetch:
        t0 = time.time()
        for code in to_fetch:
            try:
                c, d = sl._fetch_stock_kis(code, total_trading_days=504)
            except Exception as e:
                log(f"주가 받기 실패 {code}: {type(e).__name__}")
                continue
            entry = {}
            if len(c):
                entry["close_dates"] = [str(x.date()) for x in c.index]
                entry["close_vals"] = [float(v) for v in c.values]
            if len(d):
                entry["dvol_dates"] = [str(x.date()) for x in d.index]
                entry["dvol_vals"] = [float(v) for v in d.values]
            if entry:
                extra_data[code] = entry
            time.sleep(0.05)
        _write_json(EXTRA_PRICES_PATH, {"ts": time.time(), "date": today, "data": extra_data})
        log(f"추가 주가: {len(to_fetch)}종목 받음 {time.time() - t0:.1f}초")
    for code in need:
        entry = extra_data.get(code)
        if not entry:
            continue
        c = _series_from_entry(entry, "close")
        d = _series_from_entry(entry, "dvol")
        if c is not None and len(c):
            closes[code] = c
        if d is not None and len(d):
            dvols[code] = d
    return closes, dvols, main_codes


def trading_calendar(closes, main_codes):
    """기존 주가 캐시 종목의 절반 이상에 종가가 있는 날짜를 거래일로 본다."""
    from collections import Counter
    cnt = Counter()
    for code in main_codes:
        cnt.update(closes[code].index)
    half = len(main_codes) / 2
    return sorted(d for d, n in cnt.items() if n >= half)


def build_index(shares, closes, calendar):
    """순수 시가총액 비중 지수와 일별 수익률을 만든다.

    shares 는 {종목코드: 주식 수}. 그날 수익률은 전날·당일 종가가 모두 있는 종목만으로
    전날 시가총액을 비중으로 한 가중 평균이다. 지수는 첫 거래일 100 에서 이어 붙인다.
    돌려주는 값: (지수 Series, 일별 수익률 Series, 지수가 살아 있는 첫 날짜 또는 None)
    지수가 살아 있는 첫 날짜는 처음 하루 수익률이 생긴 날의 전 거래일이다.
    """
    import pandas as pd
    idx = pd.DatetimeIndex(calendar)
    cols = {c: closes[c].reindex(idx) for c in shares if c in closes}
    if not cols:
        empty = pd.Series(0.0, index=idx)
        return empty + 100.0, empty, None
    px = pd.DataFrame(cols)
    px = px.where(px > 0)
    sh = pd.Series({c: shares[c] for c in px.columns})
    prev = px.shift(1)
    valid = px.notna() & prev.notna()
    prev_cap = (prev * sh).where(valid)
    cur_cap = (px * sh).where(valid)
    denom = prev_cap.sum(axis=1)
    numer = cur_cap.sum(axis=1)
    ret = (numer / denom - 1).where(denom > 0, 0.0).fillna(0.0)
    level = 100.0 * (1 + ret).cumprod()
    has = valid.any(axis=1)
    inception = None
    if has.any():
        pos = idx.get_loc(has[has].index[0])
        inception = idx[pos - 1]
    return level, ret, inception


def estimate_shares(members, closes):
    """주식 수 = 저장된 시가총액 ÷ 같은 때의 가격. 가격이 없으면 가장 최근 종가로 나눈다."""
    shares = {}
    for m in members:
        cap = m.get("cap_eok") or 0
        price = m.get("price") or 0
        if price <= 0 and m["code"] in closes and len(closes[m["code"]]):
            price = float(closes[m["code"]].iloc[-1])
        if cap > 0 and price > 0:
            shares[m["code"]] = cap * 1e8 / price
    return shares


def _last_close(code, closes):
    """가장 최근 종가. 없으면 None."""
    if code in closes and len(closes[code]):
        return float(closes[code].iloc[-1])
    return None


def cap_weights(shares, closes):
    """실제 시총 비중: 주식 수 × 최근 종가를 합 1로 나눈 값."""
    caps = {}
    for c, n in shares.items():
        px = _last_close(c, closes)
        if px:
            caps[c] = n * px
    total = sum(caps.values())
    return {c: v / total for c, v in caps.items()} if total > 0 else {}


def etf_weights(members, closes):
    """ETF 내 비중(etf_weight)을 최근 종가가 있는 종목끼리 합 1로 고친 값."""
    raw = {m["code"]: m.get("etf_weight") or 0.0 for m in members if _last_close(m["code"], closes)}
    total = sum(raw.values())
    return {c: v / total for c, v in raw.items() if v > 0} if total > 0 else {}


def capped_weights(weights, limit=CAP_LIMIT):
    """한 종목이 limit 를 넘으면 limit 로 자르고 넘친 몫을 나머지에 원래 비중 비율대로 나눈다. 다시 넘으면 반복한다.

    종목 수가 적어 limit 를 지킬 수 없으면(종목 수 × limit < 1) 같은 비중으로 한다.
    """
    codes = [c for c, w in weights.items() if w > 0]
    if not codes:
        return {}
    if len(codes) * limit < 1:
        return {c: 1.0 / len(codes) for c in codes}
    fixed = set()
    out = {}
    while True:
        free = [c for c in codes if c not in fixed]
        budget = 1.0 - limit * len(fixed)
        base = sum(weights[c] for c in free)
        over = []
        for c in free:
            out[c] = budget * weights[c] / base if base > 0 else budget / len(free)
            if out[c] > limit + 1e-12:
                over.append(c)
        if not over:
            break
        for c in over:
            fixed.add(c)
            out[c] = limit
    for c in fixed:
        out[c] = limit
    return out


def shares_from_weights(weights, closes):
    """현재 비중 ÷ 현재 종가를 종목별 가상 주식 수로 본다."""
    out = {}
    for c, w in weights.items():
        px = _last_close(c, closes)
        if px and w > 0:
            out[c] = w / px
    return out


def sector_volume(codes, dvols, calendar):
    """구성 종목 거래대금의 날짜별 합(pandas Series)."""
    import pandas as pd
    idx = pd.DatetimeIndex(calendar)
    cols = {c: dvols[c].reindex(idx) for c in codes if c in dvols}
    if not cols:
        return None
    return pd.DataFrame(cols).sum(axis=1)


def _values_on_dates(level, dates):
    """지수 Series 를 주어진 날짜 문자열에 맞춘다. 거래일에 없는 날은 직전 값을 쓴다."""
    import pandas as pd
    idx = pd.DatetimeIndex(dates)
    return level.reindex(level.index.union(idx)).ffill().bfill().reindex(idx)


def _cum_series(level, kospi_dates):
    """지수를 벤치마크 날짜에 맞춰 첫날 대비 누적 수익률(%) 목록으로 만든다."""
    on_bench = _values_on_dates(level, kospi_dates)
    base = float(on_bench.iloc[0])
    return [(float(v) / base - 1) * 100 for v in on_bench.values]


def _period_rows(per_sector, kospi_dates, kospi_vals):
    """섹터별 (설정, 누적 수익률, 거래대금, 시작일) 로 기간별 행을 만든다."""
    out = {}
    for period_name, period_days in sl.WICS_PERIODS.items():
        rows = []
        for code, (sec, cum, vol, inception) in per_sector.items():
            common, aligned_sec, aligned_kospi = sl._align_to_kospi(kospi_dates, cum, kospi_dates, kospi_vals)
            sec_ret = sl._period_return_cum(aligned_sec, period_days)
            bench_ret = sl._period_return_abs(aligned_kospi, period_days)
            if sec_ret is not None and len(common) > period_days:
                start = common[-(period_days + 1)]
                if inception is None or str(inception.date()) > start:
                    sec_ret = None
            rs = round(sec_ret - bench_ret, 2) if sec_ret is not None and bench_ret is not None else None
            vc = sl._compute_volume_change(vol, period_days) if vol is not None else None
            rows.append({
                "code": code,
                "name": sec["name"],
                "lcls_code": sec["group_code"],
                "lcls_name": sec["group"],
                "sector_return": round(sec_ret, 2) if sec_ret is not None else None,
                "benchmark_return": round(bench_ret, 2) if bench_ret is not None else None,
                "rs": rs,
                "volume_change": vc,
            })
        rows.sort(key=lambda x: (x["rs"] is None, -(x["rs"] or 0)))
        sl._apply_wics_zscores(rows)
        out[period_name] = rows
    return out


def compute(config, members_data, closes, dvols, main_codes):
    """섹터 지수·기간 지표·구성 종목 목록을 세 비중 기준으로 계산해 저장할 dict 를 만든다."""
    calendar = trading_calendar(closes, main_codes)
    kospi_dates, kospi_vals = sl._load_kospi_benchmark()
    if not kospi_dates:
        raise RuntimeError("코스피 벤치마크(cache/sector_leaders.json)가 비어 있음")
    log(f"거래일 {len(calendar)}일 ({calendar[0].date()}~{calendar[-1].date()}), 벤치마크 {len(kospi_dates)}일")

    bench = {"dates": kospi_dates, "values": kospi_vals}
    series = {m: {"_benchmark": bench} for m in MODES}
    per_sector = {m: {} for m in MODES}
    members_out = {}

    for sec in config["sectors"]:
        code = sec["code"]
        saved = (members_data.get("sectors") or {}).get(code)
        if not saved:
            log(f"구성 종목 저장본 없음 {code} {sec['name']}: 건너뜀")
            continue
        members = saved["members"]
        cap_shares = estimate_shares(members, closes)
        w_cap = cap_weights(cap_shares, closes)
        w_etf = etf_weights(members, closes) if sec["source"] == "etf" else {}
        if not w_etf:
            w_etf = w_cap
        w_capped = capped_weights(w_cap)
        mode_shares = {
            "cap": cap_shares,
            "etf": shares_from_weights(w_etf, closes),
            "capped": shares_from_weights(w_capped, closes),
        }
        vol = sector_volume([m["code"] for m in members], dvols, calendar)
        for mode in MODES:
            level, _ret, inception = build_index(mode_shares[mode], closes, calendar)
            cum = _cum_series(level, kospi_dates)
            series[mode][code] = {"values": [round(v, 4) for v in cum]}
            per_sector[mode][code] = (sec, cum, vol, inception)

        weights = {"cap": w_cap, "etf": w_etf, "capped": w_capped}
        rows = []
        for m in members:
            c = m["code"]
            px = _last_close(c, closes)
            cap = cap_shares[c] * px if c in cap_shares and px else None
            rets = {}
            for pn, pd_ in sl.STOCK_PERIODS.items():
                rets[pn] = sl._stock_period_return(closes[c], pd_) if c in closes else None
            w = {mode: round(weights[mode].get(c, 0.0), 6) for mode in MODES}
            rows.append({
                "code": c,
                "name": m["name"],
                "weight": w[DEFAULT_MODE],
                "weights": w,
                "cap_eok": round(cap / 1e8) if cap else None,
                "returns": rets,
            })
        rows.sort(key=lambda r: -r["weight"])
        members_out[code] = rows

    no_price = {}
    for code, rows in members_out.items():
        missing = [r["code"] for r in rows if r["cap_eok"] is None]
        if missing:
            no_price[code] = missing
    if no_price:
        log(f"주가 없는 구성 종목(비중 0): {no_price}")

    modes = {}
    for mode in MODES:
        modes[mode] = {"kr_wics": _period_rows(per_sector[mode], kospi_dates, kospi_vals), "series": series[mode]}
    result = {
        "last_updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "default_mode": DEFAULT_MODE,
        "kr_wics": modes[DEFAULT_MODE]["kr_wics"],
        "series": modes[DEFAULT_MODE]["series"],
        "members": members_out,
        "modes": modes,
    }
    return result


def run(force=False):
    """구성 종목 갱신 → 주가 준비 → 지수·지표 계산 → cache/etf_sectors.json 저장."""
    t0 = time.time()
    config = load_config()
    members_data = refresh_members(config, force=force)
    codes = sorted({m["code"] for s in members_data.get("sectors", {}).values() for m in s["members"]})
    closes, dvols, main_codes = load_prices(codes)
    log(f"구성 종목 {len(codes)}개, 주가 있음 {sum(1 for c in codes if c in closes)}개")
    result = compute(config, members_data, closes, dvols, main_codes)
    _write_json(OUTPUT_PATH, result, indent=2)
    log(f"저장 {OUTPUT_PATH.relative_to(BASE_DIR)}: {len(result['kr_wics']['1m'])}섹터 × {len(MODES)}기준, {time.time() - t0:.1f}초")
    return result


if __name__ == "__main__":
    os.chdir(BASE_DIR)
    run(force="--force" in sys.argv[1:])
