"""
대시보드용 MCP 서버 (Google OAuth + 종목 도구 + 운영 진단).

- 외부 주소: https://mcp.20mn.app (Cloudflare 터널 → localhost:8100)
- 인증: FastMCP GoogleProvider(OAuth Proxy). 허용 계정 1개(MCP_ALLOWED_EMAIL).
- MCP 엔드포인트: /mcp  (claude.ai 등록 주소 = https://mcp.20mn.app/mcp)
- 로그: logs/mcp_server.log (비밀값 기록 금지)
"""
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler

from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

# ---------------------------------------------------------------- 로깅
LOG_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
_handler = RotatingFileHandler(
    os.path.join(LOG_DIR, "mcp_server.log"), maxBytes=5_000_000, backupCount=3, encoding="utf-8"
)
_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
logging.basicConfig(level=logging.INFO, handlers=[_handler, logging.StreamHandler(sys.stderr)])
log = logging.getLogger("mcp_server")

# ---------------------------------------------------------------- 환경변수
CLIENT_ID = os.getenv("MCP_GOOGLE_CLIENT_ID", "").strip()
CLIENT_SECRET = os.getenv("MCP_GOOGLE_CLIENT_SECRET", "").strip()
ALLOWED_EMAIL = os.getenv("MCP_ALLOWED_EMAIL", "").strip().lower()
BASE_URL = os.getenv("MCP_BASE_URL", "https://mcp.20mn.app").strip().rstrip("/")

_missing = [
    name
    for name, val in (
        ("MCP_GOOGLE_CLIENT_ID", CLIENT_ID),
        ("MCP_GOOGLE_CLIENT_SECRET", CLIENT_SECRET),
        ("MCP_ALLOWED_EMAIL", ALLOWED_EMAIL),
    )
    if not val
]
if _missing:
    log.error("필수 환경변수 누락: %s (.env에 추가 필요)", ", ".join(_missing))
    sys.exit(1)

# ---------------------------------------------------------------- 인증
import fastmcp  # noqa: E402
from fastmcp import FastMCP  # noqa: E402
from fastmcp.server.auth import AuthContext  # noqa: E402
from fastmcp.server.auth.providers.google import GoogleProvider  # noqa: E402
from fastmcp.server.dependencies import get_access_token  # noqa: E402
from fastmcp.server.middleware import AuthMiddleware  # noqa: E402

KST = timezone(timedelta(hours=9))
MCP_PATH = "/mcp"

auth = GoogleProvider(
    client_id=CLIENT_ID,
    client_secret=CLIENT_SECRET,
    base_url=BASE_URL,
    required_scopes=["openid", "https://www.googleapis.com/auth/userinfo.email"],
)


def _token_email(token) -> str | None:
    """검증된 AccessToken에서 Google 이메일을 꺼낸다. 없으면 None."""
    if token is None:
        return None
    claims = token.claims or {}
    email = claims.get("email") or (claims.get("upstream_claims") or {}).get("email")
    return email.strip().lower() if isinstance(email, str) and email else None


def allowed_email_only(ctx: AuthContext) -> bool:
    """전역 AuthCheck: 허용 이메일이 아니면 모든 도구/리소스/프롬프트 거부 (fail-closed)."""
    email = _token_email(ctx.token)
    ok = email is not None and email == ALLOWED_EMAIL
    if not ok:
        log.warning("접근 거부: component=%s email=%s", getattr(ctx.component, "name", "?"), email or "(none)")
    return ok


def require_allowed_email() -> str:
    """도구 내부 공통 가드(이중 방어). 허용 이메일이 아니면 예외."""
    email = _token_email(get_access_token())
    if email is None or email != ALLOWED_EMAIL:
        raise PermissionError("not allowed")
    return email


mcp = FastMCP(
    name="investment-dashboard",
    auth=auth,
    middleware=[AuthMiddleware(auth=allowed_email_only)],
)


@mcp.tool
def ping() -> dict:
    """서버 생존/인증 확인. 대시보드 데이터는 다른 도구(search_stock → get_stock_summary 등)를 쓴다."""
    email = require_allowed_email()
    return {
        "ok": True,
        "server_time": datetime.now(KST).isoformat(timespec="seconds"),
        "email": email,
        "version": fastmcp.__version__,
    }


# ====================================================================== 대시보드 Flask 연동 (Gate 1)
import json  # noqa: E402
import re  # noqa: E402
from datetime import date  # noqa: E402

import requests  # noqa: E402
from urllib.parse import urlparse  # noqa: E402

DASH_BASE = os.getenv("MCP_DASH_BASE", "http://127.0.0.1:8000").rstrip("/")
DEFAULT_TIMEOUT = 30
MAX_TIMEOUT = 60
FIN_MAX_BYTES = 40_000
NOTE_FIELDS = {"idea": "투자아이디어", "assumptions": "핵심가정", "followup": "Follow-up 포인트", "risks": "Risk 포인트"}
NOTE_FIELD_BY_LABEL = {v: k for k, v in NOTE_FIELDS.items()}
NOTE_FIELD_BY_LABEL.update({"투자 아이디어": "idea", "핵심 가정": "assumptions", "follow-up": "followup", "followup 포인트": "followup",
                            "risk": "risks", "risk 포인트": "risks", "리스크": "risks"})
# telegram_report.ALIASES 와 같은 약칭표 (telethon 의존을 피하려고 복사). 바뀌면 함께 고칠 것.
ALIASES = {"현대일렉트릭": "HD현대일렉트릭", "하이닉스": "SK하이닉스", "s-oil": "S-Oil", "lselectric": "엘에스일렉트릭",
           "현대차": "현대자동차", "samg엔터": "SAMG엔터", "brk": "BRK.B"}
_ALIAS_NORM = {re.sub(r"\s+", "", k.lower()): v for k, v in ALIASES.items()}


def _api(path, params=None, timeout=DEFAULT_TIMEOUT, method="GET", body=None):
    """Flask 호출. 반환 (data, err). err 는 {"ok": False, "error": ..., "message": ...} 또는 None. 예외를 던지지 않는다."""
    timeout = min(timeout, MAX_TIMEOUT)
    try:
        if method == "GET":
            r = requests.get(DASH_BASE + path, params=params, timeout=timeout)
        else:
            r = requests.request(method, DASH_BASE + path, params=params, json=body, timeout=timeout)
    except requests.Timeout:
        return None, {"ok": False, "error": "timeout", "message": f"대시보드 응답 없음 ({timeout}s): {path}"}
    except requests.RequestException as e:
        return None, {"ok": False, "error": "dashboard_unreachable", "message": f"{type(e).__name__}: {path}"}
    try:
        data = r.json()
    except ValueError:
        return None, {"ok": False, "error": "bad_response", "message": f"HTTP {r.status_code} (JSON 아님): {path}"}
    if r.status_code >= 400:
        err = data.get("error") if isinstance(data, dict) else None
        msg = data.get("message") if isinstance(data, dict) else None
        return data, {"ok": False, "error": err or f"http_{r.status_code}", "message": msg or f"HTTP {r.status_code}: {path}", "status": r.status_code}
    return data, None


def _market(m):
    m = (m or "").strip().upper()
    return m if m in ("KR", "US") else None


def _code(market, code):
    c = (code or "").strip().upper()
    if market == "KR":
        c = c.replace(".KS", "").replace(".KQ", "")
        return c if re.fullmatch(r"\d{6}", c) else None
    c = c.replace("-", ".")
    return c if re.fullmatch(r"[A-Z0-9.]{1,10}", c) else None


def _target(market, code):
    """(market, code, err). 시장·코드 형식 검증."""
    m = _market(market)
    if not m:
        return None, None, {"ok": False, "error": "bad_market", "message": "market 은 'kr' 또는 'us'"}
    c = _code(m, code)
    if not c:
        return None, None, {"ok": False, "error": "bad_code", "message": "code 형식 오류 (한국 6자리 숫자, 미국 티커)"}
    return m, c, None


def _won(v):
    """원 → '1,131조 2,548억' (종목 탭 svWon 과 같은 표기)"""
    if v is None:
        return None
    sign = "-" if v < 0 else ""
    a = abs(v)
    eok = round(a / 1e8)
    if eok == 0:
        return "0" if a == 0 else f"{sign}{round(a / 1e4):,}만"
    jo, rest = divmod(eok, 10000)
    return f"{sign}{jo:,}조 {rest:,}억" if jo else f"{sign}{rest:,}억"


def _usd(v):
    """달러 → '$4.50T' / '$96.0B' / '$12.3M' (종목 탭 svUsd 와 같은 표기)"""
    if v is None:
        return None
    a = abs(v)
    if a >= 1e12:
        return f"${v / 1e12:.2f}T"
    if a >= 1e9:
        return f"${v / 1e9:.1f}B"
    if a >= 1e6:
        return f"${v / 1e6:.1f}M"
    return f"${v:,.0f}"


def _money(market, v):
    return _usd(v) if market == "US" else _won(v)


def _per_share(market, v):
    if v is None:
        return None
    return f"${v:.2f}" if market == "US" else f"{round(v):,}원"


def _shares(v):
    if v is None:
        return None
    return f"{v / 1e9:.1f}B주" if v >= 1e9 else f"{v / 1e6:.1f}M주" if v >= 1e6 else f"{round(v):,}주"


def _r(v, n=2):
    return None if v is None else round(v, n)


def _since(days):
    return (date.today() - timedelta(days=days)).isoformat()


def _trim(s, n):
    s = str(s or "")
    return s if len(s) <= n else s[: n - 1] + "…"


def _read_json_file(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- ① 검색
@mcp.tool
def search_stock(query: str) -> dict:
    """종목 검색: 이름·6자리 코드·미국 티커·약칭(하이닉스, 현대차 등) → market('kr'|'us') + code. 최대 10건.
    다른 도구를 부르기 전에 market/code 를 확정할 때 쓴다. 각 항목에 워치리스트 포함 여부(in_watchlist)가 있다."""
    require_allowed_email()
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "bad_query", "message": "검색어가 비어 있음"}
    alias = _ALIAS_NORM.get(re.sub(r"\s+", "", q.lower()))
    out, seen = [], set()
    for term in ([alias] if alias else []) + [q]:
        data, err = _api("/api/stock/search", {"q": term}, timeout=10)
        if err:
            return err
        for it in data or []:
            if it.get("wl_market") not in ("KR", "US"):
                continue   # 일본·유럽은 종목종합정보 탭 대상이 아님
            key = (it["wl_market"], it["wl_code"])
            if key in seen:
                continue
            seen.add(key)
            out.append({"market": it["wl_market"].lower(), "code": it["wl_code"], "name": it.get("name"),
                        "in_watchlist": bool(it.get("in_watchlist"))})
    res = {"ok": True, "query": q, "count": min(len(out), 10), "results": out[:10]}
    if alias:
        res["alias"] = f"{q} → {alias}"
    if not out:
        res["hint"] = "결과 없음. 미국 종목은 영문 회사명 또는 티커로, 한국 종목은 한글명 또는 6자리 코드로 검색"
    return res


WL_MAX_ITEMS = 20


def _wl_count(items):
    items = items or []
    return {"total": len(items), "kr": sum(1 for i in items if i.get("market") == "KR"),
            "us": sum(1 for i in items if i.get("market") == "US")}


def _watchlist_get():
    d, err = _api("/api/watchlist", timeout=15)
    if err:
        return err
    items = d.get("items") or []
    return {"ok": True, "count": _wl_count(items),
            "items": [{"market": (i.get("market") or "").lower(), "code": i.get("code"), "name": i.get("name"),
                       "name_kr": i.get("name_kr"), "added_at": i.get("added_at")} for i in items]}


def _watchlist_change(items, method):
    if not isinstance(items, list) or not 1 <= len(items) <= WL_MAX_ITEMS:
        return {"ok": False, "error": "bad_request", "message": f"items 는 1~{WL_MAX_ITEMS}개 항목의 목록"}
    adding = method == "POST"
    results, last_items, done = [], None, 0
    names = {}
    if not adding:
        pre = _watchlist_get()
        names = {(i["market"], i["code"]): i.get("name") for i in pre.get("items") or []}
    for it in items:
        it = it if isinstance(it, dict) else {}
        raw_m, raw_c = str(it.get("market") or ""), str(it.get("code") or "")
        market, code, terr = _target(raw_m, raw_c)
        row = {"market": (market or raw_m).lower(), "code": code or raw_c, "name": None}
        if terr:
            results.append({**row, "status": "bad_code", "message": terr.get("message")})
            continue
        d, err = _api("/api/watchlist", timeout=30, method=method, body={"market": market, "code": code})
        if err:
            st = err.get("status")
            status = "bad_code" if st == 400 else ("not_found" if st == 404 and adding else "error")
            results.append({**row, "status": status, "message": err.get("error") or err.get("message")})
            continue
        last_items = d.get("items")
        if adding:
            row["name"] = (d.get("item") or {}).get("name")
            status = "added" if d.get("added") else "already"
            done += status == "added"
        else:
            row["name"] = names.get((market.lower(), code))
            status = "removed" if d.get("removed") else "not_in_watchlist"
            done += status == "removed"
        results.append({**row, "status": status})
    if last_items is None:
        g = _watchlist_get()
        count = g.get("count") if g.get("ok") else None
    else:
        count = _wl_count(last_items)
    return {"ok": True, "results": results, ("added_count" if adding else "removed_count"): done, "count": count}


@mcp.tool
def get_watchlist() -> dict:
    """워치리스트 전체(추가된 순서). count={total, kr, us}, items=[{market(kr|us), code, name, name_kr, added_at}]."""
    require_allowed_email()
    out = _watchlist_get()
    log.info("get_watchlist total=%s", (out.get("count") or {}).get("total"))
    return out


@mcp.tool
def add_to_watchlist(items: list[dict]) -> dict:
    """워치리스트에 종목 추가. items=[{market(kr|us), code}] 1~20개. 넣기 전에 반드시 search_stock 으로 market 과 code 를 확정할 것.
    넣으면 대시보드가 그 종목의 재무 자료를 받기 시작하고, 다음 배치부터 브리프·리포트 대상이 된다.
    항목별 status: added(새로 넣음) | already(이미 있음) | not_found(종목 없음) | bad_code(형식 오류) | error. 한 항목이 실패해도 나머지는 계속 처리한다.
    반환: results, added_count, count(처리 후 전체 종목 수 total·kr·us)."""
    require_allowed_email()
    out = _watchlist_change(items, "POST")
    log.info("add_to_watchlist n=%d added=%s", len(items) if isinstance(items, list) else 0, out.get("added_count"))
    return out


@mcp.tool
def remove_from_watchlist(items: list[dict]) -> dict:
    """워치리스트에서 종목 삭제. items=[{market(kr|us), code}] 1~20개. 사용자가 명시적으로 빼 달라고 한 종목만 뺄 것.
    빼도 나의 판단 메모(save_note)와 이미 저장된 재무·리포트 자료는 지워지지 않는다.
    항목별 status: removed | not_in_watchlist(원래 없음) | bad_code(형식 오류) | error. 반환: results, removed_count, count(처리 후 total·kr·us)."""
    require_allowed_email()
    out = _watchlist_change(items, "DELETE")
    log.info("remove_from_watchlist n=%d removed=%s", len(items) if isinstance(items, list) else 0, out.get("removed_count"))
    return out


