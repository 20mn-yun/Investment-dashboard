"""네이버 부동산(fin.land.naver.com) 매매 매물 수집·판정·알림.

공식 API 가 없어 설치된 Google Chrome 을 Playwright 로 띄우고(깨끗한 임시 프로필), fin.land 홈을 한 번 연 뒤
같은 페이지 안에서 단지 페이지가 스스로 쓰는 front-api 를 부른다. 이 파일은 표준 라이브러리와 playwright 만 쓴다
(.venv-realestate 의 파이썬으로 실행. 대시보드 파이썬에는 playwright 를 넣지 않는다).

  --once            설정의 단지를 한 번 수집·판정·알림 (처음 회차는 저장만 하고 조건에 맞는 매물을 요약 1건으로 보냄).
                    지정가(평형별 designated_eok) 이하 매물은 🚨 알림을 따로 보낸다
  --targets         --once 와 함께: 지정가가 있는 단지의 그 평형만 받아 🚨 지정가 알림만 보낸다(매물 표·요약·갱신 시각은 그대로).
                    지정가가 하나도 없으면 네이버에 접속하지 않고 끝낸다. 오늘 차단된 회차가 있으면 건너뛴다
  --wait-lock N     다른 매물 수집이 진행 중이면 최대 N초 기다린다(기본 0 = 바로 건너뜀)
  --test-designated 🚨 지정가 알림 양식 시험 메시지 1건 발송('[테스트]' 표시, 알림 이력에 남기지 않음)
  --dry-run         수집·판정만 하고 출력 (매물 저장·알림·상태 파일 쓰기 없음)
  --test-alert      알림 양식 시험 메시지 1건 발송
  --complex-info N  단지 번호 N 의 이름·주소·평형 목록을 JSON 으로 출력
"""
import argparse
import json
import os
import random
import re
import sqlite3
import sys
import tempfile
import time
import urllib.request
from datetime import datetime

_BD = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(_BD, "realestate_config.json")
CACHE_DIR = os.path.join(_BD, "cache")
DB_PATH = os.path.join(CACHE_DIR, "realestate.db")
BASELINE_PATH = os.path.join(CACHE_DIR, "realestate_summary.json")
LISTINGS_SUMMARY_PATH = os.path.join(CACHE_DIR, "realestate_listings_summary.json")
STATE_PATH = os.path.join(CACHE_DIR, "realestate_listings_state.json")
LOCK_PATH = os.path.join(CACHE_DIR, "realestate_listings.lock")
DART_CFG_PATH = os.path.join(_BD, "dart_monitor_config.json")
ENV_PATH = os.path.join(_BD, ".env")

HOME_URL = "https://fin.land.naver.com/home"
ARTICLE_LINK = "https://fin.land.naver.com/articles/{}"
COMPLEX_API = "/front-api/v1/complex?complexNumber={}"
PYEONG_API = "/front-api/v1/complex/pyeongGroups?complexNumber={}"
ARTICLE_LIST_API = "/front-api/v1/complex/article/list"
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
PAGE_SIZE = 30
MAX_PAGES = 30
REQ_INTERVAL = 1.2
REQ_JITTER = 1.0
LAUNCH_WAITS = (0, 120, 300)
FAIL_ALERT_HOURS = 6
BLOCK_STATUSES = (403, 429)
LEVEL_ICON = {1: "🟡", 2: "🔴", 3: "🟣"}
LEVEL_PCT = {1: 10, 2: 15, 3: 20}
DEFAULT_ALERT_MIN_DISCOUNT = 0.15
DESIGNATED_ICON = "🚨"
DIR_KO = {"EE": "동향", "WW": "서향", "SS": "남향", "NN": "북향", "ES": "남동향", "WS": "남서향", "EN": "북동향", "WN": "북서향",
          "SE": "남동향", "SW": "남서향", "NE": "북동향", "NW": "북서향"}

FETCH_JS = """async (p) => {
    const o = p.body
        ? {method: 'POST', headers: {'Content-Type': 'application/json', 'Accept': 'application/json, text/plain, */*'},
           body: JSON.stringify(p.body)}
        : {headers: {'Accept': 'application/json, text/plain, */*'}};
    const r = await fetch(p.url, o);
    return {status: r.status, text: await r.text()};
}"""


class CollectError(Exception):
    pass


