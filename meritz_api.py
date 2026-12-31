"""메리츠증권 Open API 조회 전용 클라이언트 (예수금·국내 잔고·해외 잔고·외화잔고).

인증: .env MERITZ_APP_KEY / MERITZ_APP_SECRET → POST /oauth2/token (client_credentials, scope=login).
토큰 캐시: cache/meritz_token.json (권한 600, 만료 1시간 전이면 재발급), kis_api 와 같은 파일 잠금.
계좌번호는 보내지 않는다(앱키에 묶인 계좌를 게이트웨이가 채움). 모든 함수는 조회(GET)만 하며,
HTTP 오류·응답 실패 코드는 MeritzAPIError 로 올린다.
"""
import fcntl
import json
import os
import time
import uuid
from pathlib import Path

import requests
from dotenv import load_dotenv

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_BASE_DIR, ".env"))

BASE_URL = "https://openapi.imeritz.com:9443"
APP_KEY = os.environ.get("MERITZ_APP_KEY")
APP_SECRET = os.environ.get("MERITZ_APP_SECRET")
TOKEN_CACHE_PATH = os.path.join(_BASE_DIR, "cache", "meritz_token.json")
TIMEOUT = 15
OK_CODES = {"5766", "0000", "00000"}
MAC = format(uuid.getnode(), "012X")


class MeritzAPIError(RuntimeError):
    pass


def _request_new_token():
    try:
        r = requests.post(f"{BASE_URL}/oauth2/token",
                          data={"grant_type": "client_credentials", "client_id": APP_KEY, "client_secret": APP_SECRET, "scope": "login"},
                          headers={"content-type": "application/x-www-form-urlencoded"}, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise MeritzAPIError(f"토큰 서버 연결 실패: {type(e).__name__}") from None
    try:
        d = r.json()
    except ValueError:
        raise MeritzAPIError(f"토큰 응답이 JSON 아님 (HTTP {r.status_code})") from None
    if r.status_code != 200 or "access_token" not in d:
        raise MeritzAPIError(f"토큰 발급 실패 HTTP {r.status_code} {d.get('rsp_cd') or d.get('error') or ''} {d.get('rsp_msg') or d.get('error_description') or ''}".strip())
    return {"access_token": d["access_token"], "expires_at": time.time() + int(d.get("expires_in", 43200))}


def get_access_token():
    if not APP_KEY or not APP_SECRET:
        raise MeritzAPIError("MERITZ_APP_KEY/MERITZ_APP_SECRET 환경변수가 없습니다")
    cache_path = Path(TOKEN_CACHE_PATH)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = open(cache_path.with_suffix(".lock"), "w")
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    try:
        if cache_path.exists():
            try:
                cached = json.loads(cache_path.read_text())
                if cached["expires_at"] - time.time() > 3600:
                    return cached["access_token"]
            except (ValueError, KeyError):
                pass
        token_data = _request_new_token()
        tmp = cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(token_data))
        os.chmod(tmp, 0o600)
        os.replace(tmp, cache_path)
        return token_data["access_token"]
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()


def _get(path, params=None, max_pages=10):
    """GET 조회 1건(연속조회 포함). 반환 data (list 는 페이지를 이어 붙임, dict 는 그대로)."""
    headers = {"authorization": f"Bearer {get_access_token()}", "mac_address": MAC, "content-type": "application/json; charset=utf-8"}
    base = dict(params or {})
    p, rows, page = dict(base), [], 0
    while True:
        page += 1
        try:
            r = requests.get(BASE_URL + path, params=p, headers=headers, timeout=TIMEOUT)
        except requests.RequestException as e:
            raise MeritzAPIError(f"{path} 연결 실패: {type(e).__name__}") from None
        try:
            b = r.json()
        except ValueError:
            raise MeritzAPIError(f"{path} 응답이 JSON 아님 (HTTP {r.status_code})") from None
        code = str(b.get("rsp_cd") or "")
        if r.status_code != 200 or code not in OK_CODES:
            msg = " ".join(x for x in ((b.get("rsp_msg") or "").strip(), (b.get("rsp_sub_msg") or "").strip()) if x)
            raise MeritzAPIError(f"{path} 실패 HTTP {r.status_code} rsp_cd={code} {msg}".strip())
        data = b.get("data")
        if isinstance(data, dict):
            return data
        if data is not None and not isinstance(data, list):
            raise MeritzAPIError(f"{path} data 형식 이상: {type(data).__name__}")
        rows += data or []
        if str(b.get("tr_cont") or "") in ("1", "Y", "M", "F") and b.get("tr_cont_key") and page < max_pages:
            p = dict(base, tr_cont="1", tr_cont_key=b["tr_cont_key"])
            time.sleep(0.2)
            continue
        return rows


def get_deposit():
    """예수금 상세 (tfam, d1_aft_tfam, d2_aft_tfam …). dict"""
    d = _get("/accounts/v1/me/deposit")
    if isinstance(d, list):
        d = d[0] if d else {}
    return d


def get_holdings():
    """국내 계좌 종목별 평가 (iscd, isnm, rmnd_qty, byng_unpr, mksc_cls_code …). list — 해외주식·채권도 섞여 온다"""
    return _get("/accounts/v1/me/holdings", {"nthn_rmnd_incu_yn": "N"})


def get_ovs_holdings():
    """해외주식 잔고 (ovrs_stck_symb_iscd, ovrs_exch_vndr_idno, rmnd_dqty, avrg_unpr, crcd …). list"""
    return _get("/accounts/v1/me/overseas/holdings")