# ---------------------------------------------------------------- ② 요약
def _disclosure_items(market, code, days, limit=None):
    """공시 목록(날짜 필터·한 줄 요약). (items, err). KR 은 저장본 30분 TTL 이 지나면 DART 를 다시 읽는다(10초 안팎)."""
    data, err = _api("/api/stock/disclosures", {"market": market, "code": code}, timeout=30)
    if err:
        return None, err
    since = _since(days)
    extract_dir = os.path.join(BASE_DIR, "cache", "earnings_extract")
    items = []
    for it in data.get("items") or []:
        if (it.get("date") or "") < since:
            continue
        if market == "US":
            kind = it.get("form") or "SEC"
            line = f"[{kind}] {it.get('title') or ''}"
            row = {"date": it.get("date"), "kind": kind, "line": line, "report_date": it.get("report_date"), "url": it.get("url")}
        else:
            kind = "정기공시" if it.get("periodic") else "공시"
            line = f"[{kind}] {it.get('title') or ''}"
            row = {"date": it.get("date"), "kind": kind, "line": line, "rcept_no": it.get("rcept_no"), "url": it.get("url")}
            if it.get("remark"):
                row["remark"] = it["remark"]
            ex = _read_json_file(os.path.join(extract_dir, f"{it.get('rcept_no')}.json")) if it.get("rcept_no") else None
            if ex and ex.get("reason"):   # 잠정실적 추출 저장본 (공시 요약·텔레그램 공용)
                row["earnings_extract"] = {"period": ex.get("period"), "fs_type": ex.get("fs_type"), "unit": ex.get("unit"), "reason": ex.get("reason")}
        items.append(row)
        if limit and len(items) >= limit:
            break
    return items, None


def _summary(market, code):
    return _api("/api/stock/summary", {"market": market, "code": code}, timeout=30)


@mcp.tool
def get_stock_summary(market: str, code: str) -> dict:
    """종목 요약 한 장: 이름·거래소·현재가·등락률·시가총액·PER·PBR·fPER·fPBR·목표주가 평균·ROE·결산월·연결/별도·워치리스트 여부
    + 최근 공시 3건 + (한국) 사업 개요 저장본. 금액 표기: 한국 '조/억'(원), 미국 '$…B/M'. 기준 시각은 as_of.
    market: 'kr'|'us', code: 한국 6자리 코드 또는 미국 티커."""
    require_allowed_email()
    market, code, err = _target(market, code)
    if err:
        return err
    s, err = _summary(market, code)
    if err:
        return err
    disc, derr = _disclosure_items(market, code, 365, limit=3)
    overview = None
    if market == "KR":
        ov = _read_json_file(os.path.join(BASE_DIR, "business_overview_cache.json")) or {}
        overview = (ov.get(code) or {}).get("overview")
    cur = "USD" if market == "US" else "KRW"
    out = {
        "ok": True, "market": market.lower(), "code": code, "name": s.get("name"), "exchange": s.get("exchange"), "currency": cur,
        "price": _per_share(market, s.get("price")), "change_pct": _r(s.get("change_pct")), "prev_close": _per_share(market, s.get("prev_close")),
        "market_cap": _money(market, s.get("market_cap")), "market_cap_basis": s.get("market_cap_basis"), "shares": _shares(s.get("shares")),
        "per": _r(s.get("per"), 1), "pbr": _r(s.get("pbr")), "valuation_basis": s.get("valuation_basis"),
        "fper": _r(s.get("fper"), 1), "fpbr": _r(s.get("fpbr")), "forward_year": s.get("f_year"), "forward_eps": s.get("f_eps"), "forward_source": s.get("fsource"),
        "target_price_mean": _per_share(market, s.get("target_price_mean")), "opinion_mean": s.get("opinion_mean"), "opinion_scale": s.get("opinion_scale"),
        "analysts_n": s.get("analysts_n"),
        "roe_pct": _r(s.get("roe"), 1), "fiscal_month": s.get("fiscal_month"), "fs_div": s.get("fs_div_label"),
        "financials_ready": bool(s.get("financials_ready")), "in_watchlist": bool(s.get("in_watchlist")),
        "business_overview": overview,
        "recent_disclosures": disc if disc is not None else [], "disclosures_error": derr.get("message") if derr else None,
        "as_of": s.get("as_of"),
    }
    return out


# ---------------------------------------------------------------- ③ 재무 3표
_EPS_KEYS = {"eps_basic", "eps_diluted"}


def _fin_value(market, key, v):
    if v is None:
        return None
    if key in _EPS_KEYS:
        return round(v, 2) if market == "US" else round(v)
    return round(v / 1e6, 1) if market == "US" else round(v / 1e8, 1)


def _build_financials(market, fin, years, quarters, sheets, with_ttm=True):
    p = fin["periods"]
    annual = p["annual"][-years:] if years > 0 else []
    quarter = p["quarter"][-quarters:] if quarters > 0 else []
    ttm = p["ttm"][-quarters:] if (quarters > 0 and with_ttm) else []
    statements = {}
    for sheet in sheets:
        items = fin["statements"].get(sheet, {}).get("items", {})
        order = (fin.get("order") or {}).get(sheet) or list(items)
        rows = []
        for k in order:
            it = items.get(k)
            if not it:
                continue
            row = {"key": k, "label": it.get("label")}
            if annual:
                row["annual"] = {lb: _fin_value(market, k, (it.get("annual") or {}).get(lb)) for lb in annual}
            if quarter:
                row["quarter"] = {lb: _fin_value(market, k, (it.get("quarter") or {}).get(lb)) for lb in quarter}
            if ttm and sheet != "BS" and it.get("ttm"):
                row["ttm"] = {lb: _fin_value(market, k, it["ttm"].get(lb)) for lb in ttm}
            rows.append(row)
        statements[sheet] = rows
    m = fin.get("metrics") or {}
    metrics = {"annual": {lb: m.get("annual", {}).get(lb) for lb in annual}}
    if quarter:
        metrics["quarter"] = {lb: m.get("quarter", {}).get(lb) for lb in quarter}
    if ttm:
        metrics["ttm"] = {lb: m.get("ttm", {}).get(lb) for lb in ttm}
    return {"periods": {"annual": annual, "quarter": quarter, "ttm": ttm}, "statements": statements, "metrics": metrics}


@mcp.tool
def get_financials(market: str, code: str, years: int = 5, quarters: int = 4, statements: str = "all") -> dict:
    """재무 3표(저장본만, 외부 조회 없음). 단위: 한국 '억원', 미국 'USD M'(백만 달러); EPS 는 원/USD.
    years: 연간 기간 수(최대 10), quarters: 최근 분기 수(최대 20, 0 이면 연간만), statements: 'all'|'is'|'bs'|'cf'.
    annual 은 회계연도 말(YYYY.MM), quarter 는 3개월 값, ttm 은 4분기 누적(IS·CF). metrics 는 % (영업이익률·순이익률·ROE·부채비율·YoY).
    저장본이 없으면 error='not_cached' — 대시보드 종목종합정보에서 종목을 한 번 열면 생성된다. 응답이 40KB 를 넘으면 잘라서 돌려주고 hint 로 알린다."""
    require_allowed_email()
    market, code, err = _target(market, code)
    if err:
        return err
    years = max(1, min(int(years or 5), 10))
    quarters = max(0, min(int(quarters or 0), 20))
    st = (statements or "all").strip().lower()
    sheets = {"all": ["IS", "BS", "CF"], "is": ["IS"], "bs": ["BS"], "cf": ["CF"]}.get(st)
    if not sheets:
        return {"ok": False, "error": "bad_statements", "message": "statements 는 all|is|bs|cf"}
    fin, err = _api("/api/stock/financials", {"market": market, "code": code, "years": "10" if years > 5 else "5", "cache_only": "1"}, timeout=10)
    if err:
        if err.get("error") == "not_cached":
            return {"ok": False, "error": "not_cached", "hint": "대시보드 종목종합정보에서 종목을 한 번 열면 생성됨", "market": market.lower(), "code": code}
        return err
    unit = "USD M (백만 달러), EPS 는 USD" if market == "US" else "억원, EPS 는 원"
    base = {"ok": True, "market": market.lower(), "code": code, "name": fin.get("name"), "unit": unit, "fiscal_month": fin.get("fiscal_month"),
            "fs_div": fin.get("fs_div_label"), "cache_updated_at": fin.get("cache_updated_at"), "notes": fin.get("notes") or [],
            "warnings": fin.get("warnings") or [], "missing": [f"{x.get('sheet')}:{x.get('label')}" for x in (fin.get("missing") or [])]}
    # 40KB 상한: ttm 제거 → 분기 축소 → 연간 축소 순으로 줄인다
    plan = [(years, quarters, True), (years, quarters, False), (years, min(quarters, 4), False), (years, 0, False),
            (min(years, 5), 0, False), (3, 0, False)]
    out = None
    for y, q, t in plan:
        body = _build_financials(market, fin, y, q, sheets, t)
        out = dict(base, **body)
        size = len(json.dumps(out, ensure_ascii=False))
        if size <= FIN_MAX_BYTES:
            if (y, q, t) != (years, quarters, True):
                out["hint"] = f"응답 상한(40KB) 때문에 years={y}, quarters={q}{'' if t else ', ttm 제외'} 로 줄였음. 더 보려면 statements 를 하나만 지정하거나 years 를 줄일 것"
            return out
    out["hint"] = "응답 상한(40KB)을 넘어 최소 범위로 줄였음. statements 를 하나만 지정할 것"
    return out


# ---------------------------------------------------------------- ④ 밸류에이션
def _band_position(cur, band):
    """현재 배수가 밴드(p10~p90) 어디쯤인지 한 줄"""
    if cur is None or not band:
        return None
    pts = [(10, band.get("p10")), (25, band.get("p25")), (50, band.get("p50")), (75, band.get("p75")), (90, band.get("p90"))]
    pts = [(p, v) for p, v in pts if v is not None]
    if not pts:
        return None
    if cur < pts[0][1]:
        return f"P{pts[0][0]} 아래 (역사적 하단)"
    for (p1, v1), (p2, v2) in zip(pts, pts[1:]):
        if v1 <= cur < v2:
            return f"P{p1}~P{p2} 사이"
    return f"P{pts[-1][0]} 위 (역사적 상단)"


def _pct_rank(cur, series, key):
    vals = [x.get(key) for x in (series or []) if x.get(key) is not None]
    if cur is None or not vals:
        return None
    return round(100.0 * sum(1 for v in vals if v <= cur) / len(vals))


@mcp.tool
def get_valuation(market: str, code: str) -> dict:
    """밸류에이션: TTM PER·PBR(현재 시가총액 기준), fPER·fPBR(컨센서스), PER·PBR 밴드(P10~P90)와 현재 위치·역사적 백분위,
    연도별 EPS/BPS, 주식수, 기준일. 한국 밴드는 배치 저장본(valuation_bands.json), 미국은 재무 저장본으로 계산한 하루 저장본.
    밴드가 없으면 band=None 과 band_error 를 돌려준다."""
    require_allowed_email()
    market, code, err = _target(market, code)
    if err:
        return err
    s, err = _summary(market, code)
    if err:
        return err
    band, berr = _api(f"/api/valuation/band/{code}", {"market": market} if market == "US" else None, timeout=30)
    out = {
        "ok": True, "market": market.lower(), "code": code, "name": s.get("name"),
        "price": _per_share(market, s.get("price")), "market_cap": _money(market, s.get("market_cap")), "shares": _shares(s.get("shares")),
        "per_ttm": _r(s.get("per"), 1), "pbr_ttm": _r(s.get("pbr")), "valuation_basis": s.get("valuation_basis"),
        "fper": _r(s.get("fper"), 1), "fpbr": _r(s.get("fpbr")), "forward_year": s.get("f_year"), "forward_eps": s.get("f_eps"), "forward_bps": s.get("f_bps"),
        "forward_source": s.get("fsource"), "forward_as_of": s.get("f_asof"),
        "roe_pct": _r(s.get("roe"), 1), "as_of": s.get("as_of"),
    }
    if berr or not band:
        out["band"] = None
        out["band_error"] = (berr or {}).get("message") or (berr or {}).get("error") or "밴드 없음"
        return out
    series = band.get("series") or []
    out["band"] = {
        "basis": band.get("basis"), "ttm_end": band.get("ttm_end"), "computed_at": band.get("computed_at"),
        "months_n": len(series), "series_from": series[0].get("date") if series else None, "series_to": series[-1].get("date") if series else None,
        "per_band": band.get("per_band"), "pbr_band": band.get("pbr_band"),
        "per_position": _band_position(s.get("per"), band.get("per_band")), "per_percentile": _pct_rank(s.get("per"), series, "per"),
        "pbr_position": _band_position(s.get("pbr"), band.get("pbr_band")), "pbr_percentile": _pct_rank(s.get("pbr"), series, "pbr"),
        "eps_by_year": band.get("eps_by_year"), "bps_by_year": band.get("bps_by_year"),
        "latest_eps": band.get("latest_eps"), "latest_bps": band.get("latest_bps"), "latest_eps_year": band.get("latest_eps_year"),
        "eps_unit": "USD" if market == "US" else "원",
        "approx_share_months": band.get("approx_share_months"),
    }
    return out


# ---------------------------------------------------------------- ⑤ 공시
@mcp.tool
def get_disclosures(market: str, code: str, days: int = 90) -> dict:
    """최근 공시 목록(최대 365일). 한국: DART 전체 공시(임원·주요주주 거래 제외), 정기공시 표시, 잠정실적 공시는 추출 요약(earnings_extract) 첨부.
    미국: SEC 10-K·10-Q·8-K·DEF 14A 목록 + 8-K 실적 보도자료 저장본의 AI 요약(있을 때). AI 호출·새 요약 생성은 하지 않는다.
    각 항목 line 은 '[종류] 제목' 한 줄."""
    require_allowed_email()
    market, code, err = _target(market, code)
    if err:
        return err
    days = max(1, min(int(days or 90), 365))
    items, err = _disclosure_items(market, code, days)
    if err:
        return err
    out = {"ok": True, "market": market.lower(), "code": code, "days": days, "since": _since(days), "count": len(items), "items": items}
    if market == "US":
        k, kerr = _api("/api/stock/sec8k", {"code": code}, timeout=10)
        if not kerr and k:
            since = _since(days)
            pr = []
            for it in k.get("items") or []:
                if (it.get("date") or "") < since:
                    continue
                sm = it.get("summary") or {}
                pr.append({"date": it.get("date"), "exhibit": it.get("exhibit"), "filename": it.get("filename"),
                           "line": f"[8-K 실적] {sm.get('분기') or ''} " + _trim((sm.get("실적핵심") or [""])[0], 160) if sm else f"[8-K 실적] {it.get('filename')} (요약 없음)",
                           "summary": sm or None, "drive": it.get("drive")})
            out["earnings_press_releases"] = pr
    return out