class BlockedError(CollectError):
    """차단·제한 응답(403·429). 재시도하지 않고 회차 전체를 멈춘다."""


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _atomic_write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix="." + os.path.basename(path) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def _env(name):
    if os.environ.get(name):
        return os.environ[name]
    try:
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith(name + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def tg_send(text):
    token = _env("TELEGRAM_TOKEN_GENERAL")
    chat_id = ((_read_json(DART_CFG_PATH, {}).get("telegram_chat_ids") or {}).get("general"))
    if not token or not chat_id:
        print("텔레그램 설정 없음 — 발송 생략")
        return False
    data = json.dumps({"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return bool(json.loads(r.read().decode()).get("ok"))
    except Exception as e:
        print(f"텔레그램 발송 실패: {type(e).__name__}")
        return False


class FinLand:
    """fin.land 세션 하나. with 문으로 쓴다."""

    def __init__(self, headless=True):
        self.headless = headless
        self.requests = 0
        self._pw = self._browser = self._page = None
        self._last = 0.0

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        try:
            self._open()
        except BlockedError:
            raise
        except CollectError as e:
            print(f"  {e} — 브라우저를 다시 띄워 한 번 재시도", flush=True)
            self._open()
        return self

    def __exit__(self, *exc):
        self._close_browser()
        if self._pw:
            self._pw.stop()

    def _close_browser(self):
        if self._browser:
            try:
                self._browser.close()
            except Exception:
                pass
        self._browser = self._page = None

    def _launch(self):
        last = None
        for i, wait in enumerate(LAUNCH_WAITS):
            if wait:
                print(f"  Chrome 기동 실패({last}) — {wait}초 뒤 다시 시도 {i}/{len(LAUNCH_WAITS) - 1}", flush=True)
                time.sleep(wait)
            self._close_browser()
            try:
                self._browser = self._pw.chromium.launch(channel="chrome", headless=self.headless, timeout=120000,
                                                         args=["--disable-blink-features=AutomationControlled"])
                return
            except Exception as e:
                last = f"{type(e).__name__}: {str(e).splitlines()[0][:120]}"
        raise CollectError(f"Chrome 기동 {len(LAUNCH_WAITS)}회 실패: {last}")

    def _open(self):
        self._launch()
        try:
            ctx = self._browser.new_context(user_agent=UA, viewport={"width": 390, "height": 844},
                                            is_mobile=True, locale="ko-KR")
            self._page = ctx.new_page()
            resp = self._page.goto(HOME_URL, wait_until="domcontentloaded", timeout=45000)
            self.requests += 1
            self._page.wait_for_timeout(2000)
        except Exception as e:
            raise CollectError(f"홈 로드 실패: {type(e).__name__}: {str(e).splitlines()[0][:120]}")
        status = resp.status if resp else None
        if status in BLOCK_STATUSES:
            raise BlockedError(f"홈 로드 차단 응답: HTTP {status}")
        if status != 200 or "fin.land.naver.com" not in self._page.url:
            raise CollectError(f"홈 로드 실패: HTTP {status} {self._page.url[:80]}")

    def _throttle(self):
        wait = REQ_INTERVAL + random.uniform(0, REQ_JITTER) - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()

    def call(self, url, body=None, _retried=False):
        self._throttle()
        self.requests += 1
        try:
            r = self._page.evaluate(FETCH_JS, {"url": url, "body": body})
        except Exception as e:
            r = {"status": -1, "text": f"{type(e).__name__}: {str(e)[:120]}"}
        if r["status"] in BLOCK_STATUSES:
            raise BlockedError(f"{url.split('?')[0]} 차단 응답 HTTP {r['status']}: {' '.join(r['text'][:160].split())}")
        if r["status"] != 200:
            if _retried:
                raise CollectError(f"{url.split('?')[0]} HTTP {r['status']}: {' '.join(r['text'][:160].split())}")
            print(f"  {url.split('?')[0]} HTTP {r['status']} — 브라우저를 다시 띄워 한 번 재시도", flush=True)
            self._open()
            return self.call(url, body, _retried=True)
        try:
            d = json.loads(r["text"])
        except ValueError:
            raise CollectError(f"{url.split('?')[0]} JSON 아님: {r['text'][:120]}")
        if isinstance(d, dict) and d.get("isSuccess") is False:
            raise CollectError(f"{url.split('?')[0]} isSuccess=false: {r['text'][:160]}")
        return d.get("result") if isinstance(d, dict) else d

    def complex_info(self, complex_no):
        c = self.call(COMPLEX_API.format(complex_no)) or {}
        groups = self.call(PYEONG_API.format(complex_no)) or []
        return parse_complex(complex_no, c, groups)

    def target_pyeong_types(self, cx):
        """cx 의 평형(areas)에 드는 네이버 면적 타입 번호. 못 고르면 빈 목록(전체 요청)."""
        groups = self.call(PYEONG_API.format(cx["naver_complex_no"])) or []
        return [t["number"] for g in groups for t in (g.get("pyeongTypes") or [])
                if t.get("number") is not None and area_of(cx, t.get("exclusiveArea"))]

    def sale_articles(self, complex_no, pyeong_types=None):
        body = {"size": PAGE_SIZE, "complexNumber": int(complex_no), "tradeTypes": ["A1"], "pyeongTypes": list(pyeong_types or []),
                "dongNumbers": [], "userChannelType": "MOBILE", "articleSortType": "RANKING_DESC", "lastInfo": []}
        out, total = [], None
        for _ in range(MAX_PAGES):
            res = self.call(ARTICLE_LIST_API, body) or {}
            total = res.get("totalCount", total)
            out.extend(res.get("list") or [])
            if not res.get("hasNextPage"):
                break
            body["lastInfo"] = res.get("lastInfo") or []
            if res.get("seed"):
                body["seed"] = res["seed"]
        else:
            raise CollectError(f"단지 {complex_no} 매물 {MAX_PAGES}페이지 상한 도달(일부만 받음)")
        if total is not None and len(out) != total:
            raise CollectError(f"단지 {complex_no} 받은 묶음 {len(out)} ≠ totalCount {total}")
        return out


def parse_complex(complex_no, c, groups):
    addr = c.get("address") or {}
    types = []
    for g in groups or []:
        for t in g.get("pyeongTypes") or []:
            types.append({"number": t.get("number"), "name": t.get("name"), "exclusive": t.get("exclusiveArea"),
                          "supply": t.get("supplyArea"), "households": t.get("householdCount"),
                          "pyeong_group": g.get("representativePyeongName")})
    return {"complex_no": str(complex_no), "name": c.get("name"), "type": c.get("type"),
            "address": {k: addr.get(k) for k in ("city", "division", "sector", "jibun", "roadName", "legalDivisionNumber")},
            "households": c.get("totalHouseholdNumber"), "dong_count": c.get("dongCount"),
            "use_approval_date": c.get("useApprovalDate"), "pyeong_types": types}


def _floor(floor_info):
    m = re.match(r"\s*(-?\d+)\s*/\s*(\d+)", floor_info or "")
    return (int(m.group(1)), int(m.group(2))) if m else (None, None)


def tenant_terms(texts, keywords):
    joined = " | ".join(t for t in texts if t)
    return sorted({k for k in keywords if k and k in joined})


def parse_group(item, keywords, movein_keywords=()):
    """묶음(같은 집의 여러 중개사 매물) 하나를 한 집으로. 호가는 묶음 안 최저가(만원)."""
    rep = item.get("representativeArticleInfo") or {}
    dup = item.get("duplicatedArticleInfo") or {}
    arts = dup.get("articleInfoList") or [rep]
    prices = [((a.get("priceInfo") or {}).get("dealPrice") or 0) for a in arts]
    prices = [p for p in prices if p > 0] or [((rep.get("priceInfo") or {}).get("dealPrice") or 0)]
    floor_texts = [((a.get("articleDetail") or {}).get("floorInfo") or "") for a in arts]
    exact = [f for f in floor_texts if _floor(f)[0] is not None]
    floor_text = exact[0] if exact else ((rep.get("articleDetail") or {}).get("floorInfo") or "")
    fl, total_fl = _floor(floor_text)
    descs = [((a.get("articleDetail") or {}).get("articleFeatureDescription") or "").strip() for a in arts]
    confirm = [((a.get("verificationInfo") or {}).get("articleConfirmDate") or "") for a in arts]
    exposure = [((a.get("verificationInfo") or {}).get("exposureStartDate") or "") for a in arts]
    rep_desc = ((rep.get("articleDetail") or {}).get("articleFeatureDescription") or "").strip()
    return {
        "rep_article_no": str(rep.get("articleNumber")),
        "article_nos": sorted({str(a.get("articleNumber")) for a in arts + [rep] if a.get("articleNumber")}),
        "complex_no": str(rep.get("complexNumber") or ""),
        "dong": rep.get("dongName"),
        "excl_area": (rep.get("spaceInfo") or {}).get("exclusiveSpace"),
        "type_name": (rep.get("spaceInfo") or {}).get("exclusiveSpaceName"),
        "naver_groups": 1,
        "supply_area": (rep.get("spaceInfo") or {}).get("supplySpace"),
        "floor_text": floor_text, "floor": fl, "total_floor": total_fl,
        "floor_texts": sorted({f for f in floor_texts + [floor_text] if f}),
        "direction": (rep.get("articleDetail") or {}).get("direction"),
        "price": min(prices) // 10000, "price_max": max(prices) // 10000,
        "realtor_count": dup.get("realtorCount") or 1,
        "description": rep_desc or next((d for d in descs if d), ""),
        "descriptions": [d for d in dict.fromkeys(descs) if d],
        "tenant_terms": tenant_terms(descs, keywords),
        "movein_terms": tenant_terms(descs, movein_keywords),
        "confirm_date": max([c for c in confirm if c] or [""]) or None,
        "exposure_date": min([e for e in exposure if e] or [""]) or None,
        "price_change_status": (rep.get("priceInfo") or {}).get("priceChangeStatus"),
    }


def _floor_kind(text):
    m = re.match(r"\s*(-?\d+|[저중고])\s*/\s*(\d+)", text or "")
    if not m:
        return None, None, None
    v, total = m.group(1), int(m.group(2))
    return (None, v, total) if v in "저중고" else (int(v), None, total)


def floors_compatible(a, b):
    fa, ba, ta = _floor_kind(a)
    fb, bb, tb = _floor_kind(b)
    if ta is None or tb is None:
        return True
    if ta != tb:
        return False
    if fa is not None and fb is not None:
        return fa == fb
    if ba and bb:
        return {ba, bb} != {"저", "고"}
    f, band = (fa, bb) if fa is not None else (fb, ba)
    if f is None or band is None:
        return True
    r = f / ta
    return {"저": r <= 0.5, "고": r >= 0.5, "중": 0.2 <= r <= 0.8}[band]


def _units_floor_ok(u, g):
    return all(floors_compatible(x, y) for x in u["floor_texts"] for y in g["floor_texts"])


def _combine(hit, g):
    hit["article_nos"] = sorted(set(hit["article_nos"]) | set(g["article_nos"]))
    hit["price"], hit["price_max"] = min(hit["price"], g["price"]), max(hit["price_max"], g["price_max"])
    hit["realtor_count"] += g["realtor_count"]
    hit["naver_groups"] += g["naver_groups"]
    hit["descriptions"] = list(dict.fromkeys(hit["descriptions"] + g["descriptions"]))
    hit["tenant_terms"] = sorted(set(hit["tenant_terms"]) | set(g["tenant_terms"]))
    hit["movein_terms"] = sorted(set(hit["movein_terms"]) | set(g["movein_terms"]))
    hit["floor_texts"] = sorted(set(hit["floor_texts"]) | set(g["floor_texts"]))
    hit["description"] = hit["description"] or g["description"]
    dates = [d for d in (hit["exposure_date"], g["exposure_date"]) if d]
    hit["exposure_date"] = min(dates) if dates else None
    dates = [d for d in (hit["confirm_date"], g["confirm_date"]) if d]
    hit["confirm_date"] = max(dates) if dates else None
    if hit["floor"] is None and g["floor"] is not None:
        hit["floor"], hit["total_floor"], hit["floor_text"] = g["floor"], g["total_floor"], g["floor_text"]


def finalize_unit(u, low_floor_max=3):
    u["tenant"] = bool(u["tenant_terms"])
    u["check"] = bool(u["tenant_terms"] and u["movein_terms"])
    band = _floor_kind(u.get("floor_text"))[1]
    u["low"] = (u["floor"] is not None and u["floor"] <= low_floor_max) or (u["floor"] is None and band == "저")
    return u


def merge_units(groups, by_article=None, low_floor_max=3):
    """네이버가 확인 방식별로 따로 묶은 같은 집을 합친다. 이전 회차에 같은 집으로 저장된 매물이 들어 있거나,
    동·면적 타입·향·호가(묶음 최저가)가 같고 층 표기가 서로 모순되지 않을 때."""
    by_article = by_article or {}
    out = []
    for g in sorted(groups, key=lambda x: -x["realtor_count"]):
        key = (g["dong"], g["type_name"], g["direction"], g["price"])
        uids = {by_article[n] for n in g["article_nos"] if n in by_article}
        hit = next((u for u in out if uids & u["_uids"]), None)
        if hit is None and g["dong"] and g["type_name"]:
            hit = next((u for u in out if u["_key"] == key and _units_floor_ok(u, g)), None)
        if hit is None:
            out.append(dict(g, _key=key, _uids=set(uids)))
            continue
        _combine(hit, g)
        hit["_uids"] |= uids
    for u in out:
        u.pop("_key", None)
        u.pop("_uids", None)
        finalize_unit(u, low_floor_max)
    return out


def area_of(cx, excl):
    for a in cx.get("areas", []):
        if excl is not None and a.get("excl_min") is not None and a["excl_min"] <= excl <= a["excl_max"]:
            return a
    return None


def designated_amount(area):
    """평형의 지정가(설정은 억, 반환은 만원 정수). 없거나 잘못된 값이면 None."""
    v = (area or {}).get("designated_eok")
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        amt = int(round(float(v) * 10000))
    except (TypeError, ValueError):
        return None
    return amt if amt > 0 else None


def designated_view(cx):
    """지정가가 있는 평형만 남긴 단지 설정. 없으면 None."""
    areas = [a for a in cx.get("areas", []) if designated_amount(a)]
    return dict(cx, areas=areas) if areas else None


def passes_filters(cx, g):
    f = cx.get("filters") or {}
    if f.get("exclude_dongs") and str(g.get("dong") or "") in {str(d) for d in f["exclude_dongs"]}:
        return False
    if f.get("min_floor") is not None and g.get("floor") is not None and g["floor"] < int(f["min_floor"]):
        return False
    return True


def eok(amount):
    if amount is None:
        return ""
    v = round(amount / 10000, 2)
    t = f"{v:.2f}"
    return (t[:-1] if t.endswith("0") else t) + "억"


def _baseline_area(baseline, cx_key, label):
    for c in (baseline or {}).get("complexes", []):
        if c.get("key") == cx_key:
            for a in c.get("areas", []):
                if str(a.get("label")) == str(label):
                    return a
    return None


def basis_prices(barea):
    """(평균가, 최고가) 만원. 계산 불가면 None."""
    if not barea:
        return None, None
    p = barea.get("period") or {}
    if p.get("status") != "ok":
        return None, None
    avg = (p.get("avg") or {}).get("avg") if (p.get("avg") or {}).get("status") == "ok" else None
    return avg, (p.get("max") or {}).get("amount")


def level_of(price, discounts):
    """3 = -20% 이하, 2 = -15% 이하, 1 = -10% 이하, 0 = 그 밖. 요약에 없는 단계는 판정하지 않는다(반올림 전 값 비교)."""
    d = discounts or {}
    for lvl in (3, 2, 1):
        v = d.get(str(LEVEL_PCT[lvl]))
        if v is not None and price <= v:
            return lvl
    return 0


def grade(price, barea):
    t = (barea or {}).get("target") or {}
    if not t.get("amount"):
        return 0, None
    return level_of(price, t.get("discounts")), t


def min_alert_level(cfg):
    """설정 alert_min_discount(기본 0.15) 이상 할인된 등급부터 알림. 0.15 → 2(🔴), 0.20 → 3(🟣)."""
    v = (cfg or {}).get("alert_min_discount", DEFAULT_ALERT_MIN_DISCOUNT)
    try:
        pct = round(float(v) * 100, 6)
    except (TypeError, ValueError):
        pct = DEFAULT_ALERT_MIN_DISCOUNT * 100
    return next((lvl for lvl in (1, 2, 3) if LEVEL_PCT[lvl] >= pct), 4)


def _pct(price, base):
    return None if not base else round((price / base - 1) * 100, 1)


CHECK_NOTE = "입주 가능 표기 있음 — 임대차 확인 필요"


def floor_label(g):
    if g.get("floor") is not None:
        return f"{g['floor']}층"
    return f"{g['floor_text'].split('/')[0]}층" if g.get("floor_text") else ""


def kind_label(g):
    return ("세 낀 매물(확인 필요)" if g.get("check") else "세 낀 매물") if g.get("tenant") else "일반 매물"


def alert_text(cx, area, g, level, barea, period_label, kind, old_price=None, test=False):
    avg, mx = basis_prices(barea)
    head = f"[부동산]{' (시험)' if test else ''} {LEVEL_ICON.get(level, '')} {cx['name']} 전용 {area['label']}㎡"
    fl = floor_label(g)
    low = " (저층)" if g.get("low") and fl != "저층" else ""
    where = " ".join(x for x in (f"{g['dong']}동" if g.get("dong") else "", fl) if x) + low
    parts = []
    if avg:
        parts.append(f"{re.sub(r'\(.*?\)', '', period_label)} 고점 평균가 대비 {_pct(g['price'], avg):+.1f}%")
    if mx:
        parts.append(f"최고가 대비 {_pct(g['price'], mx):+.1f}%")
    kind_txt = "신규 등록" if kind == "new" else f"가격 인하({eok(old_price)} → {eok(g['price'])})"
    lines = [f"{head} {where}".rstrip(), f"{eok(g['price'])} ({' / '.join(parts)})" if parts else eok(g["price"]),
             f"{'세 낀 매물' if g.get('tenant') else '일반 매물'} · {kind_txt}"]
    if g.get("check"):
        lines.append(CHECK_NOTE)
    if g.get("exposure_date"):
        lines.append(f"최초 등록(묶음 기준) {g['exposure_date']}")
    lines.append(ARTICLE_LINK.format(g["rep_article_no"]) if g.get("rep_article_no") else cx.get("naver_url", ""))
    return "\n".join(lines)


def connect():
    os.makedirs(CACHE_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS listings (
            unit_id TEXT PRIMARY KEY,
            complex_key TEXT NOT NULL,
            complex_no TEXT NOT NULL,
            area_label TEXT,
            excl_area REAL,
            supply_area REAL,
            dong TEXT,
            floor_text TEXT,
            floor INTEGER,
            total_floor INTEGER,
            direction TEXT,
            price INTEGER NOT NULL,
            price_max INTEGER,
            rep_article_no TEXT NOT NULL,
            article_nos TEXT NOT NULL,
            realtor_count INTEGER,
            description TEXT,
            descriptions TEXT,
            tenant INTEGER NOT NULL,
            tenant_terms TEXT,
            confirm_date TEXT,
            exposure_date TEXT,
            first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL,
            active INTEGER NOT NULL,
            price_history TEXT NOT NULL,
            alert_level INTEGER NOT NULL DEFAULT 0,
            alert_price INTEGER,
            movein_terms TEXT,
            tenant_check INTEGER NOT NULL DEFAULT 0,
            low_floor INTEGER NOT NULL DEFAULT 0,
            floor_texts TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_listings_complex ON listings(complex_key, active);
        CREATE TABLE IF NOT EXISTS listing_runs (
            id INTEGER PRIMARY KEY,
            run_at TEXT NOT NULL,
            complex_key TEXT NOT NULL,
            status TEXT NOT NULL,
            groups INTEGER,
            requests INTEGER,
            seconds REAL,
            message TEXT
        );
        CREATE TABLE IF NOT EXISTS designated_alerts (
            id INTEGER PRIMARY KEY,
            complex_key TEXT NOT NULL,
            area_label TEXT NOT NULL,
            unit_id TEXT,
            article_nos TEXT NOT NULL,
            dong TEXT,
            floor INTEGER,
            floor_text TEXT,
            direction TEXT,
            price INTEGER NOT NULL,
            designated INTEGER NOT NULL,
            reason TEXT,
            mode TEXT,
            sent_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_designated_alerts ON designated_alerts(complex_key, area_label);
    """)
    have = {r[1] for r in con.execute("PRAGMA table_info(listings)")}
    for col, decl in (("movein_terms", "TEXT"), ("tenant_check", "INTEGER NOT NULL DEFAULT 0"),
                      ("low_floor", "INTEGER NOT NULL DEFAULT 0"), ("floor_texts", "TEXT")):
        if col not in have:
            con.execute(f"ALTER TABLE listings ADD COLUMN {col} {decl}")
    if "mode" not in {r[1] for r in con.execute("PRAGMA table_info(listing_runs)")}:
        con.execute("ALTER TABLE listing_runs ADD COLUMN mode TEXT")
    con.commit()
    return con


def _existing_units(con, complex_key):
    rows = con.execute("SELECT unit_id, article_nos, price, alert_level, active, price_history, alert_price FROM listings WHERE complex_key=?",
                       (complex_key,)).fetchall()
    by_article = {}
    units = {}
    for uid, nos, price, lvl, active, hist, aprice in rows:
        units[uid] = {"price": price, "alert_level": lvl, "active": active, "history": json.loads(hist), "alert_price": aprice}
        for n in json.loads(nos):
            by_article[n] = uid
    return units, by_article


def judge(cx, groups, units, by_article, baseline, min_level=2):
    """묶음마다 기존 집과 맞추고 등급·알림 여부를 정한다. DB 는 건드리지 않는다.
    알림은 min_level(기본 2 = 🔴) 이상 등급이 새로 등록·가격 인하로 지난 알림 등급보다 높아질 때만."""
    out, claimed = [], set()
    for g in sorted(groups, key=lambda x: -x["realtor_count"]):
        area = area_of(cx, g["excl_area"])
        uid = next((by_article[n] for n in g["article_nos"] if n in by_article and by_article[n] not in claimed), None)
        if uid:
            claimed.add(uid)
        old = units.get(uid) if uid else None
        kind = "new" if old is None else ("price_down" if g["price"] < old["price"] else ("same" if g["price"] == old["price"] else "price_up"))
        barea = _baseline_area(baseline, cx["key"], area["label"]) if area else None
        level, target = grade(g["price"], barea) if area else (0, None)
        ok_filter = passes_filters(cx, g)
        prev_level = old["alert_level"] if old else 0
        notify = bool(area and ok_filter and level >= min_level and kind in ("new", "price_down") and level > prev_level)
        if (old and old["active"] == 0 and kind == "same" and level >= min_level and level > prev_level and area and ok_filter
                and not (prev_level >= min_level and old.get("alert_price") == g["price"])):
            notify = True
        new_id = f"naver-{g['rep_article_no']}"
        if not uid and (new_id in claimed or new_id in units):
            new_id = f"naver-{g['article_nos'][-1]}"
        claimed.add(uid or new_id)
        out.append(dict(g, unit_id=uid or new_id, area=area, barea=barea, level=level,
                        target=target, kind=kind, old_price=old["price"] if old else None,
                        passes_filters=ok_filter, notify=notify, prev_level=prev_level))
    return out


def save(con, cx, judged, now):
    seen = set()
    with con:
        for j in judged:
            uid = j["unit_id"]
            seen.add(uid)
            row = con.execute("SELECT price_history, alert_level, alert_price, first_seen FROM listings WHERE unit_id=?", (uid,)).fetchone()
            hist = json.loads(row[0]) if row else []
            if not hist or hist[-1][1] != j["price"]:
                hist.append([now, j["price"]])
            old_lvl = row[1] if row else 0
            lvl = max(j["level"], old_lvl) if j["notify"] else old_lvl
            alert_price = j["price"] if j["notify"] else (row[2] if row else None)
            con.execute("""INSERT OR REPLACE INTO listings (unit_id, complex_key, complex_no, area_label, excl_area, supply_area, dong,
                floor_text, floor, total_floor, direction, price, price_max, rep_article_no, article_nos, realtor_count, description,
                descriptions, tenant, tenant_terms, confirm_date, exposure_date, first_seen, last_seen, active, price_history,
                alert_level, alert_price, movein_terms, tenant_check, low_floor, floor_texts)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (uid, cx["key"], j["complex_no"], j["area"]["label"] if j["area"] else None, j["excl_area"], j["supply_area"],
                         j["dong"], j["floor_text"], j["floor"], j["total_floor"], j["direction"], j["price"], j["price_max"],
                         j["rep_article_no"], json.dumps(j["article_nos"]), j["realtor_count"], j["description"],
                         json.dumps(j["descriptions"], ensure_ascii=False), 1 if j["tenant"] else 0,
                         json.dumps(j["tenant_terms"], ensure_ascii=False), j["confirm_date"], j["exposure_date"],
                         row[3] if row else now, now, 1, json.dumps(hist), lvl, alert_price,
                         json.dumps(j["movein_terms"], ensure_ascii=False), 1 if j["check"] else 0, 1 if j["low"] else 0,
                         json.dumps(j["floor_texts"], ensure_ascii=False)))
        gone = [r[0] for r in con.execute("SELECT unit_id FROM listings WHERE complex_key=? AND active=1", (cx["key"],)) if r[0] not in seen]
        con.executemany("UPDATE listings SET active=0 WHERE unit_id=?", [(u,) for u in gone])
    return len(gone)


def designated_records(con, complex_key):
    rows = con.execute("SELECT area_label, article_nos, dong, floor, direction, price, designated, sent_at FROM designated_alerts "
                       "WHERE complex_key=? ORDER BY sent_at, id", (complex_key,)).fetchall()
    return [{"area_label": r[0], "article_nos": json.loads(r[1]), "dong": r[2], "floor": r[3], "direction": r[4],
             "price": r[5], "designated": r[6], "sent_at": r[7]} for r in rows]


def _known(a, b):
    return a not in (None, "") and b not in (None, "")


def same_house(rec, g):
    """지정가 알림 이력(rec)과 지금 매물(g)이 같은 집인가. 매물 번호가 겹치거나 동·층(숫자)·향이 모두 같으면 같은 집.
    동·층·향 중 아는 값이 서로 다르면 다른 집. 애매하면 다른 집(=알림을 보냄)으로 본다."""
    if _known(rec.get("dong"), g.get("dong")) and str(rec["dong"]) != str(g["dong"]):
        return False
    if rec.get("floor") is not None and g.get("floor") is not None and int(rec["floor"]) != int(g["floor"]):
        return False
    if _known(rec.get("direction"), g.get("direction")) and rec["direction"] != g["direction"]:
        return False
    if set(rec.get("article_nos") or []) & set(g.get("article_nos") or []):
        return True
    return (_known(rec.get("dong"), g.get("dong")) and _known(rec.get("direction"), g.get("direction"))
            and rec.get("floor") is not None and g.get("floor") is not None)


def designated_decision(g, designated, records):
    """(사유, 지난 알림 가격) 또는 None. 사유: new(처음) / price_down(지난 🚨 가격보다 내림) / changed(지정가가 바뀐 뒤 처음)."""
    if designated is None or g["price"] > designated:
        return None
    matched = [r for r in records if same_house(r, g)]
    if not matched:
        return "new", None
    same = [r for r in matched if r["designated"] == designated]
    if not same:
        return "changed", None
    last = same[-1]["price"]
    return ("price_down", last) if g["price"] < last else None


def already_designated(j, records):
    """이 매물을 지금 가격으로 이미 🚨 알렸는가(🟡🔴 알림에서 뺄지 판단)."""
    return any(r["price"] == j["price"] and str(r["area_label"]) == str((j.get("area") or {}).get("label")) and same_house(r, j)
               for r in records)


def designated_candidates(con, cx, units, baseline):
    """지정가 이하이면서 아직 알리지 않은(또는 다시 알릴) 매물. units 는 merge_units/judge 결과."""
    recs = designated_records(con, cx["key"])
    out = []
    for g in units:
        area = g.get("area") or area_of(cx, g.get("excl_area"))
        amt = designated_amount(area)
        if not amt or g["price"] > amt or not passes_filters(cx, g):
            continue
        label = str(area["label"])
        dec = designated_decision(g, amt, [r for r in recs if str(r["area_label"]) == label])
        if dec:
            out.append(dict(g, area=area, designated=amt, d_reason=dec[0], d_last=dec[1],
                            barea=g.get("barea") or _baseline_area(baseline, cx["key"], label)))
    return sorted(out, key=lambda x: (str(x["area"]["label"]), x["price"]))


def designated_text(cx, g, period_label, test=False, min_level=2):
    avg, _ = basis_prices(g.get("barea"))
    lvl = grade(g["price"], g.get("barea"))[0] if g.get("barea") else 0
    badge = f" · {LEVEL_ICON[lvl]} -{LEVEL_PCT[lvl]}% 이하" if lvl >= min_level else ""
    head = f"{DESIGNATED_ICON} {'[테스트] ' if test else ''}[부동산] 지정가 이하 매물{badge} — {cx['name']} 전용 {g['area']['label']}㎡"
    fl = floor_label(g)
    where = " · ".join(x for x in (f"{g['dong']}동" if g.get("dong") else "", fl,
                                     DIR_KO.get(g.get("direction") or "", g.get("direction") or "")) if x)
    tags = ["세 낀 매물" if g.get("tenant") else "일반 매물"]
    if g.get("low") and fl != "저층":
        tags.append("저층")
    if g.get("check"):
        tags.append("확인 필요")
    basis = (f"{re.sub(r'\(.*?\)', '', period_label).strip()} 고점 평균가 {eok(avg)} 대비 {_pct(g['price'], avg):+.1f}%"
             if avg else "기준가 없음(거래 부족)")
    lines = [head, f"호가 {eok(g['price'])} (지정가 {eok(g['designated'])})", basis]
    if where:
        lines.append(where)
    lines.append(" · ".join(tags))
    if g.get("check"):
        lines.append(CHECK_NOTE)
    if g.get("d_reason") == "price_down":
        lines.append(f"가격 인하: 지난 {DESIGNATED_ICON} 알림 {eok(g['d_last'])} → {eok(g['price'])}")
    elif g.get("d_reason") == "changed":
        lines.append("지정가가 바뀌어 다시 알림")
    if g.get("exposure_date"):
        lines.append(f"최초 등록(묶음 기준) {g['exposure_date']}")
    lines.append(ARTICLE_LINK.format(g["rep_article_no"]) if g.get("rep_article_no") else cx.get("naver_url", ""))
    return "\n".join(lines)


def send_designated(con, cx, cands, period_label, now, mode, dry=False, min_level=2):
    """🚨 알림을 보내고, 발송에 성공한 것만 이력에 남긴다. 보낸 매물의 unit_id·가격 목록을 돌려준다.
    하락률과 상관없이 보낸다. 🔴·🟣에도 해당하면 본문 머리에 그 등급을 적는다."""
    sent = []
    for g in cands:
        text = designated_text(cx, g, period_label, min_level=min_level)
        if dry:
            print("   --- (dry-run) 보낼 🚨 알림\n   " + text.replace("\n", "\n   "))
            continue
        ok = tg_send(text)
        print(f"  {DESIGNATED_ICON} 지정가 알림 {g.get('unit_id') or g.get('rep_article_no')} {eok(g['price'])}: {'성공' if ok else '실패'}", flush=True)
        if not ok:
            continue
        with con:
            con.execute("INSERT INTO designated_alerts (complex_key, area_label, unit_id, article_nos, dong, floor, floor_text, direction, "
                        "price, designated, reason, mode, sent_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (cx["key"], str(g["area"]["label"]), g.get("unit_id"), json.dumps(g.get("article_nos") or []), g.get("dong"),
                         g.get("floor"), g.get("floor_text"), g.get("direction"), g["price"], g["designated"], g["d_reason"], mode, now))
        sent.append((g.get("unit_id"), g["price"]))
    return sent


LISTING_KEYS = ("unit_id", "rep_article_no", "dong", "floor_text", "floor", "total_floor", "direction", "excl_area", "type_name",
                "price", "price_max", "tenant", "check", "low", "tenant_terms", "movein_terms", "realtor_count", "naver_groups",
                "exposure_date", "confirm_date", "level", "passes_filters", "description")


def _min_info(rows):
    if not rows:
        return None
    r = min(rows, key=lambda x: (x["price"], -x["realtor_count"]))
    same = [x for x in rows if x["price"] == r["price"]]
    return {"price": r["price"], "unit_id": r["unit_id"], "count_at_min": len(same),
            "low": all(x.get("low") for x in same), "check": all(x.get("check") for x in same)}


def area_summary(judged_or_rows, cx):
    out = {}
    for a in cx.get("areas", []):
        rows = [r for r in judged_or_rows if r.get("area") and str(r["area"]["label"]) == str(a["label"])]
        ten = [r for r in rows if r["tenant"]]
        nor = [r for r in rows if not r["tenant"]]
        mt, mn = _min_info(ten), _min_info(nor)
        out[str(a["label"])] = {
            "name": f"전용 {a['label']}㎡", "count_tenant": len(ten), "count_normal": len(nor),
            "count_check": sum(1 for r in ten if r.get("check")),
            "min_tenant": mt["price"] if mt else None, "min_normal": mn["price"] if mn else None,
            "min_tenant_info": mt, "min_normal_info": mn,
            "min_all": min(r["price"] for r in rows) if rows else None,
            "listings": sorted([{k: r.get(k) for k in LISTING_KEYS} | {"link": ARTICLE_LINK.format(r["rep_article_no"])} for r in rows],
                               key=lambda x: (x["price"], -x["realtor_count"])),
        }
    return out


def _state():
    return _read_json(STATE_PATH, {"initialized": {}, "fail_alerts": {}})


def fail_alert(reason, state, dry):
    key = re.sub(r"\d+", "#", reason)[:80]
    last = state["fail_alerts"].get(key)
    if last and time.time() - last < FAIL_ALERT_HOURS * 3600:
        print(f"  같은 실패 알림을 {FAIL_ALERT_HOURS}시간 안에 보냈으므로 생략")
        return
    if dry:
        print(f"  (dry-run) 보낼 알림: [부동산] 매물 수집 실패: {reason}")
        return
    tg_send(f"[부동산] 매물 수집 실패: {reason}")
    state["fail_alerts"][key] = time.time()


def _log_run(con, now, key, status, mode, groups=None, requests=None, seconds=None, message=None):
    with con:
        con.execute("INSERT INTO listing_runs (run_at, complex_key, status, groups, requests, seconds, message, mode) VALUES (?,?,?,?,?,?,?,?)",
                    (now, key, status, groups, requests, seconds, message, mode))


def run(dry=False, only=None, targets=False):
    """targets=False: 전체 수집(18시). targets=True: 지정가가 있는 평형만 받아 🚨 알림만(10·14시, 매물 표·요약은 그대로)."""
    cfg = load_config()
    keywords = cfg.get("tenant_keywords", [])
    movein = cfg.get("movein_keywords", [])
    low_max = int(cfg.get("low_floor_max", 3))
    baseline = _read_json(BASELINE_PATH, None)
    period_label = (cfg.get("baselines", {}).get("period") or {}).get("label", "기준 기간")
    mode = "targets" if targets else "full"
    min_level = min_alert_level(cfg)
    state = _state()
    today = datetime.now().date().isoformat()
    complexes = [c for c in cfg.get("complexes", []) if c.get("naver_complex_no") and (not only or str(only) in (c["naver_complex_no"], c.get("key")))]
    if targets:
        complexes = [v for v in (designated_view(c) for c in complexes) if v]
        if not complexes:
            print("지정가가 있는 평형이 없음 — 네이버에 접속하지 않고 끝냄")
            return 0, {}, period_label
        if state.get("blocked_on") == today:
            print(f"오늘({today}) 앞선 회차가 차단 응답을 받았으므로 이번 지정가 회차는 건너뜀(18시 전체 회차는 그대로 실행)")
            return 0, {}, period_label
    if not complexes:
        print("수집할 단지 없음(naver_complex_no 가 있는 단지가 없음)")
        return 0, {}, period_label
    if baseline is None:
        print(f"기준가 요약({BASELINE_PATH}) 없음 — 등급을 매기지 않는다. realestate_trades.py --summary 를 먼저 돌릴 것")
    t0 = time.time()
    now = datetime.now().isoformat(timespec="seconds")
    results = {}
    skipped, stop = [], None
    code = 0
    total_requests = None
    con = connect()
    try:
        with FinLand() as fl:
            for cx in complexes:
                c0, r0 = time.time(), fl.requests
                try:
                    raw = fl.sale_articles(cx["naver_complex_no"], fl.target_pyeong_types(cx))
                except CollectError as e:
                    blocked = isinstance(e, BlockedError)
                    print(f"[{cx['name']}] 수집 실패{'(차단 — 회차 중단)' if blocked else '(이 단지만 건너뜀)'}: {e}", flush=True)
                    if not dry:
                        _log_run(con, now, cx["key"], "blocked" if blocked else "fail", mode, None, fl.requests - r0,
                                 round(time.time() - c0, 1), str(e)[:300])
                    code = 1
                    if blocked:
                        stop = f"{cx['name']} {e}"
                        break
                    skipped.append((cx["name"], str(e)))
                    continue
                units, by_article = _existing_units(con, cx["key"])
                groups = merge_units([parse_group(it, keywords, movein) for it in raw], by_article, low_max)
                if targets:
                    picked = [dict(g, area=area_of(cx, g["excl_area"]), unit_id=next((by_article[n] for n in g["article_nos"] if n in by_article),
                                                                                     f"naver-{g['rep_article_no']}"))
                              for g in groups]
                    picked = [g for g in picked if g["area"]]
                    cands = designated_candidates(con, cx, picked, baseline)
                    results[cx["key"]] = {"cx": cx, "judged": picked, "first": False, "to_alert": [], "designated": cands, "mode_targets": True,
                                          "naver_groups": len(raw), "requests": fl.requests - r0, "seconds": round(time.time() - c0, 1)}
                    sent = [] if dry else send_designated(con, cx, cands, period_label, now, mode, min_level=min_level)
                    if not dry:
                        _log_run(con, now, cx["key"], "ok", mode, len(picked), results[cx["key"]]["requests"], results[cx["key"]]["seconds"],
                                 f"designated={len(cands)} sent={len(sent)}")
                    continue
                first = not state["initialized"].get(cx["key"]) and not units
                judged = judge(cx, groups, units, by_article, baseline, min_level)
                cands = designated_candidates(con, cx, judged, baseline)
                results[cx["key"]] = {"cx": cx, "judged": judged, "first": first, "to_alert": [j for j in judged if j["notify"]],
                                      "designated": cands, "naver_groups": len(raw),
                                      "requests": fl.requests - r0, "seconds": round(time.time() - c0, 1)}
                if dry:
                    results[cx["key"]]["to_alert"] = [j for j in judged if j["notify"]
                                                      and not already_designated(j, designated_records(con, cx["key"]))
                                                      and not any(j["unit_id"] == c["unit_id"] and j["price"] == c["price"] for c in cands)]
                    continue
                gone = save(con, cx, judged, now)
                sent = set(send_designated(con, cx, cands, period_label, now, mode, min_level=min_level))
                recs = designated_records(con, cx["key"])
                to_alert = [j for j in judged if j["notify"] and (j["unit_id"], j["price"]) not in sent and not already_designated(j, recs)]
                held = sum(1 for j in judged if j["notify"]) - len(to_alert)
                if held:
                    print(f"  {DESIGNATED_ICON} 로 알린 같은 가격 매물 {held}건은 🔴🟣 알림에서 뺌", flush=True)
                results[cx["key"]]["to_alert"] = to_alert
                if first:
                    if to_alert:
                        lines = [f"[부동산] {cx['name']} 매물 추적 시작 — 지금 조건에 맞는 매물 {len(to_alert)}건"]
                        for j in sorted(to_alert, key=lambda x: x["price"])[:15]:
                            avg, _ = basis_prices(j["barea"])
                            tags = ", ".join(x for x in (kind_label(j), "저층" if j["low"] else "") if x)
                            lines.append(f"{LEVEL_ICON[j['level']]} 전용 {j['area']['label']}㎡ {j.get('dong') or '?'}동 {floor_label(j)} "
                                         f"{eok(j['price'])} ({tags}, 평균가 대비 {_pct(j['price'], avg):+.1f}%) "
                                         f"{ARTICLE_LINK.format(j['rep_article_no'])}")
                        if any(j["check"] for j in to_alert):
                            lines.append(f"(확인 필요: {CHECK_NOTE})")
                        lines.append("최초 등록일은 묶음 기준. 이후에는 신규 등록·가격 인하 매물만 1건씩 알림")
                        print(f"  첫 회차 요약 알림 발송: {'성공' if tg_send(chr(10).join(lines)) else '실패'}", flush=True)
                    state["initialized"][cx["key"]] = now
                else:
                    for j in to_alert:
                        ok = tg_send(alert_text(cx, j["area"], j, j["level"], j["barea"], period_label, j["kind"], j["old_price"]))
                        print(f"  알림 발송 {j['unit_id']} {eok(j['price'])}: {'성공' if ok else '실패'}", flush=True)
                _log_run(con, now, cx["key"], "ok", mode, len(judged), results[cx["key"]]["requests"], results[cx["key"]]["seconds"],
                         f"first={first} alerts={len(to_alert)} designated={len(sent)} gone={gone}")
            total_requests = fl.requests
        gone_list = "; ".join(f"{n}: {m}" for n, m in skipped)
        label = "지정가 회차" if targets else "회차"
        if stop:
            if not dry:
                state["blocked_on"] = today
            fail_alert(f"차단 응답으로 {label} 중단 — {stop}" + (f" / 앞서 건너뛴 단지 {len(skipped)}곳 — {gone_list}" if skipped else ""), state, dry)
        elif skipped:
            fail_alert(f"단지 {len(skipped)}곳 건너뜀(나머지 {len(results)}곳은 수집함, {label}) — {gone_list}", state, dry)
    except BlockedError as e:
        print(f"수집 실패(차단): {e}", flush=True)
        if not dry:
            state["blocked_on"] = today
        fail_alert(str(e), state, dry)
        code = 1
    except CollectError as e:
        print(f"수집 실패: {e}", flush=True)
        fail_alert(str(e), state, dry)
        code = 1
    except Exception as e:
        print(f"수집 실패(예상 못 한 오류): {type(e).__name__}: {e}", flush=True)
        fail_alert(f"{type(e).__name__}: {str(e).splitlines()[0][:120] if str(e) else ''}", state, dry)
        code = 1
    finally:
        con.close()
    if not dry:
        _atomic_write_json(STATE_PATH, state)
        if not targets:
            prev = _read_json(LISTINGS_SUMMARY_PATH, {"complexes": {}})
            for key, r in results.items():
                prev["complexes"][key] = {"name": r["cx"]["name"], "collected_at": now, "areas": area_summary(r["judged"], r["cx"])}
            prev["updated_at"] = now
            _atomic_write_json(LISTINGS_SUMMARY_PATH, prev)
    print(f"{'지정가 ' if targets else ''}회차 끝: 단지 {len(results)}개, front-api 포함 요청 {total_requests}회, {time.time() - t0:.1f}초, 종료 코드 {code}")
    return code, results, period_label


def print_results(results, period_label):
    for key, r in results.items():
        cx = r["cx"]
        j_all = r["judged"]
        if r.get("mode_targets"):
            print(f"\n■ {cx['name']} 지정가 평형만 — 네이버 묶음 {r['naver_groups']}개 → 집 {len(j_all)}개 · 요청 {r['requests']}회 · {r['seconds']}초")
            for g in sorted(j_all, key=lambda x: x["price"])[:5]:
                amt = designated_amount(g["area"])
                print(f"    전용 {g['area']['label']}㎡ 최저권 {eok(g['price'])} | 지정가 {eok(amt)} | {g.get('dong') or '?'}동 {g['floor_text']}"
                      f"{' | 지정가 이하' if amt and g['price'] <= amt else ''}")
            dz = r.get("designated") or []
            print(f"\n  {DESIGNATED_ICON} 지정가 알림이 갔을 매물 {len(dz)}건")
            for g in dz:
                print("   ---\n   " + designated_text(cx, g, period_label).replace("\n", "\n   "))
            continue
        print(f"\n■ {cx['name']} ({cx['naver_complex_no']}) 네이버 묶음 {r['naver_groups']}개 → 집 {len(j_all)}개 · 요청 {r['requests']}회 · {r['seconds']}초"
              f"{' · 첫 회차(저장만, 요약 1건 발송 예정)' if r['first'] else ''}")
        summ = area_summary(j_all, cx)
        for a in cx.get("areas", []):
            s = summ[str(a["label"])]
            barea = _baseline_area(_read_json(BASELINE_PATH, None), cx["key"], a["label"])
            avg, mx = basis_prices(barea)
            t = (barea or {}).get("target") or {}
            print(f"\n  ▶ 전용 {a['label']}㎡: 세 낀 {s['count_tenant']}건 최저 {eok(s['min_tenant']) or '-'} / 일반 {s['count_normal']}건 "
                  f"최저 {eok(s['min_normal']) or '-'} / 전체 최저 {eok(s['min_all']) or '-'}")
            if t.get("amount"):
                marks = ", ".join(f"{LEVEL_ICON[lv]} ≤ {eok(t['discounts'][str(LEVEL_PCT[lv])])}" for lv in (1, 2, 3)
                                  if (t.get("discounts") or {}).get(str(LEVEL_PCT[lv])) is not None)
                print(f"    기준: {period_label} 고점 평균가 {eok(avg)} ({marks}) · 최고가 {eok(mx)}")
            else:
                print("    기준 없음 — 등급을 매기지 않음")
            for j in sorted([x for x in j_all if x["area"] and x["area"]["label"] == a["label"]], key=lambda x: x["price"]):
                mark = LEVEL_ICON.get(j["level"], "  ")
                rng = f"~{eok(j['price_max'])}" if j["price_max"] != j["price"] else ""
                print(f"    {mark} {eok(j['price'])}{rng} | {j.get('dong') or '?'}동 {j['floor_text']} | 전용 {j['excl_area']} | "
                      f"{kind_label(j)}{'(' + ','.join(j['tenant_terms'] + j['movein_terms']) + ')' if j['tenant_terms'] else ''}{' | 저층' if j['low'] else ''} | {j.get('direction') or '-'} | "
                      f"중개 {j['realtor_count']}곳{'(묶음 ' + str(j['naver_groups']) + '개 합침)' if j['naver_groups'] > 1 else ''} | 최초 등록 {j['exposure_date']} | 평균가 대비 {_pct(j['price'], avg) if avg else '-'}%"
                      f"{' | 필터 제외' if not j['passes_filters'] else ''} | {ARTICLE_LINK.format(j['rep_article_no'])}")
        other = [x for x in j_all if not x["area"]]
        if other:
            print(f"\n  (설정 평형 밖 묶음 {len(other)}개: 전용 " + ", ".join(sorted({str(x['excl_area']) for x in other})) + ")")
        dz = r.get("designated") or []
        print(f"\n  {DESIGNATED_ICON} 지정가 알림이 갔을 매물 {len(dz)}건")
        for g in dz:
            print("   ---\n   " + designated_text(cx, g, period_label).replace("\n", "\n   "))
        alerts = r["to_alert"]
        print(f"\n  알림이 갔을 매물 {len(alerts)}건" + (" (첫 회차라 요약 1건으로 묶어 보냄)" if r["first"] and alerts else ""))
        for j in alerts:
            print("   ---\n   " + alert_text(cx, j["area"], j, j["level"], j["barea"], period_label, j["kind"], j["old_price"]).replace("\n", "\n   "))


def test_alert():
    cfg = load_config()
    cx = next((c for c in cfg.get("complexes", []) if c.get("naver_complex_no")), None)
    if not cx:
        print("시험할 단지 없음")
        return 1
    period_label = (cfg.get("baselines", {}).get("period") or {}).get("label", "기준 기간")
    baseline = _read_json(BASELINE_PATH, None)
    area = cx["areas"][0]
    barea = _baseline_area(baseline, cx["key"], area["label"])
    t = (barea or {}).get("target") or {}
    price = (t.get("discounts") or {}).get("10") or 200000
    con = connect()
    try:
        row = con.execute("SELECT rep_article_no, dong, floor_text, floor, exposure_date FROM listings WHERE complex_key=? AND area_label=? "
                          "AND active=1 ORDER BY price LIMIT 1", (cx["key"], str(area["label"]))).fetchone()
    finally:
        con.close()
    g = {"rep_article_no": row[0] if row else None, "dong": row[1] if row else None, "floor_text": row[2] if row else "",
         "floor": row[3] if row else None, "exposure_date": row[4] if row else None, "price": price, "tenant": True,
         "check": True, "low": bool(row and row[3] is not None and row[3] <= int(cfg.get("low_floor_max", 3)))}
    text = alert_text(cx, area, g, grade(price, barea)[0] or 1, barea, period_label, "new", test=True)
    print(text)
    ok = tg_send(text)
    print("발송:", "성공" if ok else "실패")
    return 0 if ok else 1


def test_designated():
    """실제 매물 하나로 🚨 양식을 만들어 '[테스트]'를 붙여 1건 보낸다. 알림 이력(designated_alerts)에는 남기지 않는다."""
    cfg = load_config()
    period_label = (cfg.get("baselines", {}).get("period") or {}).get("label", "기준 기간")
    baseline = _read_json(BASELINE_PATH, None)
    pick = next(((c, a) for c in cfg.get("complexes", []) for a in c.get("areas", []) if designated_amount(a)), None)
    if not pick:
        c = next((c for c in cfg.get("complexes", []) if c.get("areas")), None)
        if not c:
            print("시험할 단지 없음")
            return 1
        pick = (c, c["areas"][-1])
    cx, area = pick
    con = connect()
    try:
        row = con.execute("SELECT rep_article_no, article_nos, dong, floor_text, floor, direction, price, tenant, tenant_check, low_floor, exposure_date "
                          "FROM listings WHERE complex_key=? AND area_label=? AND active=1 ORDER BY price LIMIT 1",
                          (cx["key"], str(area["label"]))).fetchone()
    finally:
        con.close()
    if not row:
        print("시험에 쓸 매물 없음")
        return 1
    g = {"rep_article_no": row[0], "article_nos": json.loads(row[1]), "dong": row[2], "floor_text": row[3] or "", "floor": row[4],
         "direction": row[5], "price": row[6], "tenant": bool(row[7]), "check": bool(row[8]), "low": bool(row[9]), "exposure_date": row[10],
         "area": area, "designated": designated_amount(area) or row[6], "d_reason": "new", "d_last": None,
         "barea": _baseline_area(baseline, cx["key"], area["label"])}
    text = designated_text(cx, g, period_label, test=True)
    print(text)
    ok = tg_send(text)
    print("발송:", "성공" if ok else "실패")
    return 0 if ok else 1


def _lock(wait):
    import fcntl
    os.makedirs(CACHE_DIR, exist_ok=True)
    f = open(LOCK_PATH, "w")
    end = time.time() + max(0, wait)
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except OSError:
            if time.time() >= end:
                f.close()
                return None
            time.sleep(5)


def main():
    p = argparse.ArgumentParser(description="네이버 부동산 매매 매물 수집·판정·알림 (.venv-realestate 파이썬으로 실행)")
    p.add_argument("--once", action="store_true")
    p.add_argument("--dry-run", dest="dry_run", action="store_true")
    p.add_argument("--test-alert", dest="test_alert", action="store_true")
    p.add_argument("--complex-info", dest="complex_info", default=None)
    p.add_argument("--only", default=None)
    p.add_argument("--targets", action="store_true")
    p.add_argument("--wait-lock", dest="wait_lock", type=int, default=0)
    p.add_argument("--test-designated", dest="test_designated", action="store_true")
    a = p.parse_args()
    if a.complex_info:
        if not re.fullmatch(r"\d{1,12}", a.complex_info):
            print(json.dumps({"ok": False, "error": "단지 번호는 숫자"}, ensure_ascii=False))
            return 2
        try:
            with FinLand() as fl:
                info = fl.complex_info(a.complex_info)
            print(json.dumps({"ok": True, **info}, ensure_ascii=False))
            return 0
        except CollectError as e:
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
            return 1
    if a.test_alert:
        return test_alert()
    if a.test_designated:
        return test_designated()
    if a.once or a.dry_run:
        lock = None
        if a.targets and not a.dry_run and not any(designated_view(c) for c in load_config().get("complexes", [])):
            print("지정가가 있는 평형이 없음 — 네이버에 접속하지 않고 끝냄")
            return 0
        if a.once:
            lock = _lock(a.wait_lock)
            if lock is None:
                print(f"다른 매물 수집이 진행 중 — 이번 실행은 건너뜀{f'({a.wait_lock}초 기다림)' if a.wait_lock else ''}")
                return 4
        code, results, period_label = run(dry=a.dry_run, only=a.only, targets=a.targets)
        if a.dry_run:
            print_results(results, period_label)
        return code
    p.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