def get_ovs_currencies():
    """해외 외화잔고 (crcd, frcr_amt, estm_frcr_amt …). list"""
    d = _get("/accounts/v1/me/overseas/currencies")
    return d if isinstance(d, list) else [d]


PL_OK_CODES = {"0000", "5762", "5766", "5820"}
PL_MAX_PAGES = 50
PL_PAUSE = 0.3


def _ymd(v):
    return v.strftime("%Y%m%d") if hasattr(v, "strftime") else str(v).replace("-", "")


def _amt(v):
    try:
        return float(str(v).replace(",", "").strip() or 0)
    except ValueError:
        raise MeritzAPIError(f"숫자 아님: {str(v)[:20]}") from None


def _get_pages(path, params):
    """실현손익용 GET. 응답 본문 전체를 쪽마다 list 로 돌려준다(최상위 summary 포함).

    성공 코드 0000·5762·5766·5820(5820 은 자료가 있어도 온다 — 자료 유무는 data 로 판정).
    다음 쪽은 tr_cont=1 또는 rsp_cd=5762 이면서 tr_cont_key 가 있을 때만(키는 공백 포함 그대로).
    같은 키·같은 쪽 반복, 50쪽 초과는 MeritzAPIError. 호출 사이 0.3초 쉰다.
    """
    headers = {"authorization": f"Bearer {get_access_token()}", "mac_address": MAC, "content-type": "application/json; charset=utf-8"}
    base = dict(params or {})
    p, bodies, keys, sigs = dict(base), [], set(), set()
    while True:
        time.sleep(PL_PAUSE)
        try:
            r = requests.get(BASE_URL + path, params=p, headers=headers, timeout=TIMEOUT)
        except requests.RequestException as e:
            raise MeritzAPIError(f"{path} 연결 실패: {type(e).__name__}") from None
        try:
            b = r.json()
        except ValueError:
            raise MeritzAPIError(f"{path} 응답이 JSON 아님 (HTTP {r.status_code})") from None
        code = str(b.get("rsp_cd") or "")
        if r.status_code != 200 or code not in PL_OK_CODES:
            msg = " ".join(x for x in ((b.get("rsp_msg") or "").strip(), (b.get("rsp_sub_msg") or "").strip()) if x)
            raise MeritzAPIError(f"{path} 실패 HTTP {r.status_code} rsp_cd={code} {msg}".strip())
        data = b.get("data")
        if data is not None and not isinstance(data, (list, dict)):
            raise MeritzAPIError(f"{path} data 형식 이상: {type(data).__name__}")
        sig = json.dumps(data, sort_keys=True, ensure_ascii=False)
        if sig in sigs:
            raise MeritzAPIError(f"{path} 같은 쪽이 반복됨({len(bodies) + 1}쪽)")
        sigs.add(sig)
        bodies.append(b)
        key = b.get("tr_cont_key")
        if key and (str(b.get("tr_cont") or "") == "1" or code == "5762"):
            if key in keys:
                raise MeritzAPIError(f"{path} 같은 연속키가 반복됨({len(bodies)}쪽)")
            if len(bodies) >= PL_MAX_PAGES:
                raise MeritzAPIError(f"{path} {PL_MAX_PAGES}쪽 초과")
            keys.add(key)
            p = dict(base, tr_cont="1", tr_cont_key=key)
            continue
        return bodies


def _rows(bodies):
    out = []
    for b in bodies:
        d = b.get("data")
        if isinstance(d, list):
            out += [x for x in d if isinstance(x, dict)]
    return out


def get_realized_domestic(start, end):
    """국내 실현손익(start~end, date 또는 YYYYMMDD). summary prls_amt 와 종목별 prls_amt 합계. dict"""
    params = {"iqry_sta_date": _ymd(start), "iqry_fin_date": _ymd(end)}
    s = _get_pages("/accounts/v1/me/profit-loss/summary", params)[0]
    d = s.get("data")
    if isinstance(d, list):
        d = d[0] if d else {}
    rows = _rows(_get_pages("/accounts/v1/me/profit-loss/symbols", params))
    return {"summary_prls_amt": int(round(_amt((d or {}).get("prls_amt")))),
            "symbols_prls_amt": int(round(sum(_amt(x.get("prls_amt")) for x in rows))),
            "symbols": len(rows), "rsp_cd": str(s.get("rsp_cd") or "")}


def get_realized_overseas(start, end):
    """해외(미국 ctcd=840) 실현손익(start~end). 행별 rlzt_prls_amt 원화 합계·frcr_rlzt_ernn_amt 달러 합계, summary frcr_rlzt_prls_amt, 행 수. dict"""
    bodies = _get_pages("/accounts/v1/me/overseas/profit-loss",
                        {"oder_sta_date": _ymd(start), "oder_fin_date": _ymd(end), "ctcd": "840"})
    rows = _rows(bodies)
    summ = bodies[0].get("summary") if isinstance(bodies[0].get("summary"), dict) else {}
    usd = summ.get("frcr_rlzt_prls_amt")
    return {"rlzt_prls_amt": int(round(sum(_amt(x.get("rlzt_prls_amt")) for x in rows))),
            "frcr_rlzt_ernn_amt": round(sum(_amt(x.get("frcr_rlzt_ernn_amt")) for x in rows), 2),
            "summary_frcr_rlzt_prls_amt": None if usd is None else round(_amt(usd), 2),
            "rows": len(rows), "rsp_cd": str(bodies[0].get("rsp_cd") or "")}