# ---------------------------------------------------------------- ⑥ 리포트
@mcp.tool
def get_reports(market: str, code: str, months: int = 3, limit: int = 20) -> dict:
    """증권사 리포트 저장본(텔레그램 리포트 DB, 최대 3개월): 날짜·증권사·제목·투자의견·목표가(이전 목표가·변경)·AI 요약·추정실적,
    집계(목표가 평균/최소/최대·상승여력·의견 분포·컨센서스 추정). 새 검색·다운로드·AI 정리는 시작하지 않는다.
    목표가·추정실적 단위: 한국 원·억원, 미국 USD·USD M. 원문 PDF 는 Drive 경로 문자열(drive)만."""
    require_allowed_email()
    market, code, err = _target(market, code)
    if err:
        return err
    months = max(1, min(int(months or 3), 3))
    limit = max(1, min(int(limit or 20), 100))
    rp, err = _api("/api/stock/reports", {"market": market, "code": code, "start": "0", "ai_limit": "0"}, timeout=30)
    if err:
        return err
    since = _since(30 * months)
    items = []
    for it in rp.get("items") or []:
        if (it.get("date") or "")[:10] < since:
            continue
        items.append({
            "date": (it.get("date") or "")[:10], "broker": it.get("broker"), "analyst": it.get("analyst"), "title": it.get("title"), "type": it.get("type"),
            "opinion": it.get("opinion"), "target": it.get("target"), "prev_target": it.get("prev_target"), "target_change": it.get("target_change"),
            "summary": it.get("summary") or [], "estimates": it.get("estimates") or [], "flags": it.get("flags") or [],
            "ai_status": it.get("ai_status"), "drive": it.get("drive"),
        })
        if len(items) >= limit:
            break
    agg = rp.get("aggregate") or {}
    cur = "USD" if market == "US" else "KRW"
    return {
        "ok": True, "market": market.lower(), "code": code, "name": rp.get("name"), "currency": cur,
        "period": {"from": since, "to": date.today().isoformat()}, "last_search": rp.get("last_search"),
        "total_in_db": rp.get("count"), "count": len(items), "items": items,
        "aggregate": {k: agg.get(k) for k in ("brokers_n", "reports_ok", "reports_total", "target_mean", "target_min", "target_max",
                                              "target_upside_pct", "opinion_dist", "estimates")},
        "drive_dir": (rp.get("drive") or {}).get("dir"),
    }


# ---------------------------------------------------------------- ⑦⑧ 컨콜
def _calls_us(code):
    return _api("/api/stock/calls", {"market": "US", "code": code, "start": "0"}, timeout=30)


def _quarter_rows(calls):
    return [{"quarter": q.get("quarter"), "period_end": q.get("label"), "filed": q.get("filed"), "transcript": q.get("transcript"),
             "summary": q.get("summary_status"), "translation_ko": bool(q.get("translation"))} for q in calls.get("quarters") or []]


@mcp.tool
def get_call_summary(market: str, code: str, quarter: str | None = None) -> dict:
    """실적 컨콜 요약 저장본. 미국: 분기(예 '2027Q2', 회계연도 기준)별 AI 요약(실적핵심·가이던스·전망·리스크·질의응답·톤)과 사용 가능한 분기 목록.
    quarter 를 비우면 요약이 있는 최근 분기 1건. 한국: 실적발표·컨콜 관련 증권사 리포트·텔레그램 메모 목록(저장본).
    새 녹취록 수집·요약 생성은 하지 않는다 (없으면 status 로 알림)."""
    require_allowed_email()
    market, code, err = _target(market, code)
    if err:
        return err
    if market == "KR":
        d, err = _api("/api/stock/calls", {"market": "KR", "code": code}, timeout=30)
        if err:
            return err
        items = [{"source": it.get("source"), "date": it.get("date"), "broker": it.get("broker") or it.get("channel"), "title": _trim(it.get("title"), 200),
                  "summary": it.get("summary") or [], "opinion": it.get("opinion"), "target": it.get("target"), "ai_status": it.get("ai_status")}
                 for it in d.get("items") or []]
        return {"ok": True, "market": "kr", "code": code, "name": d.get("name"), "note": "한국 종목은 컨콜 녹취록 대신 실적발표·컨콜 관련 리포트·메모 목록",
                "count": len(items), "items": items[:30]}
    calls, err = _calls_us(code)
    if err:
        return err
    rows = _quarter_rows(calls)
    qs = calls.get("quarters") or []
    if not qs:
        return {"ok": False, "error": "not_cached", "message": "재무 저장본이 없어 분기 목록을 만들 수 없음", "hint": "대시보드에서 종목을 한 번 열 것"}
    if quarter:
        pick = next((q for q in qs if q.get("quarter") == quarter.strip().upper()), None)
        if not pick:
            return {"ok": False, "error": "bad_quarter", "message": f"분기 {quarter} 없음", "available": rows}
    else:
        pick = next((q for q in qs if q.get("summary")), None)
        if not pick:
            return {"ok": False, "error": "not_cached", "message": "요약된 분기가 없음", "hint": "대시보드 컨콜 섹션에서 요약을 만든 뒤 조회", "available": rows}
    out = {"ok": True, "market": "us", "code": code, "name": calls.get("name"), "quarter": pick.get("quarter"), "period_end": pick.get("label"),
           "filed": pick.get("filed"), "transcript": pick.get("transcript"), "summary_status": pick.get("summary_status"),
           "summary": pick.get("summary"), "available": rows}
    if not pick.get("summary"):
        out["hint"] = "이 분기는 요약이 없음 (녹취록 " + ("있음" if pick.get("transcript") == "ok" else "없음") + "). 대시보드에서 요약 생성 필요"
    return out


@mcp.tool
def get_call_comparison(market: str, code: str) -> dict:
    """직전 분기 vs 이번 분기 컨콜 비교 저장본(미국만). 한줄결론·실적·가이던스이행·가이던스변화·경영진view·리스크변화·섹터전망·자본배분·
    직전언급추적·질문초점변화 + 키워드 빈도(직전/이번/증감). 최근 분기부터 저장된 비교를 찾아 1건 돌려주며, 없으면 error='not_cached' (생성하지 않음)."""
    require_allowed_email()
    market, code, err = _target(market, code)
    if err:
        return err
    if market != "US":
        return {"ok": False, "error": "not_supported", "message": "컨콜 비교는 미국 종목만"}
    calls, err = _calls_us(code)
    if err:
        return err
    qs = [q for q in calls.get("quarters") or [] if q.get("transcript") == "ok"]
    checked = []
    for q in qs[:4]:
        d, derr = _api("/api/stock/calls/compare", {"code": code, "quarter": q["quarter"]}, timeout=10)
        if derr:
            checked.append({"quarter": q["quarter"], "status": derr.get("error")})
            continue
        if d.get("status") == "ok":
            return {"ok": True, "market": "us", "code": code, "name": calls.get("name"), "quarter": d.get("quarter"), "prev_quarter": d.get("prev_quarter"),
                    "generated_at": d.get("at"), "model": d.get("model"), "compare": d.get("compare"), "keyword_freq": d.get("키워드빈도")}
        checked.append({"quarter": q["quarter"], "status": d.get("status"), "ready": d.get("ready"), "missing": d.get("missing")})
    return {"ok": False, "error": "not_cached", "message": "저장된 컨콜 비교 없음", "hint": "대시보드 컨콜 섹션에서 '직전 분기와 비교' 를 만든 뒤 조회",
            "checked": checked}


# ---------------------------------------------------------------- ⑨ 나의 판단
def _note_public(n):
    n = n or {}
    return {"name": n.get("name"), "version": n.get("version"), "created_at": n.get("created_at"), "updated_at": n.get("updated_at"),
            "fields": {k: (n.get("fields") or {}).get(k) for k in NOTE_FIELDS}, "field_labels": NOTE_FIELDS,
            "memos": [{"id": m.get("id"), "at": m.get("at"), "text": m.get("text")} for m in n.get("memos") or []],
            "history": [{"at": h.get("at"), "field": h.get("field"), "label": h.get("label"), "before": _trim(h.get("before"), 300), "after": _trim(h.get("after"), 300)}
                        for h in (n.get("history") or [])[:30]],
            "has_content": bool(n.get("has_content"))}


@mcp.tool
def get_notes(market: str, code: str) -> dict:
    """나의 판단 읽기: 4칸(idea=투자아이디어, assumptions=핵심가정, followup=Follow-up 포인트, risks=Risk 포인트) + 날짜 메모(memos) + 변경 이력(history, 최신순 30건)."""
    require_allowed_email()
    market, code, err = _target(market, code)
    if err:
        return err
    d, err = _api("/api/stock/notes", {"market": market, "code": code}, timeout=10)
    if err:
        return err
    return {"ok": True, "market": market.lower(), "code": code, "note": _note_public(d.get("note"))}


@mcp.tool
def save_note(market: str, code: str, field: str, text: str, date_memo: str = "") -> dict:
    """나의 판단 저장(종목 판단 네 칸을 쓰는 도구). field 는 idea|assumptions|followup|risks (한글 이름도 허용) 중 하나, text 로 그 칸을 통째로 바꾼다
    (기존 내용은 변경 이력에 남고 Drive 마크다운에도 반영). date_memo 를 주면 날짜 메모 1건을 추가로 남긴다. 저장 후 전체 노트를 돌려준다.
    칸을 비우려면 text='' 를 보낼 것."""
    require_allowed_email()
    market, code, err = _target(market, code)
    if err:
        return err
    f = (field or "").strip()
    key = f if f in NOTE_FIELDS else NOTE_FIELD_BY_LABEL.get(f) or NOTE_FIELD_BY_LABEL.get(f.lower())
    if key not in NOTE_FIELDS:
        return {"ok": False, "error": "bad_field", "message": "field 는 idea|assumptions|followup|risks 중 하나", "field_labels": NOTE_FIELDS}
    cur, err = _api("/api/stock/notes", {"market": market, "code": code}, timeout=10)
    if err:
        return err
    version = (cur.get("note") or {}).get("version", 0)
    body = {"market": market, "code": code, "fields": {key: text if text is not None else ""}, "version": version}
    d, err = _api("/api/stock/notes", timeout=30, method="PUT", body=body)
    if err:
        if err.get("error") == "conflict":
            return {"ok": False, "error": "conflict", "message": "다른 곳에서 먼저 수정됨. 다시 시도할 것"}
        return err
    out = {"ok": True, "market": market.lower(), "code": code, "field": key, "label": NOTE_FIELDS[key], "changed": d.get("changed") or [],
           "export": d.get("export")}
    note = d.get("note")
    if (date_memo or "").strip():
        m, merr = _api("/api/stock/notes/memo", timeout=30, method="POST", body={"market": market, "code": code, "text": date_memo.strip(), "source": "대시보드"})
        if merr:
            out["memo_error"] = merr.get("message") or merr.get("error")
        else:
            out["memo"] = m.get("memo")
            note = m.get("note") or note
    out["note"] = _note_public(note)
    log.info("save_note %s %s field=%s changed=%s", market, code, key, out["changed"])
    return out


# ---------------------------------------------------------------- ⑩ 주식시황 정리
MV_SOURCE_KO = {"알상무": "alsangmu", "안물라": "anmulla", "윤지호": "yoonjiho", "김탁": "kimtak", "탁튜브": "kimtak"}


@mcp.tool
def save_market_view(source: str, date: str, program: str, one_line: str, buy_plan: str, comments: list[dict], full_md: str) -> dict:
    """주식시황 정리 저장. source 는 alsangmu|anmulla|yoonjiho|kimtak (한글 알상무/안물라/윤지호/김탁도 허용), date 는 방송일 YYYY-MM-DD,
    program 은 방송명(예: 지표추적자). one_line=한 줄 요약, buy_plan=매수계획(마크다운), comments=[{name, level, comment}] 종목·지수별 발언,
    full_md=정리 전문(마크다운). 같은 source·date·program 이면 덮어쓴다."""
    require_allowed_email()
    src = (source or "").strip()
    src = MV_SOURCE_KO.get(src, src.lower())
    body = {"source": src, "date": (date or "").strip(), "program": program or "", "one_line": one_line or "", "buy_plan": buy_plan or "",
            "comments": comments or [], "full_md": full_md or ""}
    d, err = _api("/api/market-views", timeout=30, method="POST", body=body)
    if err:
        return err
    it = d.get("item") or {}
    log.info("save_market_view id=%s bytes=%d", it.get("id"), len(full_md or ""))
    return {"ok": True, "id": it.get("id"), "source": it.get("source"), "date": it.get("date"), "program": it.get("program"),
            "saved_at": it.get("saved_at"), "bytes": len(full_md or "")}


@mcp.tool
def get_market_views(source: str = "", id: str = "") -> dict:
    """주식시황 정리 읽기. id 를 주면 그 항목 전체(full_md 포함). 없으면 출처별 최신 정리(full_md 제외)와 지난 방송 목록. source(alsangmu|anmulla|yoonjiho|kimtak, 한글 허용)로 한 출처만."""
    require_allowed_email()
    if (id or "").strip():
        d, err = _api("/api/market-views/item", {"id": id.strip()}, timeout=15)
        if err:
            return err
        return {"ok": True, "item": d.get("item")}
    d, err = _api("/api/market-views", timeout=15)
    if err:
        return err
    src = (source or "").strip()
    src = MV_SOURCE_KO.get(src, src.lower())
    out = []
    for s in d.get("sources") or []:
        if src and s.get("key") != src:
            continue
        latest = dict(s["latest"]) if s.get("latest") else None
        if latest:
            latest.pop("full_md", None)
        out.append({"key": s.get("key"), "label": s.get("label"), "latest": latest, "history": s.get("history") or []})
    return {"ok": True, "sources": out}


RV_SOURCE_KO = {"김경민": "kimkyungmin", "김학렬": "kimhakryul", "빠숑": "kimhakryul", "월부": "wolbu", "너나위": "wolbu",
                "월급쟁이부자들": "wolbu", "기타": "etc"}
RV_SOURCES = ("kimkyungmin", "kimhakryul", "wolbu", "etc")


def _rv_source(source):
    """부동산 화자 → 저장용 키(re_ 접두어). 목록 밖이면 None"""
    s = (source or "").strip()
    s = RV_SOURCE_KO.get(s, s.lower())
    if s.startswith("re_"):
        s = s[3:]
    return f"re_{s}" if s in RV_SOURCES else None


@mcp.tool
def save_realestate_view(source: str, date: str, program: str, one_line: str, impact: str, comments: list[dict], full_md: str) -> dict:
    """부동산시황 정리 저장(대시보드 '부동산시황 정리' 탭). source 는 kimkyungmin|kimhakryul|wolbu|etc (한글 김경민/김학렬/빠숑/월부/너나위/월급쟁이부자들/기타도 허용).
    목록에 없는 화자는 etc 로 넣고 program 에 채널·화자명을 적는다. date=방송일 YYYY-MM-DD, program=채널·영상명(30자 안쪽 권장), one_line=한 줄 요약,
    impact=우리 매수 조건에 미치는 영향(마크다운), comments=[{name, level, comment}] 지역·주제별 발언(각 300자 이하),
    full_md=정리 전문(마크다운, 영상 링크·교차확인 포함). 같은 source·date·program 이면 덮어쓴다."""
    require_allowed_email()
    src = _rv_source(source)
    if not src:
        return {"ok": False, "error": "bad_request", "message": f"source 는 {'|'.join(RV_SOURCES)} 중 하나 (한글 {'/'.join(RV_SOURCE_KO)} 허용)"}
    body = {"source": src, "date": (date or "").strip(), "program": program or "", "one_line": one_line or "", "buy_plan": impact or "",
            "comments": comments or [], "full_md": full_md or ""}
    d, err = _api("/api/market-views", timeout=30, method="POST", body=body)
    if err:
        return err
    it = d.get("item") or {}
    log.info("save_realestate_view id=%s bytes=%d", it.get("id"), len(full_md or ""))
    return {"ok": True, "id": it.get("id"), "source": it.get("source"), "date": it.get("date"), "program": it.get("program"),
            "saved_at": it.get("saved_at"), "bytes": len(full_md or "")}


@mcp.tool
def get_realestate_views(source: str = "", id: str = "") -> dict:
    """부동산시황 정리 읽기. id 를 주면 그 항목 전체(full_md 포함). 없으면 화자별 최신 정리(full_md 제외)와 지난 방송 목록.
    source(kimkyungmin|kimhakryul|wolbu|etc, 한글 허용)로 한 화자만. buy_plan 칸이 '우리 조건에 미치는 영향'이다. 삭제는 delete_market_view."""
    require_allowed_email()
    if (id or "").strip():
        d, err = _api("/api/market-views/item", {"id": id.strip()}, timeout=15)
        if err:
            return err
        return {"ok": True, "item": d.get("item")}
    src = ""
    if (source or "").strip():
        src = _rv_source(source)
        if not src:
            return {"ok": False, "error": "bad_request", "message": f"source 는 {'|'.join(RV_SOURCES)} 중 하나 (한글 허용)"}
    d, err = _api("/api/market-views", {"category": "realestate"}, timeout=15)
    if err:
        return err
    out = []
    for s in d.get("sources") or []:
        if src and s.get("key") != src:
            continue
        latest = dict(s["latest"]) if s.get("latest") else None
        if latest:
            latest.pop("full_md", None)
        out.append({"key": s.get("key"), "label": s.get("label"), "latest": latest, "history": s.get("history") or []})
    return {"ok": True, "category": "realestate", "sources": out}


def _re_eok(v):
    if v is None:
        return None
    t = f"{round(v / 10000, 2):.2f}"
    return (t[:-1] if t.endswith("0") else t) + "억"


_RE_DIR = {"EE": "동향", "WW": "서향", "SS": "남향", "NN": "북향", "ES": "남동향", "WS": "남서향", "EN": "북동향", "WN": "북서향"}


_RE_GRADE = {3: "🟣", 2: "🔴", 1: "🟡"}


def _re_drop_key(x):
    p = x.get("pct_vs_avg")
    return (p is None, p if p is not None else 0)


def _re_listing(x):
    return {"dong": x.get("dong"), "floor": x.get("floor") if x.get("floor") is not None else x.get("floor_text"), "total_floor": x.get("total_floor"),
            "direction": _RE_DIR.get(x.get("direction"), x.get("direction")), "price": _re_eok(x.get("price")), "price_max": _re_eok(x.get("price_max")) if x.get("price_max") != x.get("price") else None,
            "pct_vs_avg": x.get("pct_avg"), "pct_vs_max": x.get("pct_max"), "grade": _RE_GRADE.get(x.get("level"), ""),
            "kind": "세 낀" if x.get("tenant") else "일반", "check_needed": bool(x.get("check")), "low_floor": bool(x.get("low")),
            "first_listed": x.get("exposure_date"), "realtors": x.get("realtor_count"), "filtered_out": not x.get("passes_filters", True),
            "link": x.get("link")}


def _re_min(m):
    if not m:
        return None
    return {"price": _re_eok(m.get("price")), "grade": _RE_GRADE.get(m.get("level"), ""), "low_floor": bool(m.get("low")),
            "check_needed": bool(m.get("check")), "count_at_min": m.get("count_at_min")}


def _re_trade(t):
    if not t:
        return None
    return {"date": t.get("date"), "amount": _re_eok(t.get("amount")), "apt": t.get("apt_nm"), "floor": t.get("floor"),
            "registered": {True: "등기", False: "등기 전"}.get(t.get("registered"), "정보 없음")}


@mcp.tool
def get_realestate_tracker(complex: str = "") -> dict:
    """부동산 매물 추적(읽기 전용). 단지·평형별 기준가(2026년 1~9월 고점 평균가와 -10%·-15%·-20%, 참고값: 2026년 최고가·역사적·21~22년 전고점),
    세 낀/일반 매물 최저가와 등급(🟡 -10% 이하·🔴 -15% 이하·🟣 -20% 이하, 텔레그램 알림은 🔴·🟣와 지정가 🚨만), 등급에 걸린 매물 목록,
    실거래·매물 갱신 시각. 단지 순서는 대시보드 표와 같다(구·법정동 묶음).
    KB시세(일반가·하한·상한, 대표 타입=시세가 있는 타입 중 세대수 최다, 시세기준일)도 준다.
    complex(단지명 일부 또는 네이버 단지 번호)를 주면 그 단지의 현재 매물 전체(가격순)도 준다. 금액은 억 단위 문자열."""
    require_allowed_email()
    d, err = _api("/api/realestate/tracker", timeout=30)
    if err:
        return err
    q = re.sub(r"\s+", "", (complex or "").strip())
    cxs = d.get("complexes") or []
    keys = None
    if q:
        keys = {c["key"] for c in cxs if q == str(c.get("naver_complex_no")) or q in re.sub(r"\s+", "", c.get("name") or "")}
        if not keys:
            return {"ok": False, "error": "not_found", "message": f"추적 중인 단지에 '{complex}' 없음", "complexes": [c.get("name") for c in cxs]}
    rows = []
    for r in d.get("rows") or []:
        if keys is not None and r["key"] not in keys:
            continue
        b, l, pm, at, pp, kb = r["basis"], r["listings"], r.get("period_max") or {}, r["all_time"], r["prev_peak"], r.get("kb") or {}
        ls = r["detail"]["listings"]
        item = {
            "complex": r["name"], "area": r["area_name"],
            "kb": {"general": _re_eok(kb.get("mid")), "low": _re_eok(kb.get("low")), "high": _re_eok(kb.get("high")),
                   "type": kb.get("type"), "households": kb.get("households"), "price_date": kb.get("price_date"),
                   "base_date": kb.get("base_date")} if kb else None,
            "basis": {"status": b["status"], "note": b.get("note"), "reason": b.get("reason"), "peak_avg": _re_eok(b.get("avg")),
                      "trades": b.get("count"), "window_days": b.get("window_days"), "minus10": _re_eok(b.get("d10")), "minus15": _re_eok(b.get("d15")),
                      "minus20": _re_eok(b.get("d20"))},
            "reference": {
                "period_max": {"amount": _re_eok(pm.get("amount")), "date": pm.get("date"), "registered": _re_trade(pm)["registered"] if pm else None,
                               "minus10": _re_eok(pm.get("d10")), "minus15": _re_eok(pm.get("d15")), "minus20": _re_eok(pm.get("d20")),
                               "pct_now_vs_max": pm.get("pct")} if pm else None,
                "all_time": {"max": _re_trade(at.get("max")), "peak_avg": _re_eok((at.get("avg") or {}).get("avg")), "trades": (at.get("avg") or {}).get("count")},
                "prev_peak": {"max": _re_trade(pp.get("max")), "pct_now_vs_max": pp.get("pct"), "peak_avg": _re_eok((pp.get("avg") or {}).get("avg")),
                              "trades": (pp.get("avg") or {}).get("count"), "pct_now_vs_avg": pp.get("pct_avg")},
            },
            "now": {"min_tenant": _re_min(l.get("min_tenant")), "min_normal": _re_min(l.get("min_normal")), "pct_min_vs_avg": l.get("pct_avg"),
                    "count_tenant": l.get("count_tenant"), "count_normal": l.get("count_normal"), "count_check_needed": l.get("count_check"),
                    "count_filtered_out": l.get("count_filtered")},
            "graded_listings": [_re_listing(x) for x in ls if x.get("level") in (1, 2, 3) and x.get("passes_filters", True)],
            "recent_trade": _re_trade(r.get("recent")),
            "trades_updated_at": r.get("trades_fetched_at"), "listings_updated_at": r.get("listings_collected_at"),
        }
        if keys is not None:
            item["listings"] = [_re_listing(x) for x in ls]
        rows.append(item)
    out = {"ok": True, "labels": d.get("labels"), "summary_generated_at": d.get("summary_generated_at"),
            "check_needed_means": "입주 가능 표기 있음 — 임대차 확인 필요", "low_floor_max": d.get("low_floor_max"),
            "complexes": [{"name": c.get("name"), "naver_complex_no": c.get("naver_complex_no"), "gu": c.get("gu_name"),
                           "trades_status": (c.get("trades_status") or {}).get("status"), "molit_names": c.get("molit_names"),
                           "listings_updated_at": c.get("listings_collected_at"), "kb_complex_no": c.get("kb_complex_no") or None,
                           "kb_updated_at": c.get("kb_collected_at")} for c in cxs if keys is None or c["key"] in keys],
            "kb_price_dates": d.get("kb_price_dates"),
            "rows": rows}
    while len(json.dumps(out, ensure_ascii=False)) > RESP_MAX:
        longest = max(rows, key=lambda x: len(x.get("listings") or x["graded_listings"]), default=None)
        lst = "listings" if longest and longest.get("listings") else "graded_listings"
        if not longest or len(longest[lst]) <= 1:
            break
        kept = sorted(longest[lst], key=_re_drop_key)[:len(longest[lst]) // 2]
        longest[lst] = kept
        longest[f"{lst}_truncated"] = True
        out["truncated_note"] = f"응답 {RESP_MAX // 1000}KB 상한 때문에 매물 목록을 줄였음 — 기준가(고점 평균가) 대비 하락률이 큰 순으로 남김"
    return out


def _scan_min_result(d):
    """judge_mode min_price 프로필 결과를 MCP 응답 모양으로."""
    unit = lambda u: {"type": u.get("type_name"), "excl_area": u.get("excl_area"), "dong": u.get("dong"), "floor": u.get("floor_text") or u.get("floor"),
                      "direction": u.get("direction_ko"), "price": _re_eok(u.get("price")), "tenant": bool(u.get("tenant")),
                      "tags": [x for x, on in (("저층", u.get("low")), ("확인 필요", u.get("check")), ("구조 확인 필요", u.get("struct_check"))) if on],
                      "url": u.get("url")}
    row = lambda r, full=True: {"gu": r.get("gu"), "dong": r.get("dong_name"), "name": r.get("name"), "households": r.get("households"),
                                "build_year": r.get("build_year"), "approval_date": r.get("approval_date"), "area": f"전용 {r.get('area_label')}㎡",
                                "min_price": _re_eok(r.get("min_price")), "tenant_min_price": _re_eok(r.get("tenant_min_price")),
                                "listings_count": r.get("units_total"), "kb_general": _re_eok(r.get("kb_mid")),
                                "flags": [x for x, on in (("입지 확인 필요", r.get("loc_check")), ("구조 확인 필요", r.get("struct_check")),
                                                          ("최저 호가 저층", r.get("low_min"))) if on],
                                "naver_url": r.get("naver_url"), **({"listings": [unit(u) for u in r.get("units") or []]} if full else {})}
    rnd = d.get("round") or {}
    return {"ok": True, "profile": d.get("profile"), "title": d.get("title"), "judge_mode": "min_price", "condition": d.get("condition_text"),
            "card_tag": d.get("card_tag"),
            "scan": {k: rnd.get(k) for k in ("started_at", "finished_at", "status", "message", "kb_requests", "naver_requests",
                                             "complexes_done", "complexes_tried")} if rnd else None,
            "complexes": [row(r) for r in d.get("complexes") or []],
            "near": [dict(row(r, False), kind=r.get("kind"), kind_text=(d.get("near_text") or {}).get(r.get("kind")), gap=r.get("gap"))
                     for r in d.get("near") or []],
            "community_check": [dict(row(r, False), would_match=r.get("verdict") == "ok") for r in d.get("community") or []],
            "public_suspect": d.get("public_suspect") or [],
            "not_scanned": d.get("not_scanned") or [],
            "funnel": d.get("funnel") or {}}


@mcp.tool
def get_realestate_scan(profile: str = "brother") -> dict:
    """프로필 후보 스캔 결과(읽기 전용). 기본은 'brother'(형 후보: 설정한 구의 대단지, 전용 59㎡ 호가 범위 안이면서
    호가가 국토부 실거래 기준가보다 설정한 비율 이상 낮은 매물). 기준가 정의는 응답의 basis_rule 이 정본: basis_mode 'year_max'
    (형 프로필)는 2026-01-01~스캔 시점 59㎡대 실거래 최고가 1건(basis_trade 에 계약일·층·registered=False 면 등기 전),
    'peak_avg' 는 1~9월 고점 평균가(매물 추적과 같은 규칙).
    complexes: 충족 단지(기준가 대비 % 오름차순)와 충족 매물, undecided: 기준가를 정할 수 없어 하락률 판정 불가인 단지,
    near: 아깝게 미달(kind '가' 호가 범위 안·하락률 부족, '나' 하락률 충족·호가 범위 초과, 줄마다 reason·gap).
    basis_kind 'fallback' 은 고점 평균가 거래가 모자라 1~9월 거래 금액 상위 3건 평균을 쓴 보조 기준(basis_fallback_trades 에 그 거래).
    year_max 에서는 ref_peak_avg(지금까지 쓰던 1~9월 고점 평균가, 보조 포함)와 ref_pct 가 참고로만 붙는다(판정에 안 씀).
    fixed_list: 매주 전부 조회하는 고정 단지 목록(고른 날짜, 단지별 현재 최저 호가·기준가·KB 일반가 참고), vs_last_round: 지난 완료 회차 대비 매물 수 변화
    (매물 번호가 아니라 단지·동·타입·향·호가·층 내용으로 맞춤, relisted 는 층 표기만 다른 같은 매물 = 재등록 추정 건수로 변화에 안 셈).
    매물의 type 은 네이버 타입(전용면적 소수점까지). 금액은 억 단위 문자열, pct 는 기준가 대비 %(반올림 전 값으로 판정).
    profile='screen21' 같은 judge_mode 'min_price' 프로필은 기준가 판정 없이 단지·평형별 최저 호가(같은 집 합친 뒤 그 평형 전체 매물, 저층 포함)가
    범위 안이면 충족: complexes(충족 단지·평형), near(아깝게 제외 '가' 최저가가 하한 미만이지만 범위 안 매물 있음, '나' 상한 초과 0.5억 이내),
    community_check(구별 연식 미달 구축 — 부대시설 자료가 없어 카드에 안 넣음), public_suspect(이름에 공공택지 키워드), funnel(구별 단지 수)."""
    require_allowed_email()
    d, err = _api("/api/realestate/scan/profile", {"name": profile}, timeout=30)
    if err:
        return err
    if d.get("judge_mode") == "min_price":
        return _scan_min_result(d)
    pc = lambda v: None if v is None else round(v, 2)
    tr = lambda t: {"date": t.get("date"), "amount": _re_eok(t.get("amount")), "floor": t.get("floor")} if t else None
    unit = lambda u: {"type": u.get("type_name"), "excl_area": u.get("excl_area"), "dong": u.get("dong"), "floor": u.get("floor_text") or u.get("floor"), "direction": u.get("direction_ko"),
                      "price": _re_eok(u.get("price")), "pct_vs_basis": pc(u.get("pct")), "tenant": bool(u.get("tenant")),
                      "tags": [x for x, on in (("저층", u.get("low")), ("확인 필요", u.get("check"))) if on], "url": u.get("url"),
                      **({"gap": u["near_gap"]} if u.get("near_gap") else {})}
    base = lambda r: {"gu": r.get("gu"), "dong": r.get("dong_name"), "name": r.get("name"), "households": r.get("households"),
                      "build_year": r.get("build_year"), "area": f"전용 {r.get('area_label')}㎡", "kb_general": _re_eok(r.get("kb_mid")),
                      "basis": _re_eok(r.get("basis")), "basis_trades": r.get("basis_count"), "basis_kind": r.get("basis_kind"),
                      **({"basis_fallback_trades": [tr(t) for t in r.get("basis_trades") or []]} if r.get("basis_kind") == "fallback" else {}),
                      **({"basis_trade": {**(tr(r.get("basis_trade")) or {}), "registered": (r.get("basis_trade") or {}).get("registered")},
                          "ref_peak_avg": _re_eok(r.get("ref_basis")), "ref_kind": r.get("ref_kind")} if r.get("basis_kind") == "year_max" or r.get("ref_basis") is not None else {}),
                      "peak_2026": tr(r.get("peak_year")),
                      "recent_trade": tr(r.get("recent")), "molit_names": r.get("molit_names"), "naver_url": r.get("naver_url")}
    rnd = d.get("round") or {}
    return {"ok": True, "profile": d.get("profile"), "title": d.get("title"), "condition": d.get("condition_text"),
            "basis_rule": d.get("basis_rule"),
            "scan": {k: rnd.get(k) for k in ("started_at", "finished_at", "status", "message", "kb_requests", "naver_requests",
                                             "complexes_done", "complexes_tried")} if rnd else None,
            "basis_mode": d.get("basis_mode"),
            "complexes": [dict(base(r), matched_count=r.get("count"), min_price=_re_eok(r.get("min_price")), min_pct_vs_basis=pc(r.get("min_pct")),
                               **({"ref_pct": pc(r.get("ref_min_pct"))} if r.get("ref_basis") is not None else {}),
                               tenant_min_price=_re_eok(r.get("tenant_min_price")), listings=[unit(u) for u in r.get("units") or []])
                          for r in d.get("complexes") or []],
            "undecided": [dict(base(r), reason=r.get("reason"), match_note=r.get("match_note"), in_range_count=r.get("count"),
                               min_price=_re_eok(r.get("min_price")), listings=[unit(u) for u in r.get("units") or []])
                          for r in d.get("undecided") or []],
            "near": [dict(base(r), kind=r.get("kind"), kind_text=r.get("kind_text"), reason=r.get("reason"), gap=r.get("gap"),
                          count=r.get("count"), best_price=_re_eok(r.get("best_price")), best_pct_vs_basis=pc(r.get("best_pct")),
                          listings=[unit(u) for u in r.get("units") or []])
                     for r in d.get("near") or []],
            "fixed_list": {"selected_on": d.get("fixed_selected_on"),
                           "complexes": [{"gu": f.get("gu"), "name": f.get("name"), "households": f.get("households"), "build_year": f.get("build_year"),
                                          "kb_general": {k: _re_eok(v) for k, v in (f.get("kb_mid") or {}).items()}, "min_price": _re_eok(f.get("min_price")),
                                          "basis": _re_eok(f.get("basis")), "basis_kind": f.get("basis_kind"), "min_pct_vs_basis": pc(f.get("min_pct")),
                                          **({"basis_trade": {"date": (f.get("basis_trade") or {}).get("date"), "floor": (f.get("basis_trade") or {}).get("floor"),
                                                              "registered": (f.get("basis_trade") or {}).get("registered")},
                                              "ref_peak_avg": _re_eok(f.get("ref_basis")), "ref_kind": f.get("ref_kind"), "ref_pct": pc(f.get("ref_min_pct"))}
                                             if f.get("basis_kind") == "year_max" or f.get("ref_basis") is not None else {})}
                                         for f in d.get("fixed") or []]},
            "vs_last_round": {"prev_at": (d.get("diff") or {}).get("prev_at"),
                              **{k: len((d.get("diff") or {}).get(k) or []) for k in ("new", "removed", "changed")},
                              "relisted": (d.get("diff") or {}).get("relisted") or 0}}


@mcp.tool
def delete_market_view(id: str) -> dict:
    """주식시황·부동산시황 정리 1건 삭제. id 는 get_market_views·get_realestate_views 결과의 id (예 alsangmu_2026-11-22_지표추적자, re_wolbu_2026-12-01_월부TV)."""
    require_allowed_email()
    d, err = _api("/api/market-views", {"id": (id or "").strip()}, timeout=15, method="DELETE")
    if err:
        return err
    log.info("delete_market_view id=%s removed=%s", (id or "").strip(), d.get("removed"))
    return {"ok": True, "id": (id or "").strip(), "removed": bool(d.get("removed"))}


# ---------------------------------------------------------------- ⑪ 주간 복기
@mcp.tool
def save_weekly_review(week: str, one_line: str, stance: str, review_md: str, plan_md: str, predictions: list[dict], stocks: list[dict],
                       full_md: str, written_on: str = "") -> dict:
    """주간 복기 저장(대시보드 '주간 복기' 탭). week 는 복기 대상 주의 아무 날짜(서버가 그 주 월요일로 맞춤). full_md 는 Yun 의 원문 그대로.
    predictions=[{text, category(macro|sector|stock|flow|etc), due}] 는 글에 실제로 있는 판단만 채점 가능한 문장으로.
    stocks=[{market, code, name, comment}] 는 search_stock 으로 코드를 확인한 뒤. 같은 주를 다시 저장하면 덮어쓰며, 문장이 그대로인 예측의 채점은 유지된다.
    stance=bull|neutral|bear(한글 강세|중립|약세 허용), one_line=한 줄 요약, review_md=지난주 복기, plan_md=다음 주 대비(마크다운), written_on=작성일 YYYY-MM-DD.
    stocks 의 각 종목에는 '[주간 복기 <week>] comment' 메모가 1건씩 유지된다."""
    require_allowed_email()
    body = {"week": (week or "").strip(), "written_on": (written_on or "").strip(), "one_line": one_line or "", "stance": stance or "",
            "review_md": review_md or "", "plan_md": plan_md or "", "predictions": predictions or [], "stocks": stocks or [], "full_md": full_md or ""}
    d, err = _api("/api/weekly-reviews", timeout=60, method="POST", body=body)
    if err:
        return err
    it = d.get("item") or {}
    log.info("save_weekly_review week=%s preds=%d stocks=%d bytes=%d", it.get("week"), len(it.get("predictions") or []),
             len(it.get("stocks") or []), len(full_md or ""))
    return {"ok": True, "week": it.get("week"), "period": it.get("period"),
            "predictions": [{"id": p.get("id"), "text": p.get("text")} for p in it.get("predictions") or []],
            "memos": d.get("memos") or [], "export": d.get("export"), "bytes": len(full_md or "")}


@mcp.tool
def get_weekly_reviews(week: str = "") -> dict:
    """주간 복기 읽기. week(그 주 아무 날짜)를 주면 그 주 전체(full_md·채점 포함). 없으면 최신 주(full_md 제외) + 지난 주 목록(history) + 누적 적중률(stats) + 한글 표기(labels)."""
    require_allowed_email()
    if (week or "").strip():
        d, err = _api("/api/weekly-reviews/item", {"week": week.strip()}, timeout=15)
        if err:
            return err
        return {"ok": True, "item": d.get("item")}
    d, err = _api("/api/weekly-reviews", timeout=15)
    if err:
        return err
    latest = dict(d["latest"]) if d.get("latest") else None
    if latest:
        latest.pop("full_md", None)
    return {"ok": True, "latest": latest, "history": d.get("history") or [], "stats": d.get("stats"), "labels": d.get("labels")}


@mcp.tool
def score_weekly_review(week: str, scores: list[dict]) -> dict:
    """주간 복기 예측 채점. week 는 예측을 만든 주의 아무 날짜, scores=[{id, result(hit|miss|hold, 한글 적중|빗나감|보류 허용), evidence(300자 이하 근거)}].
    id 는 get_weekly_reviews 의 predictions[].id(p1, p2 …). 하나라도 틀리면 아무것도 기록하지 않는다."""
    require_allowed_email()
    d, err = _api("/api/weekly-reviews/score", timeout=30, method="POST", body={"week": (week or "").strip(), "scores": scores or []})
    if err:
        return err
    it = d.get("item") or {}
    sc = it.get("scores") or {}
    c = {"hit": 0, "miss": 0, "hold": 0, "pending": 0}
    rows = []
    for p in it.get("predictions") or []:
        s = sc.get(p.get("id")) or {}
        c[s.get("result") if s.get("result") in ("hit", "miss", "hold") else "pending"] += 1
        rows.append({"id": p.get("id"), "text": p.get("text"), "result": s.get("result"), "evidence": s.get("evidence") or ""})
    c["total"] = len(rows)
    c["hit_rate"] = round(c["hit"] / (c["hit"] + c["miss"]), 3) if c["hit"] + c["miss"] else None
    log.info("score_weekly_review week=%s scored=%d", it.get("week"), len(scores or []))
    return {"ok": True, "week": it.get("week"), "counts": c, "predictions": rows, "export": d.get("export")}


@mcp.tool
def delete_weekly_review(week: str) -> dict:
    """주간 복기 1주 삭제(원본 + 그 주 종목 메모 + Drive md). week 는 그 주 아무 날짜."""
    require_allowed_email()
    d, err = _api("/api/weekly-reviews", {"week": (week or "").strip()}, timeout=30, method="DELETE")
    if err:
        return err
    log.info("delete_weekly_review week=%s removed=%s", (week or "").strip(), d.get("removed"))
    return {"ok": True, "week": (week or "").strip(), "removed": bool(d.get("removed")), "memos": d.get("memos") or []}


# ====================================================================== 운영 진단 (읽기 전용)
import subprocess  # noqa: E402
import threading  # noqa: E402

_HOME = os.path.expanduser("~")
_CACHE = os.path.join(BASE_DIR, "cache")
_ULOGS = os.path.join(_HOME, "Library", "Logs")
RESP_MAX = 60_000          # json.dumps 길이 상한
TAIL_MAX_BYTES = 2_000_000  # read_log 가 파일 끝에서 읽는 최대 바이트
LLM_MAX_BYTES = 20_000_000  # llm_stats 가 읽는 최대 바이트

LOG_FILES = {
    "app": os.path.join(BASE_DIR, "app.log"),
    "live_scheduler": os.path.join(_CACHE, "live_scheduler.log"),
    "mcp": os.path.join(LOG_DIR, "mcp_server.log"),
    "mcp_launchd": os.path.join(LOG_DIR, "mcp_server.launchd.log"),
    "watchdog": os.path.join(LOG_DIR, "watchdog.log"),
    "watchdog_launchd": os.path.join(LOG_DIR, "watchdog_launchd.log"),
    "nightly_restart": os.path.join(BASE_DIR, "nightly_restart.log"),
    "refinery": os.path.join(_ULOGS, "refinery-cache.log"),
    "valuation_band": os.path.join(BASE_DIR, "valuation_band.log"),
    "valuation_band_err": os.path.join(BASE_DIR, "valuation_band.err"),
    "valuation_screener": os.path.join(BASE_DIR, "valuation_screener.log"),
    "valuation_screener_err": os.path.join(BASE_DIR, "valuation_screener.err"),
    "stock_leaders_kr": os.path.join(BASE_DIR, "stock_leaders_kr.log"),
    "sector_leaders_kr": os.path.join(BASE_DIR, "sector_leaders_kr.log"),
    "sector_leaders_us": os.path.join(BASE_DIR, "sector_leaders_us.log"),
    "consensus_snapshot": os.path.join(BASE_DIR, "consensus_snapshot.log"),
    "quarterly_eps": os.path.join(LOG_DIR, "quarterly_eps.log"),
    "indicators_tracker": os.path.join(_CACHE, "indicators_tracker.log"),
    "korea_export": os.path.join(BASE_DIR, "korea_export_update.log"),
    "drilling_daily": os.path.join(LOG_DIR, "drilling_daily.log"),
    "drilling_daily_launchd": os.path.join(LOG_DIR, "drilling_daily.launchd.log"),
    "brain_sync": os.path.join(LOG_DIR, "brain_sync.log"),
    "earnings_backfill": os.path.join(LOG_DIR, "earnings_backfill.log"),
    "realestate_trades": os.path.join(LOG_DIR, "realestate_trades.log"),
    "realestate_listings": os.path.join(LOG_DIR, "realestate_listings.log"),
    "realestate_kb": os.path.join(LOG_DIR, "realestate_kb.log"),
}
for _m in ("us", "kr", "jp", "eu"):
    LOG_FILES[f"batch_{_m}"] = os.path.join(_CACHE, f"batch_top_gainers_{_m}.log")
    LOG_FILES[f"batch_launchd_{_m}"] = os.path.join(LOG_DIR, f"batch_gainers_{_m}.launchd.log")
    LOG_FILES[f"batch_launchd_err_{_m}"] = os.path.join(LOG_DIR, f"batch_gainers_{_m}.launchd.err")

CACHE_GROUPS = {
    "market": ["cache/top_gainers_us.json", "cache/top_gainers_kr.json", "cache/top_gainers_jp.json", "cache/top_gainers_eu.json",
               "cache/market_map_us.json", "cache/market_map_jp.json", "cache/live_scheduler.log"],
    "stock": ["cache/kr_financials/", "cache/us_financials/", "cache/us_disclosures/", "cache/concept_maps/", "cache/reports/", "cache/calls/",
              "cache/peers/", "cache/earnings_extract/", "cache/forward_estimates/", "cache/us_bands/", "cache/valuation_bands.json", "stock_notes/",
              "cache/dart_original/"],
    "daily": ["cache/refinery.json", "cache/sector_leaders.json", "cache/stock_leaders.json", "cache/indicators_history.json", "cache/disparity.json",
              "cache/consensus_snapshots/", "cache/analyst_actions/", "cache/briefs/", "cache/yahoo_backoff.json", "cache/tg_inbox.json",
              "market_views/", "weekly_reviews/"],
    "llm": ["cache/_ai_state.json", "logs/llm_calls.jsonl"],
}
_STAMP_KEYS = ("as_of", "data_as_of", "updated_at", "cache_updated_at", "date", "computed_at")
_NO_PARSE = {"cache/tg_inbox.json"}  # 크기·mtime 만
_STALE_HOURS = 26  # app.py top_gainers 자가치유 기준과 동일

_MASK_RES = [
    (re.compile(r"\d{8,}:[A-Za-z0-9_-]{30,}"), "***"),
    (re.compile(r"sk-[A-Za-z0-9_-]{16,}"), "***"),
    (re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32,}(?![0-9a-fA-F])"), "***"),
    (re.compile(r"(?i)\b(key|token|secret|api_key|crtfc_key)=[^&\s\"']+"), r"\1=***"),
]


def _mask(s):
    """로그·명령 출력에서 비밀값 모양(봇 토큰, sk-키, 긴 16진수, key=값)을 *** 로 가린다."""
    if not s:
        return s or ""
    for rx, rep in _MASK_RES:
        s = rx.sub(rep, s)
    return s


def _file_info(path):
    try:
        st = os.stat(path)
    except OSError:
        return {"exists": False}
    mtime = datetime.fromtimestamp(st.st_mtime, KST)
    return {"exists": True, "size": st.st_size, "mtime": mtime.isoformat(timespec="seconds"),
            "age_hours": round((datetime.now(KST) - mtime).total_seconds() / 3600, 1)}


def _dir_info(path):
    if not os.path.isdir(path):
        return {"exists": False}
    n = 0
    newest = 0.0
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                st = os.stat(os.path.join(root, f))
            except OSError:
                continue
            n += 1
            total += st.st_size
            newest = max(newest, st.st_mtime)
    out = {"exists": True, "files": n, "total_mb": round(total / 1_048_576, 1)}
    if newest:
        mt = datetime.fromtimestamp(newest, KST)
        out["newest_mtime"] = mt.isoformat(timespec="seconds")
        out["newest_age_hours"] = round((datetime.now(KST) - mt).total_seconds() / 3600, 1)
    else:
        out["newest_mtime"] = None
        out["newest_age_hours"] = None
    return out


def _tail_lines(path, max_bytes):
    """파일 끝에서 max_bytes 만 읽어 줄 목록으로. (잘린 첫 줄은 버림)"""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        start = max(0, size - max_bytes)
        f.seek(start)
        data = f.read()
    text = data.decode("utf-8", errors="replace")
    lines = text.split("\n")
    if start > 0 and lines:
        lines = lines[1:]
    if lines and lines[-1] == "":
        lines.pop()
    return lines, start > 0


def _fit(payload, shrink):
    """응답이 RESP_MAX 를 넘으면 shrink(payload) 로 줄여 가며 맞춘다. shrink 는 더 줄일 수 없으면 False."""
    hint = None
    for _ in range(12):
        if len(json.dumps(payload, ensure_ascii=False)) <= RESP_MAX:
            break
        if not shrink(payload):
            break
        hint = f"응답 {RESP_MAX // 1000}KB 상한을 넘어 줄을 절반씩 줄였음. lines 를 줄이거나 grep 을 쓸 것"
    if hint:
        payload["hint"] = hint
    return payload


@mcp.tool
def read_log(name: str, lines: int = 100, grep: str = "") -> dict:
    """운영 로그 마지막 N줄 읽기(읽기 전용). name 은 allowlist 이름(name='list' 로 전체 목록·존재·크기 확인), lines 1~500,
    grep 은 대소문자 무시 부분 문자열 필터. 경로는 받지 않으며 비밀값 모양은 *** 로 가려진다. 배치·스케줄러·MCP·watchdog 오류 확인용."""
    require_allowed_email()
    key = (name or "").strip()
    if key == "list":
        return {"ok": True, "server_time": datetime.now(KST).isoformat(timespec="seconds"), "count": len(LOG_FILES),
                "logs": {k: {"path": p, **_file_info(p)} for k, p in sorted(LOG_FILES.items())}}
    path = LOG_FILES.get(key)
    if not path:
        return {"ok": False, "error": "bad_name", "message": f"모르는 로그 이름: {key}", "available": sorted(LOG_FILES)}
    info = _file_info(path)
    if not info["exists"]:
        return {"ok": False, "error": "not_found", "name": key, "path": path, "file": info, "message": "로그 파일 없음"}
    try:
        n = max(1, min(500, int(lines)))
    except (TypeError, ValueError):
        n = 100
    try:
        all_lines, truncated = _tail_lines(path, TAIL_MAX_BYTES)
    except OSError as e:
        return {"ok": False, "error": "read_error", "name": key, "path": path, "file": info, "message": type(e).__name__}
    g = (grep or "").strip()
    if g:
        gl = g.lower()
        picked = [ln for ln in all_lines if gl in ln.lower()]
    else:
        picked = all_lines
    out = {"ok": True, "name": key, "path": path, "file": info, "lines_requested": n, "lines_total_scanned": len(all_lines),
           "scanned_tail_only": truncated, "grep": g or None}

    def _render(p, k):
        p["lines_returned"] = k
        p["text"] = _mask("\n".join(picked[-k:])) if k else ""

    def _shrink(p):
        cur = p["lines_returned"]
        if cur <= 1:
            return False
        _render(p, max(1, cur // 2))
        return True

    _render(out, min(n, len(picked)))
    return _fit(out, _shrink)


def _stamps(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    return {k: d[k] for k in _STAMP_KEYS if k in d and isinstance(d[k], (str, int, float))} or None


@mcp.tool
def cache_status(group: str = "all") -> dict:
    """캐시·산출물 신선도 점검(읽기 전용). group: market(시장지도·등락 상위, stale 표시) | stock(종목별 캐시 디렉터리) |
    daily(일간 배치 산출물) | llm(AI 예산 상태·호출 로그) | all. 파일은 크기·mtime·경과시간·내부 as_of 류 스탬프, 디렉터리는 파일 수·최신 mtime·용량."""
    require_allowed_email()
    g = (group or "all").strip().lower()
    if g != "all" and g not in CACHE_GROUPS:
        return {"ok": False, "error": "bad_group", "message": f"모르는 group: {g}", "available": ["all"] + list(CACHE_GROUPS)}
    rels = [r for k, lst in CACHE_GROUPS.items() if g in ("all", k) for r in lst]
    items = {}
    for rel in rels:
        path = os.path.join(BASE_DIR, rel.rstrip("/"))
        if rel.endswith("/"):
            items[rel] = _dir_info(path)
            continue
        info = _file_info(path)
        if info["exists"] and rel.endswith(".json") and rel not in _NO_PARSE and info["size"] <= 5_000_000:
            st = _stamps(path)
            if st:
                info["stamps"] = st
        if rel.startswith("cache/top_gainers_"):
            info["stale"] = (not info["exists"]) or info["age_hours"] > _STALE_HOURS
        items[rel] = info
    return {"ok": True, "group": g, "server_time": datetime.now(KST).isoformat(timespec="seconds"), "count": len(items), "items": items}


def _p90(vals):
    if not vals:
        return None
    s = sorted(vals)
    return s[min(len(s) - 1, int(round(0.9 * (len(s) - 1))))]


@mcp.tool
def llm_stats(days: int = 1, task: str = "") -> dict:
    """llm_client 호출 로그(logs/llm_calls.jsonl) 집계(읽기 전용). 최근 days일(1~30) 동안 총/성공/실패/대체(fallback) 건수,
    backend·model·task 별 건수와 평균·p90 소요시간, 최근 실패·대체 20건. task 를 주면 그 작업만."""
    require_allowed_email()
    path = os.path.join(LOG_DIR, "llm_calls.jsonl")
    info = _file_info(path)
    if not info["exists"]:
        return {"ok": False, "error": "not_found", "path": path, "file": info}
    try:
        d = max(1, min(30, int(days)))
    except (TypeError, ValueError):
        d = 1
    since = datetime.now(KST) - timedelta(days=d)
    t_filter = (task or "").strip() or None
    try:
        lines, _trunc = _tail_lines(path, LLM_MAX_BYTES)
    except OSError as e:
        return {"ok": False, "error": "read_error", "path": path, "message": type(e).__name__}
    rows = []
    scanned = 0
    for ln in lines:
        if not ln.strip():
            continue
        scanned += 1
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        ts = r.get("ts")
        try:
            t = datetime.fromisoformat(ts)
            if t.tzinfo is None:
                t = t.replace(tzinfo=KST)
        except (TypeError, ValueError):
            continue
        if t < since:
            continue
        if t_filter and r.get("task") != t_filter:
            continue
        rows.append(r)
    by_backend, by_model, by_task = {}, {}, {}
    ok_n = fail_n = fb_n = 0
    durs = {}
    for r in rows:
        ok = bool(r.get("ok"))
        fb = bool(r.get("fallback"))
        ok_n += ok
        fail_n += not ok
        fb_n += fb
        b = r.get("backend") or "?"
        m = r.get("model") or "?"
        tk = r.get("task") or "?"
        by_backend[b] = by_backend.get(b, 0) + 1
        by_model[m] = by_model.get(m, 0) + 1
        bt = by_task.setdefault(tk, {"n": 0, "failed": 0, "fallback": 0, "avg_ms": None, "p90_ms": None, "output_tokens_sum": 0})
        bt["n"] += 1
        bt["failed"] += not ok
        bt["fallback"] += fb
        bt["output_tokens_sum"] += int(r.get("output_tokens") or 0)
        if isinstance(r.get("duration_ms"), (int, float)):
            durs.setdefault(tk, []).append(r["duration_ms"])
    for tk, ds in durs.items():
        by_task[tk]["avg_ms"] = int(sum(ds) / len(ds))
        by_task[tk]["p90_ms"] = int(_p90(ds))
    failures = [{"ts": r.get("ts"), "task": r.get("task"), "backend": r.get("backend"), "error": _mask(str(r.get("error") or ""))[:150]}
                for r in rows if not r.get("ok")][-20:]
    fallbacks = [{"ts": r.get("ts"), "task": r.get("task"), "primary_backend": (r.get("extra") or {}).get("primary_backend") if isinstance(r.get("extra"), dict) else None,
                  "backend": r.get("backend"), "fallback_reason": _mask(str(r.get("fallback_reason") or ""))[:150]}
                 for r in rows if r.get("fallback")][-20:]
    return {"ok": True, "days": d, "task": t_filter, "server_time": datetime.now(KST).isoformat(timespec="seconds"), "file": info,
            "total": len(rows), "ok_n": ok_n, "failed": fail_n, "fallback_n": fb_n, "by_backend": by_backend, "by_model": by_model, "by_task": by_task,
            "recent_failures": failures, "recent_fallbacks": fallbacks,
            "first_ts": rows[0].get("ts") if rows else None, "last_ts": rows[-1].get("ts") if rows else None, "rows_scanned": scanned}


@mcp.tool
def ai_budget_status() -> dict:
    """AI 호출 일일 예산(ai_budget) 현황(읽기 전용): 오늘 날짜, kind 별 사용량·한도·잔여. 한도를 넘어 AI 요약이 멈췄는지 확인할 때."""
    require_allowed_email()
    try:
        if BASE_DIR not in sys.path:
            sys.path.insert(0, BASE_DIR)
        import ai_budget  # noqa: E402
        snap = ai_budget.snapshot()
    except Exception as e:
        return {"ok": False, "error": "import_failed", "message": f"{type(e).__name__}: {_mask(str(e))[:200]}"}
    counts = snap.get("counts") or {}
    limits = snap.get("limits") or {}
    remaining = {}
    for kind in sorted(set(counts) | set(limits)):
        lim = ai_budget.resolve_limit(kind)
        used = int(counts.get(kind) or 0)
        remaining[kind] = {"used": used, "limit": lim, "remaining": (None if lim is None else max(0, lim - used))}
    return {"ok": True, "server_time": datetime.now(KST).isoformat(timespec="seconds"), **snap, "remaining": remaining}


def _git(*args, timeout=10):
    env = dict(os.environ)
    env["PATH"] = "/usr/bin:/usr/local/bin:" + env.get("PATH", "")
    try:
        p = subprocess.run(["git", *args], cwd=BASE_DIR, capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f"{type(e).__name__}"
    if p.returncode != 0:
        return None, _mask((p.stderr or p.stdout).strip())[:300] or f"exit {p.returncode}"
    return p.stdout.rstrip("\n"), None


@mcp.tool
def git_status() -> dict:
    """저장소 상태(읽기 전용): 현재 브랜치, HEAD, 최근 커밋 8건, 변경 파일 수·경로(최대 40), upstream 대비 ahead/behind. diff 내용은 돌려주지 않는다."""
    require_allowed_email()
    out = {"ok": True, "server_time": datetime.now(KST).isoformat(timespec="seconds"), "cwd": BASE_DIR}
    v, e = _git("rev-parse", "--abbrev-ref", "HEAD")
    out["branch"] = v if e is None else {"error": e}
    v, e = _git("log", "-1", "--format=%h %ci %s")
    out["head"] = _mask(v) if e is None else {"error": e}
    v, e = _git("log", "-8", "--format=%h|%ci|%s")
    if e is None:
        rec = []
        for ln in v.splitlines():
            parts = ln.split("|", 2)
            if len(parts) == 3:
                rec.append({"hash": parts[0], "date": parts[1], "subject": _mask(parts[2])})
        out["recent"] = rec
    else:
        out["recent"] = {"error": e}
    v, e = _git("status", "--porcelain")
    if e is None:
        lines = [ln for ln in v.splitlines() if ln.strip()]
        out["dirty"] = len(lines)
        out["dirty_files"] = [_mask(ln[3:].strip()) for ln in lines[:40]]
    else:
        out["dirty"] = {"error": e}
        out["dirty_files"] = []
    v, e = _git("rev-list", "--left-right", "--count", "HEAD...@{u}")
    if e is None and v:
        parts = v.split()
        out["ahead_behind"] = {"ahead": int(parts[0]), "behind": int(parts[1])} if len(parts) == 2 else {"error": "parse"}
    else:
        el = (e or "").lower()
        out["ahead_behind"] = None if ("upstream" in el or "@{u}" in el) else {"error": e}
    if any(isinstance(out.get(k), dict) and "error" in out[k] for k in ("branch", "head", "recent", "dirty")):
        out["ok"] = False
    return out


@mcp.tool
def launchd_status() -> dict:
    """launchd 에이전트(com.yun.*) 상태(읽기 전용): label·pid(None 이면 대기/미실행)·마지막 종료코드, launchd/ 폴더 plist 와 대조해
    로드되지 않은 label 을 not_loaded 로. 배치가 안 돌 때 먼저 볼 것."""
    require_allowed_email()
    env = dict(os.environ)
    env["PATH"] = "/bin:/usr/bin:/usr/local/bin:" + env.get("PATH", "")
    try:
        p = subprocess.run(["launchctl", "list"], capture_output=True, text=True, timeout=10, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": type(e).__name__}
    if p.returncode != 0:
        return {"ok": False, "error": "launchctl_failed", "stderr": _mask(p.stderr or "")[:300]}
    agents = []
    loaded = set()
    for ln in p.stdout.splitlines():
        parts = ln.split("\t")
        if len(parts) < 3 or not parts[2].startswith("com.yun."):
            continue
        pid = None if parts[0] in ("-", "") else int(parts[0]) if parts[0].isdigit() else parts[0]
        try:
            status = int(parts[1])
        except ValueError:
            status = parts[1]
        agents.append({"label": parts[2], "pid": pid, "last_exit_status": status})
        loaded.add(parts[2])
    agents.sort(key=lambda a: a["label"])
    plist_dir = os.path.join(BASE_DIR, "launchd")
    plist_labels = sorted(f[:-6] for f in os.listdir(plist_dir) if f.endswith(".plist")) if os.path.isdir(plist_dir) else []
    not_loaded = [lb for lb in plist_labels if lb not in loaded]
    return {"ok": True, "server_time": datetime.now(KST).isoformat(timespec="seconds"), "running": sum(1 for a in agents if isinstance(a["pid"], int)),
            "count": len(agents), "agents": agents, "plist_count": len(plist_labels), "not_loaded": not_loaded,
            "nonzero_exit": [a["label"] for a in agents if a["last_exit_status"] not in (0, None)]}


# ---------- gbrain 지식창고 읽기 (brain_search · brain_get, 읽기 전용) ----------
GBRAIN_HOME_DIR = "/Users/yun"
BRAIN_DIR = "/Users/yun/investment_brain"
BRAIN_MAX = 40_000
_gbrain_lock = threading.Lock()       # PGLite 는 한 프로세스만 DB 를 연다 → 이 서버 안의 동시 호출은 직렬화
_BRAIN_SLUG_RE = re.compile(r"^[\w가-힣.\-/:]{1,255}$")
_GBRAIN_BUSY = "gbrain 서버(Claude Code 세션)가 DB 를 점유 중 — 잠시 후 재시도"


def _gbrain(*args, timeout=25):
    """gbrain CLI 1회 (cwd=~/investment_brain). 반환 (stdout, None) 또는 (None, 마스킹된 오류 300자)."""
    exe = os.environ.get("GBRAIN_BIN") or "/Users/yun/.bun/bin/gbrain"
    env = dict(os.environ)
    env["HOME"] = GBRAIN_HOME_DIR
    env["PATH"] = "/Users/yun/.bun/bin:" + env.get("PATH", "")
    with _gbrain_lock:
        try:
            p = subprocess.run([exe, *args], cwd=BRAIN_DIR, capture_output=True, text=True, timeout=timeout, env=env)
        except (OSError, subprocess.TimeoutExpired) as e:
            return None, f"{type(e).__name__}"
    if p.returncode != 0:
        err = "\n".join(l for l in (p.stderr or p.stdout or "").splitlines() if not l.startswith("[models]")).strip()
        err = _mask(err)[:300] or f"exit {p.returncode}"
        if re.search(r"lock|locked|live_serve|pglite_busy|already open", err, re.I):
            err = f"{_GBRAIN_BUSY}: {err}"
        return None, err
    return p.stdout, None


def _brain_busy(err):
    return bool(err) and err.startswith(_GBRAIN_BUSY)


def _brain_slug(rel):
    """brain_export.slug 와 같은 규칙 (gbrain 이 경로에서 만드는 슬러그)"""
    import unicodedata
    p = unicodedata.normalize("NFC", rel).lower()
    p = re.sub(r"[^\w./\s-]", "", p)
    p = re.sub(r"\s+", "-", p)
    return re.sub(r"-{2,}", "-", p)


def _brain_files():
    """{slug: 절대경로} — DB 점유 중일 때 마크다운을 직접 읽는 대체 경로용"""
    out = {}
    for root, dirs, files in os.walk(BRAIN_DIR):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            if f.endswith(".md"):
                full = os.path.join(root, f)
                out[_brain_slug(os.path.relpath(full, BRAIN_DIR)[:-3])] = full
    return out


def _brain_file_search(query, limit):
    """대체 검색: 마크다운 파일에서 질의 단어(공백 구분)가 모두 든 파일을 출현 수 순으로. 점수 = 출현 수 / 최댓값"""
    terms = [t.lower() for t in query.split() if t.strip()]
    hits = []
    for slug, path in _brain_files().items():
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        low = text.lower()
        if not terms or not all(t in low for t in terms):
            continue
        n = sum(low.count(t) for t in terms)
        i = low.find(terms[0])
        m = re.search(r'^title:\s*"?(.*?)"?\s*$', text, re.M)
        hits.append({"slug": slug, "title": m.group(1) if m else slug, "n": n,
                     "snippet": re.sub(r"\s+", " ", text[max(0, i - 120):i + 280]).strip()})
    hits.sort(key=lambda h: (-h["n"], h["slug"]))
    top = hits[:limit]
    mx = max([h["n"] for h in top] or [1])
    return [{"slug": h["slug"], "title": h["title"], "score": round(h["n"] / mx, 3), "snippet": h["snippet"]} for h in top]


def _parse_json_out(raw):
    i = min([x for x in (raw.find("["), raw.find("{")) if x != -1], default=-1)
    if i < 0:
        raise ValueError("JSON 없음")
    return json.loads(raw[i:])


@mcp.tool
def brain_search(query: str, limit: int = 8) -> dict:
    """개인 투자 지식창고(gbrain) 검색. 종목·관련 기업·리포트 요약·컨콜·공시·나의 판단 페이지를 키워드로 찾는다. 결과의 slug 를 brain_get 에 넘기면 본문"""
    require_allowed_email()
    q = (query or "").strip()
    if not q or len(q) > 200:
        return {"ok": False, "error": "bad_request", "message": "query 는 1~200자"}
    try:
        n = max(1, min(20, int(limit)))
    except (TypeError, ValueError):
        n = 8
    now = datetime.now(KST).isoformat(timespec="seconds")
    raw, err = _gbrain("search", q, "--json", "--limit", str(n))
    engine = "gbrain"
    if err is None:
        try:
            d = _parse_json_out(raw)
            rows = d if isinstance(d, list) else (d.get("results") or [])
            results = [{"slug": r.get("slug"), "title": r.get("title"), "score": r.get("score"),
                        "snippet": re.sub(r"\s+", " ", str(r.get("chunk_text") or ""))[:400]} for r in rows[:n]]
        except (ValueError, AttributeError) as e:
            return {"ok": False, "error": "bad_response", "message": f"gbrain 출력 해석 실패: {type(e).__name__}", "server_time": now}
    elif _brain_busy(err):
        engine = "file_fallback"           # DB 를 다른 gbrain serve 가 점유 → 같은 마크다운을 직접 검색
        results = _brain_file_search(q, n)
    else:
        return {"ok": False, "error": "gbrain_failed", "message": err, "server_time": now}
    out = {"ok": True, "query": q, "engine": engine, "count": len(results), "results": results, "server_time": now}
    if engine == "file_fallback":
        out["note"] = "gbrain DB 가 Claude Code 세션에 점유돼 마크다운 파일을 직접 검색함(키워드 일치·출현 수 순)"
    while len(json.dumps(out, ensure_ascii=False)) > BRAIN_MAX and out["results"]:
        out["results"] = out["results"][:-1]
        out["count"] = len(out["results"])
        out["hint"] = f"응답 {BRAIN_MAX // 1000}KB 상한으로 결과를 줄였음"
    return out


@mcp.tool
def brain_get(slug: str, offset: int = 0) -> dict:
    """지식창고 페이지 본문(마크다운). slug 는 brain_search 결과 또는 companies/<종목>, analysis/<종목>, sources/calls/<종목>/<분기> 꼴"""
    require_allowed_email()
    s = (slug or "").strip()
    if not _BRAIN_SLUG_RE.match(s) or ".." in s or s.startswith("/"):
        return {"ok": False, "error": "bad_slug", "message": "slug 는 영문·한글·숫자·. - / : _ 만, '..' 와 절대경로 금지"}
    try:
        off = max(0, int(offset or 0))
    except (TypeError, ValueError):
        off = 0
    now = datetime.now(KST).isoformat(timespec="seconds")
    s = _brain_slug(s)                     # gbrain 슬러그는 소문자·괄호 제거·공백→- (예 companies/NVIDIA_NVDA → companies/nvidia_nvda)
    raw, err = _gbrain("get", s)
    engine = "gbrain"
    if err is not None:
        if not _brain_busy(err):
            code = "not_found" if re.search(r"not.?found|page_not_found", err, re.I) else "gbrain_failed"
            return {"ok": False, "error": code, "message": err, "slug": s, "server_time": now}
        path = _brain_files().get(_brain_slug(s))          # DB 점유 → 같은 마크다운을 직접 읽음
        if not path:
            return {"ok": False, "error": "not_found", "message": f"페이지 없음: {s}", "slug": s, "server_time": now}
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
        engine = "file_fallback"
    text = "\n".join(l for l in raw.splitlines() if not l.startswith("[models]"))
    chunk = text[off:off + BRAIN_MAX]
    end = off + len(chunk)
    return {"ok": True, "slug": s, "engine": engine, "chars": len(text), "offset": off, "text": chunk,
            "next_offset": end if end < len(text) else None, "server_time": now}


@mcp.tool
def get_drilling_kpis(code: str | None = None, quarter: str | None = None) -> dict:
    """시추 업황(해양 시추사 SDRL·RIG·NE) KPI 읽기(읽기 전용, AI 호출 없음). code 없음 → 전체 overview(티커별 분기 시계열·최신 분기 시장 발언),
    code 만 → 그 회사 분기 시계열, quarter(예 '2026Q3')까지 → 그 분기 KPI 원본(시장·회사 항목과 원문 인용)."""
    require_allowed_email()
    try:
        if BASE_DIR not in sys.path:
            sys.path.insert(0, BASE_DIR)
        import drilling_tracker
    except Exception as e:
        return {"ok": False, "error": "import_failed", "message": f"{type(e).__name__}: {_mask(str(e))[:200]}"}
    c = (code or "").strip().upper()
    q = (quarter or "").strip().upper()
    if c and c not in set(drilling_tracker.load_config().get("tickers") or []):
        return {"ok": False, "error": "bad_code", "available": drilling_tracker.load_config().get("tickers")}
    if c and q:
        d = drilling_tracker._load(drilling_tracker._kpi_path(c, q))
        if not d:
            s = drilling_tracker.series(c)
            return {"ok": False, "error": "not_found", "code": c, "quarter": q, "available": s["quarters"]}
        out = {"ok": True, "code": c, "quarter": q, "kpi": d}
        return _fit(out, lambda p: False)
    if c:
        out = {"ok": True, **drilling_tracker.series(c)}

        def _shrink(p):
            if len(p["items"]) <= 1:
                return False
            p["items"] = p["items"][1:]
            p["quarters"] = p["quarters"][1:]
            p["market"] = {k: v for k, v in p["market"].items() if k in p["quarters"]}
            p["company"] = {k: v for k, v in p["company"].items() if k in p["quarters"]}
            p["hint"] = "응답 상한으로 오래된 분기를 잘랐음. quarter 를 지정해 분기별로 볼 것"
            return True
        return _fit(out, _shrink)
    try:
        with open(drilling_tracker.OVERVIEW, "r", encoding="utf-8") as f:
            ov = json.load(f)
    except (OSError, ValueError):
        ov = drilling_tracker.overview()
    out = {"ok": True, **ov}

    def _shrink_ov(p):
        changed = False
        for s in p["series"].values():
            if len(s.get("items") or []) > 1:
                s["items"] = s["items"][1:]
                s["quarters"] = s["quarters"][1:]
                s["market"] = {k: v for k, v in s["market"].items() if k in s["quarters"]}
                s["company"] = {k: v for k, v in s["company"].items() if k in s["quarters"]}
                changed = True
        if changed:
            p["hint"] = "응답 상한으로 오래된 분기를 잘랐음. code 를 지정해 회사별로 볼 것"
        return changed
    return _fit(out, _shrink_ov)


@mcp.tool
def get_drilling_events(days: int = 30, type: str | None = None, code: str | None = None) -> dict:
    """시추 업황 이벤트 읽기(읽기 전용): 최근 days일(1~400)의 계약·연장·옵션·해지·스택·재가동·퇴역 등 이벤트(뉴스·8-K·FSR 비교에서 추출, 원문 인용 포함).
    type(award|extension|option|termination|suspension|reactivation|stacking|retirement|newbuild|tender|ma|guidance|dayrate_change|other), code(SDRL|RIG|NE) 로 거른다."""
    require_allowed_email()
    try:
        if BASE_DIR not in sys.path:
            sys.path.insert(0, BASE_DIR)
        import drilling_daily
    except Exception as e:
        return {"ok": False, "error": "import_failed", "message": f"{type(e).__name__}: {_mask(str(e))[:200]}"}
    try:
        d = max(1, min(400, int(days)))
    except (TypeError, ValueError):
        d = 30
    evs = drilling_daily.recent_events(d, (type or "").strip() or None, (code or "").strip() or None)
    out = {"ok": True, "days": d, "type": type or None, "code": (code or "").upper() or None, "count": len(evs), "events": evs}

    def _shrink(p):
        if len(p["events"]) <= 5:
            return False
        p["events"] = p["events"][:max(5, len(p["events"]) // 2)]
        p["hint"] = "응답 상한으로 최근 것만 남김. days 를 줄이거나 type/code 로 거를 것"
        return True
    return _fit(out, _shrink)


@mcp.tool
def get_filing_toc(code: str, rcept_no: str = "") -> dict:
    """DART 정기보고서(분기·반기·사업) 원문 목차. rcept_no 를 비우면 최근 정기보고서. 처음 조회하는 보고서는
    DART 에서 원문을 받아 저장하므로 수 초 걸린다. 같은 제목이 연결/별도로 두 번 나오므로 절은 idx 로 지정할 것.
    rcept_no 는 get_disclosures 의 정기공시 항목에도 있다."""
    require_allowed_email()
    c = _code("KR", code)
    if not c:
        return {"ok": False, "error": "bad_code", "message": "code 는 한국 6자리 종목코드 (DART 원문은 한국 전용)"}
    r = (rcept_no or "").strip()
    if r and not re.fullmatch(r"\d{14}", r):
        return {"ok": False, "error": "bad_request", "message": "rcept_no 는 14자리 숫자"}
    params = {"code": c}
    if r:
        params["rcept_no"] = r
    d, err = _api("/api/dart-report/original/toc", params, timeout=60)
    if err:
        return err
    return d


@mcp.tool
def get_filing_section(rcept_no: str, idx: int, offset: int = 0) -> dict:
    """원문 절 하나의 본문. 표는 '[표]' 아래 줄마다 칸을 ' | ' 로 구분(병합 칸이 있는 줄은 칸 수가 줄어듦).
    숫자·단위는 원문 그대로. 길면 next_offset 으로 이어 읽는다."""
    require_allowed_email()
    r = (rcept_no or "").strip()
    if not re.fullmatch(r"\d{14}", r):
        return {"ok": False, "error": "bad_request", "message": "rcept_no 는 14자리 숫자"}
    try:
        i, o = int(idx), max(0, int(offset or 0))
    except (TypeError, ValueError):
        return {"ok": False, "error": "bad_request", "message": "idx·offset 은 정수"}
    d, err = _api("/api/dart-report/original/section", {"rcept_no": r, "idx": i, "offset": o, "max_chars": 40000}, timeout=60)
    if err:
        return err
    return d


def _foreign_flow(ind, days):
    items = {i.get("id"): i for i in (ind or {}).get("items") or [] if isinstance(i, dict)}
    fx = items.get("kospi_foreign_net")
    s = (fx or {}).get("series") or {}
    dates = s.get("dates") or []
    if not fx or not fx.get("available") or not dates:
        return {"ok": False, "error": "no_data", "message": "코스피 외국인 순매수 저장본이 없습니다"}
    vals = s.get("values") or []
    mas = s.get("ma_4w") or []
    rows = []
    for i, dt in enumerate(dates):
        net = vals[i] if i < len(vals) else None
        ma = mas[i] if i < len(mas) else None
        vs = None if ma is None or net is None else ("above" if net > ma else "below")
        rows.append({"date": dt, "net": net, "ma_4w": ma, "vs_ma_4w": vs})
    weeks = {}
    for r in rows:
        d0 = date.fromisoformat(r["date"])
        ws = (d0 - timedelta(days=d0.weekday())).isoformat()
        w = weeks.setdefault(ws, {"week_start": ws, "first_date": r["date"], "last_date": r["date"], "days": 0, "net_sum": 0.0,
                                  "above_days": 0, "below_days": 0})
        w["first_date"] = min(w["first_date"], r["date"])
        w["last_date"] = max(w["last_date"], r["date"])
        w["days"] += 1
        w["net_sum"] += r["net"] or 0
        if r["vs_ma_4w"] == "above":
            w["above_days"] += 1
        elif r["vs_ma_4w"] == "below":
            w["below_days"] += 1
    weekly = [dict(w, net_sum=round(w["net_sum"], 2)) for _, w in sorted(weeks.items())][1:]
    inv = items.get("kospi_investor_net") or {}
    il = inv.get("latest") if isinstance(inv.get("latest"), dict) else None
    investors = {"date": inv.get("latest_date"), "individual": il.get("individual"), "foreign": il.get("foreign"),
                 "institution": il.get("institution")} if il else None
    return {"ok": True, "unit": "조원", "as_of": fx.get("latest_date"), "updated_at": (ind or {}).get("updated_at"),
            "today": {"net": fx.get("latest"), "ma_4w": fx.get("ma_4w"), "vs_ma_4w": fx.get("vs_ma_4w")},
            "daily": rows[-days:], "weekly": weekly,
            "cum_2y": fx.get("cum_2y"), "cum_window_start": fx.get("cum_window_start"), "investors": investors}


@mcp.tool
def get_foreign_flow(days: int = 20) -> dict:
    """코스피 외국인 순매수(조원)와 4주 이동평균(20영업일 평균) 조회. vs_ma_4w 는 당일 순매수가 4주 이평보다 크면 above, 아니면 below.
    daily 는 일별 표, weekly 는 월요일 시작 주간 합계(net_sum)와 4주 이평 상회·하회 일수. days 는 일별 표 길이(기본 20, 최대 90).
    investors 는 같은 날 개인·외국인·기관 순매수. 값은 주요지표 탭과 같은 저장본이며 새로 수집하지 않음."""
    require_allowed_email()
    try:
        n = max(1, min(90, int(days)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "bad_request", "message": "days 는 정수"}
    d, err = _api("/api/indicators", timeout=15)
    if err:
        return err
    out = _foreign_flow(d, n)
    log.info("get_foreign_flow as_of=%s days=%d", out.get("as_of"), n)
    return out


_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _r2(v):
    return None if v is None else round(float(v), 2)


def _period_days(dates, p_start, p_end):
    before = [d for d in dates if d < p_start]
    inside = [d for d in dates if p_start <= d <= p_end]
    if not before or not inside:
        return None
    return before[-1], inside[-1], len(inside)


def _ranked(rows):
    rows.sort(key=lambda r: (r["return"] is None, -(r["return"] or 0)))
    out, n = [], 0
    for r in rows:
        if r["return"] is not None:
            n += 1
        out.append(dict({"rank": n if r["return"] is not None else None}, **r))
    return out


def _sector_returns(week, start, end):
    week, start, end = (week or "").strip(), (start or "").strip(), (end or "").strip()
    for v in (week, start, end):
        if v and not _DATE_RE.fullmatch(v):
            return {"ok": False, "error": "bad_request", "message": "날짜는 YYYY-MM-DD"}
    try:
        ds, de, dw = [date.fromisoformat(v) if v else None for v in (start, end, week)]
    except ValueError:
        return {"ok": False, "error": "bad_request", "message": "없는 날짜"}
    if bool(ds) != bool(de):
        return {"ok": False, "error": "bad_request", "message": "start 와 end 는 함께 준다"}
    if ds and ds > de:
        return {"ok": False, "error": "bad_request", "message": "start 가 end 보다 늦다"}
    bounds, err = _api("/api/sector-leaders/bounds", timeout=15)
    if err:
        return err
    oldest, newest = (bounds or {}).get("oldest"), (bounds or {}).get("newest")
    if not oldest or not newest:
        return {"ok": False, "error": "no_data", "message": "주도섹터 캐시가 없습니다"}
    out_of_range = {"ok": False, "error": "out_of_range", "message": f"자료 범위는 {oldest} ~ {newest}", "bounds": bounds}
    if ds:
        p_start, p_end, week_start = ds.isoformat(), de.isoformat(), None
        if p_end > newest:
            return out_of_range
    else:
        if dw:
            monday = dw - timedelta(days=dw.weekday())
        else:
            nd = date.fromisoformat(newest)
            monday = nd - timedelta(days=(nd.weekday() - 4) % 7) - timedelta(days=4)
        p_start, p_end, week_start = monday.isoformat(), (monday + timedelta(days=4)).isoformat(), monday.isoformat()
    sl, err = _api("/api/sector-leaders", timeout=30)
    if err:
        return err
    kr, us = (sl or {}).get("kr") or {}, (sl or {}).get("us") or {}
    kr_bench = ((((kr.get("sector_modes") or {}).get("etf") or {}).get("series") or {}).get("_benchmark") or {})
    idx = kr.get("index_series") or {}
    kr_dates = [d for d in (kr_bench.get("dates") or idx.get("dates") or []) if oldest <= d <= newest]
    us_dates = [d for d in (((us.get("series") or {}).get("_benchmark") or {}).get("dates") or []) if oldest <= d <= newest]
    kp, up = _period_days(kr_dates, p_start, p_end), _period_days(us_dates, p_start, p_end)
    if not kp or not up:
        return out_of_range
    partial = week_start is not None and p_end > newest
    calls = {}
    for b, e in (kp[:2], up[:2]):
        if (b, e) not in calls:
            d, err = _api("/api/sector-leaders/custom", {"start": b, "end": e, "mode": "etf"}, timeout=30)
            if err:
                if d and d.get("bounds"):
                    err["bounds"] = d["bounds"]
                return err
            calls[(b, e)] = d
    kd, ud = calls[kp[:2]], calls[up[:2]]
    kr_rows_src = (kd.get("kr") or {}).get("wics_sectors") or []
    us_rows_src = (ud.get("us") or {}).get("sectors") or []
    kospi = next((r.get("benchmark_return") for r in kr_rows_src if r.get("benchmark_return") is not None), None)
    sp500 = next((r.get("benchmark_return") for r in us_rows_src if r.get("benchmark_return") is not None), None)
    kq = dict(zip(idx.get("dates") or [], idx.get("kosdaq") or []))
    kq0, kq1 = kq.get(kp[0]), kq.get(kp[1])
    kosdaq = _r2((kq1 / kq0 - 1) * 100) if kq0 and kq1 is not None else None
    kr_rows = [{"name": r.get("name"), "code": r.get("code"), "return": _r2(r.get("sector_return")),
                "excess": _r2(r["sector_return"] - kospi) if r.get("sector_return") is not None and kospi is not None else None,
                "mapped_us": r.get("mapped_us"), "mapped_us_approx": bool(r.get("mapped_us_approx"))} for r in kr_rows_src]
    us_rows = [{"ticker": r.get("ticker"), "name": r.get("name"), "return": _r2(r.get("sector_return")),
                "excess": _r2(r["sector_return"] - sp500) if r.get("sector_return") is not None and sp500 is not None else None,
                "mapped_kr": r.get("mapped_kr") or []} for r in us_rows_src]
    return {"ok": True, "week_start": week_start, "period": {"start": p_start, "end": p_end}, "partial": partial,
            "kr": {"base_date": kp[0], "end_date": kp[1], "trading_days": kp[2], "kospi_return": _r2(kospi),
                   "kosdaq_return": kosdaq, "sectors": _ranked(kr_rows)},
            "us": {"base_date": up[0], "end_date": up[1], "trading_days": up[2], "sp500_return": _r2(sp500),
                   "sectors": _ranked(us_rows)}}


@mcp.tool
def get_sector_returns(week: str = "", start: str = "", end: str = "") -> dict:
    """주간 복기 채점용 섹터 수익률 조회(그 주에 어느 섹터가 올랐나). 한국 섹터·코스피·코스닥, 미국 섹터 ETF·S&P500 의 기간 수익률(%, 소수 둘째 자리)과 순위.
    week 는 그 주의 아무 날짜(YYYY-MM-DD)나 되며 그 주 월~금을 계산한다. start·end 를 둘 다 주면 임의 기간이고 week 는 무시한다. 아무것도 안 주면 자료가 있는 가장 최근에 끝난 주.
    수익률은 기간 첫날 직전 거래일 종가 대비라 월요일(또는 start 날) 등락이 포함된다. 한국·미국은 각자의 거래일로 출발점(base_date)과 끝(end_date)을 잡는다.
    주가 아직 끝나지 않았으면 자료가 있는 날까지 계산하고 partial=true. 자료 범위 밖이면 out_of_range 와 가능한 범위, 날짜 형식이 틀리면 bad_request.
    한국 섹터는 ETF 구성 종목 기준 35개이며 현재 구성을 과거에 그대로 적용한 값이다. excess 는 코스피(미국은 S&P500) 대비 초과수익. 주도섹터 탭의 저장본으로 계산하며 새로 수집하지 않는다."""
    require_allowed_email()
    out = _sector_returns(week, start, end)
    if out.get("ok"):
        log.info("get_sector_returns week_start=%s kr=%s~%s us=%s~%s partial=%s", out["week_start"], out["kr"]["base_date"],
                 out["kr"]["end_date"], out["us"]["base_date"], out["us"]["end_date"], out["partial"])
    else:
        log.info("get_sector_returns error=%s week=%s start=%s end=%s", out.get("error"), (week or "")[:10], (start or "")[:10], (end or "")[:10])
    return out


@mcp.tool
def read_link(url: str, offset: int = 0) -> dict:
    """웹 기사·PDF·네이버 블로그 링크를 맥미니(집 인터넷)에서 열어 본문 글자를 읽는다. 클라우드에서 막히는 사이트용.
    긴 글은 next_offset 이 null 이 될 때까지 offset 을 바꿔 이어 읽는다. 유튜브는 get_youtube_transcript 를 쓴다.
    로그인·유료 구독이 필요한 매체와 엑스(트위터)는 못 읽는다. 사진으로만 된 내용은 못 읽으며, images 는 블로그 본문 사진 개수다.
    읽기만 하고 저장하지 않는다."""
    require_allowed_email()
    try:
        o = max(0, int(offset or 0))
    except (TypeError, ValueError):
        return {"ok": False, "error": "bad_request", "message": "offset 은 정수"}
    u = (url or "").strip()
    host = (urlparse(u).hostname or "").lower()
    d, err = _api("/api/link/read", {"url": u, "offset": o, "max_chars": 40000}, timeout=60)
    if err:
        log.info("read link: host=%s offset=%d error=%s", host, o, err.get("error"))
        if isinstance(d, dict) and d.get("error") == err.get("error"):
            return {**d, "ok": False}
        return err
    log.info("read link: host=%s kind=%s status=%s offset=%d chars=%d", host, d.get("kind"), d.get("status"), o, len(d.get("text") or ""))
    return d


@mcp.tool
def get_youtube_transcript(url: str, offset: int = 0) -> dict:
    """유튜브 영상의 자막(스크립트) 본문. 문단 앞 [mm:ss] 는 영상 시각. 긴 영상은 next_offset 이 null 이 될 때까지 이어 읽을 것(결론은 끝부분에 있는 경우가 많다). 자막이 없는 영상은 no_transcript."""
    require_allowed_email()
    try:
        o = max(0, int(offset or 0))
    except (TypeError, ValueError):
        return {"ok": False, "error": "bad_request", "message": "offset 은 정수"}
    d, err = _api("/api/youtube/transcript", {"url": (url or "").strip(), "offset": o, "max_chars": 40000}, timeout=60)
    if err:
        return err
    log.info("youtube transcript: video_id=%s offset=%d chars=%d", d.get("video_id"), o, len(d.get("text") or ""))
    return d


if __name__ == "__main__":
    log.info(
        "MCP 서버 시작: fastmcp=%s base_url=%s callback=%s%s mcp=%s%s",
        fastmcp.__version__,
        BASE_URL,
        BASE_URL,
        auth._redirect_path,
        BASE_URL,
        MCP_PATH,
    )
    try:
        import asyncio
        _tools = asyncio.run(mcp.list_tools(run_middleware=False))
        log.info("등록 도구 %d개: %s", len(_tools), ", ".join(sorted(t.name for t in _tools)))
    except Exception as e:  # 목록 출력 실패가 서버 시작을 막지 않도록
        log.warning("도구 목록 출력 실패: %s", type(e).__name__)
    mcp.run(transport="http", host="127.0.0.1", port=8100, path=MCP_PATH, show_banner=False)
