"""미국 ISM PMI(제조업·서비스) 자동 수집 — PR Newswire 의 ISM 보도자료 목록에서.

출처: https://www.prnewswire.com/news/institute-for-supply-management/?page=N&pagesize=100
- 목록 링크 글자(날짜·제목·요약)에서 'Manufacturing PMI® at 55.4%; November 2026 …' 꼴 제목을 해석.
  Hospital PMI, 2020년 이전 'PMI® at …'(종류 없음), 일반 보도자료는 버린다.
- 발표문 본문의 최근 12개월 표('Month' 와 'Average for 12 months' 가 함께 있는 표)에서 월별 값.
- ISM 은 매년 1월 과거 값을 고치므로 표 값이 제목 값보다, 나중 발표문의 표가 먼저 발표문보다 우선.

저장: cache/indicators_history.json 의 ism_mfg_pmi / ism_svc_pmi (키 YYYY-MM).
상태: cache/ism_pmi_state.json — 종류별 마지막 처리 발표문 주소, 자동 수집 값, 누락 알림 기록.
자동 값은 상태 파일에도 두고 매 수집 때 history 에 다시 얹는다(수기 값보다 자동 값이 이기도록).

CLI:
  python3 ism_pmi.py --backfill   # 목록 1~3쪽 전체 발표(1회용)
  python3 ism_pmi.py --check      # 목록 1쪽 해석 결과만 출력(저장 안 함)
"""

import os
import re
import sys
import json
import time
import argparse
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "cache")
HISTORY_PATH = os.path.join(CACHE_DIR, "indicators_history.json")
STATE_PATH = os.path.join(CACHE_DIR, "ism_pmi_state.json")

LIST_URL = "https://www.prnewswire.com/news/institute-for-supply-management/?page={page}&pagesize=100"
BACKFILL_PAGES = 3
TIMEOUT = 30
PAUSE_SEC = 2
VALUE_MIN, VALUE_MAX = 20.0, 80.0
ALERT_DAY = 10
KST = timezone(timedelta(hours=9))

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}
try:
    sys.path.insert(0, BASE_DIR)
    from link_reader import HEADERS as _LR_HEADERS
    HEADERS = dict(_LR_HEADERS)
except Exception:
    pass

KINDS = {
    "manufacturing": {"id": "ism_mfg_pmi", "label": "제조업", "word": "Manufacturing"},
    "services": {"id": "ism_svc_pmi", "label": "서비스", "word": "Services"},
}
WORD_KIND = {v["word"]: k for k, v in KINDS.items()}

MONTHS = {m: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"], 1)}
MON3 = {m[:3]: i for m, i in MONTHS.items()}

_REG = r"(?:®|\(R\))?"
TITLE_RE = re.compile(
    r"(?:^|\bET\s+)(Manufacturing|Services) PMI" + _REG + r" at (\d{1,2}(?:\.\d+)?)%[;,]?\s*"
    r"(" + "|".join(MONTHS) + r") (\d{4})\b"
)
PAIR_RE = re.compile(r"\b(" + "|".join(MON3) + r")[a-z]*\.? (\d{4})\s+(\d{1,2}(?:\.\d+)?)(?![\d.])")


class Blocked(Exception):
    """403·429 — 즉시 멈춤(재시도·우회 없음)."""


def log(msg):
    print(f"[ism_pmi] {msg}", flush=True)


def valid(v, where=""):
    """20 이상 80 이하만 받아들인다. 벗어나면 로그를 남기고 None."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        log(f"값 무시 {where}: 숫자 아님 {v!r}")
        return None
    if not (VALUE_MIN <= f <= VALUE_MAX):
        log(f"값 무시 {where}: 범위({VALUE_MIN:g}~{VALUE_MAX:g}) 밖 {f:g}")
        return None
    return f


def parse_title(text):
    """목록 링크 글자 → {kind, value, month} 또는 None(제외 대상)."""
    t = " ".join((text or "").split())
    m = TITLE_RE.search(t)
    if not m:
        return None
    kind = WORD_KIND[m.group(1)]
    month = f"{int(m.group(4)):04d}-{MONTHS[m.group(3)]:02d}"
    v = valid(m.group(2), f"{kind} {month} 제목")
    if v is None:
        return None
    return {"kind": kind, "value": v, "month": month, "title": t}


def parse_list(html, base="https://www.prnewswire.com/"):
    """목록 HTML → 발표 목록(쪽 순서 그대로, 주소 중복 제거)."""
    soup = BeautifulSoup(html, "html.parser")
    out, seen = [], set()
    for a in soup.select('a[href*="/news-releases/"]'):
        item = parse_title(a.get_text(" "))
        if not item:
            continue
        url = urljoin(base, a.get("href", "")).split("?")[0]
        if url in seen:
            continue
        seen.add(url)
        item["url"] = url
        out.append(item)
    return out


def parse_release(html):
    """발표문 HTML → 12개월 표 {YYYY-MM: 값}. 표가 없으면 {}."""
    soup = BeautifulSoup(html, "html.parser")
    for tb in soup.find_all("table"):
        tx = " ".join(tb.get_text(" ").split())
        if "Month" not in tx or "Average for 12 months" not in tx:
            continue
        data = {}
        for mon, yr, val in PAIR_RE.findall(tx):
            key = f"{int(yr):04d}-{MON3[mon]:02d}"
            v = valid(val, f"표 {key}")
            if v is not None:
                data[key] = v
        if data:
            return data
    return {}


def fetch(url, session=None):
    """GET → 글자(UTF-8). 403·429 는 Blocked, 그 밖 실패는 None."""
    s = session or requests
    try:
        r = s.get(url, headers=HEADERS, timeout=TIMEOUT)
    except requests.RequestException as e:
        log(f"접속 실패 {type(e).__name__}: {url}")
        return None
    if r.status_code in (403, 429):
        raise Blocked(f"HTTP {r.status_code}: {url}")
    if r.status_code != 200:
        log(f"HTTP {r.status_code}: {url}")
        return None
    return r.content.decode("utf-8", "replace")


def _load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"{os.path.basename(path)} 로드 실패, 빈 상태로 시작: {type(e).__name__}: {e}")
        return default


def _save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def load_state(path=None):
    st = _load_json(path or STATE_PATH, {})
    st.setdefault("last_url", {})
    st.setdefault("values", {})
    st.setdefault("alerts", {})
    return st


def save_state(st, path=None):
    _save_json(path or STATE_PATH, st)


def latest_by_kind(items):
    """종류별 가장 최근 대상 월의 발표(같은 월이면 목록에서 먼저 나온 것)."""
    best = {}
    for it in items:
        cur = best.get(it["kind"])
        if cur is None or it["month"] > cur["month"]:
            best[it["kind"]] = it
    return best


def merge_releases(items, tables):
    """제목 값 위에 발표문 표 값을 오래된 발표부터 덮어쓴다(최신 발표 표가 최종).
    items: parse_list 결과, tables: {url: {YYYY-MM: 값}} → {kind: {YYYY-MM: 값}}."""
    out = {}
    for it in sorted(items, key=lambda x: x["month"]):
        out.setdefault(it["kind"], {})[it["month"]] = it["value"]
    for it in sorted(items, key=lambda x: x["month"]):
        tb = tables.get(it["url"])
        if tb:
            out[it["kind"]].update(tb)
    return out


def apply_values(hist, st, kinds=None):
    """상태 파일의 자동 값을 history 에 얹는다(수기 값보다 우선)."""
    for kind in kinds or KINDS:
        vals = st["values"].get(kind) or {}
        if vals:
            hist.setdefault(KINDS[kind]["id"], {}).update(vals)


def _prev_month(now):
    y, m = now.year, now.month - 1
    if m == 0:
        y, m = y - 1, 12
    return f"{y:04d}-{m:02d}"


def missing_alerts(hist, st, now=None, kinds=None):
    """한국 시간 매월 10일 이후 최신 월이 전월보다 이전인 종류 → [(kind, last_month)].
    같은 종류·같은 달에는 한 번만(st['alerts'] 에 기록)."""
    now = now or datetime.now(KST)
    if now.day < ALERT_DAY:
        return []
    this_month = f"{now.year:04d}-{now.month:02d}"
    prev = _prev_month(now)
    out = []
    for kind in kinds or KINDS:
        s = hist.get(KINDS[kind]["id"]) or {}
        months = [k for k in s if re.fullmatch(r"\d{4}-\d{2}", k)]
        last = max(months) if months else None
        if last is not None and last >= prev:
            continue
        if st["alerts"].get(kind) == this_month:
            continue
        st["alerts"][kind] = this_month
        out.append((kind, last))
    return out


def alert_text(kind, last):
    label = KINDS[kind]["label"]
    return (f"[주요 지표] 미국 ISM {label} PMI 자동 수집 누락\n"
            f"마지막 월: {last or '없음'}\n"
            f"대시보드 주요 지표 탭의 연필 버튼으로 직접 입력 가능")


def notify_telegram(text):
    """기존 일반 알림 경로(TELEGRAM_TOKEN_GENERAL + dart_monitor_config.json general). 실패는 로그만."""
    try:
        try:
            from dotenv import load_dotenv
            load_dotenv(os.path.join(BASE_DIR, ".env"))
        except Exception:
            pass
        token = os.environ.get("TELEGRAM_TOKEN_GENERAL")
        if not token:
            log("텔레그램 토큰 없음 — 알림 건너뜀")
            return False
        with open(os.path.join(BASE_DIR, "dart_monitor_config.json"), "r", encoding="utf-8") as f:
            chat_id = (json.load(f).get("telegram_chat_ids") or {}).get("general")
        if not chat_id:
            log("일반 알림 chat 없음 — 알림 건너뜀")
            return False
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
                          timeout=10)
        if r.status_code != 200:
            log(f"텔레그램 알림 실패(무시): HTTP {r.status_code}")
            return False
        return True
    except Exception as e:
        log(f"텔레그램 알림 실패(무시): {type(e).__name__}")
        return False


def _auto_kinds(indicators):
    if indicators is None:
        return list(KINDS)
    out = []
    for ind in indicators:
        sp = ind.get("source_params") or {}
        if sp.get("auto") == "ism_prnewswire" and sp.get("kind") in KINDS:
            out.append(sp["kind"])
    return out


def collect(hist, indicators=None, now=None, fetcher=None, state_path=None, notifier=None):
    """증분 수집(indicators_tracker.run 에서 호출). 목록 1쪽만 받고, 종류별 최신 발표문 주소가
    마지막 처리 주소와 같으면 발표문은 받지 않는다. 예외를 밖으로 내보내지 않는다."""
    kinds = _auto_kinds(indicators)
    if not kinds:
        return {}
    fetcher = fetcher or fetch
    notifier = notifier or notify_telegram
    st = load_state(state_path)
    result = {}
    try:
        html = fetcher(LIST_URL.format(page=1))
        items = parse_list(html) if html else []
        if not items:
            log("목록 1쪽: 해석된 발표 없음 — 기존 값 유지")
        latest = latest_by_kind(items)
        for kind in kinds:
            it = latest.get(kind)
            if not it:
                continue
            if st["last_url"].get(kind) == it["url"]:
                log(f"{KINDS[kind]['label']}: 최신 발표 {it['month']} 이미 처리 — 발표문 요청 안 함")
                result[kind] = "same"
                continue
            vals = st["values"].setdefault(kind, {})
            body = fetcher(it["url"])
            table = parse_release(body) if body else {}
            data = dict(table)
            if it["month"] not in data:
                data[it["month"]] = it["value"]
            vals.update(data)
            if table:
                st["last_url"][kind] = it["url"]
                log(f"{KINDS[kind]['label']}: {it['month']} 발표 {it['value']:g}, 표 {len(table)}개월 반영")
            else:
                log(f"{KINDS[kind]['label']}: {it['month']} 발표문 표 없음/실패 — 제목 값 {it['value']:g}만 반영, 다음 수집 때 다시 시도")
            result[kind] = "updated"
    except Blocked as e:
        log(f"차단 응답으로 멈춤(재시도 안 함): {e}")
    except Exception as e:
        log(f"수집 실패(무시): {type(e).__name__}: {e}")
    try:
        apply_values(hist, st, kinds)
        for kind, last in missing_alerts(hist, st, now, kinds):
            log(f"{KINDS[kind]['label']}: 최신 월 {last} — 누락 알림")
            notifier(alert_text(kind, last))
        save_state(st, state_path)
    except Exception as e:
        log(f"상태 저장·알림 실패(무시): {type(e).__name__}: {e}")
    return result


def backfill(history_path=None, state_path=None, fetcher=None, pause=PAUSE_SEC):
    """목록 1~3쪽 전체 발표 → 제목 값, 그 위에 발표문 표 값을 오래된 발표부터."""
    fetcher = fetcher or fetch
    history_path = history_path or HISTORY_PATH
    items, tables, failed, blocked = [], {}, [], None
    seen = set()
    first = True
    try:
        for page in range(1, BACKFILL_PAGES + 1):
            if not first:
                time.sleep(pause)
            first = False
            html = fetcher(LIST_URL.format(page=page))
            got = parse_list(html) if html else []
            log(f"목록 {page}쪽: 발표 {len(got)}건")
            for it in got:
                if it["url"] not in seen:
                    seen.add(it["url"])
                    items.append(it)
        for it in sorted(items, key=lambda x: x["month"]):
            time.sleep(pause)
            body = fetcher(it["url"])
            tb = parse_release(body) if body else {}
            if tb:
                tables[it["url"]] = tb
            else:
                failed.append(it)
    except Blocked as e:
        blocked = str(e)
        log(f"차단 응답으로 멈춤 — 그때까지 받은 것만 저장: {e}")
    except Exception as e:
        log(f"백필 중단(무시): {type(e).__name__}: {e}")
    merged = merge_releases(items, tables)
    hist = _load_json(history_path, {})
    st = load_state(state_path)
    for kind, vals in merged.items():
        st["values"].setdefault(kind, {}).update(vals)
    for kind, it in latest_by_kind(items).items():
        if it["url"] in tables:
            st["last_url"][kind] = it["url"]
    apply_values(hist, st)
    if items:
        _save_json(history_path, hist)
        save_state(st, state_path)
    return {"items": items, "tables": len(tables), "failed": failed, "blocked": blocked, "merged": merged}


def _missing_months(keys):
    if not keys:
        return []
    ks = sorted(keys)
    y, m = map(int, ks[0].split("-"))
    out, have = [], set(ks)
    while f"{y:04d}-{m:02d}" <= ks[-1]:
        k = f"{y:04d}-{m:02d}"
        if k not in have:
            out.append(k)
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="ISM PMI 자동 수집")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--backfill", action="store_true", help="목록 1~3쪽 전체 발표 백필(1회용)")
    g.add_argument("--check", action="store_true", help="목록 1쪽 해석 결과만 출력(저장 안 함)")
    a = ap.parse_args(argv)
    if a.check:
        try:
            html = fetch(LIST_URL.format(page=1))
        except Blocked as e:
            log(f"차단 응답: {e}")
            return 3
        items = parse_list(html) if html else []
        for kind in KINDS:
            sub = [i for i in items if i["kind"] == kind]
            print(f"{KINDS[kind]['label']}: {len(sub)}건")
            for i in sub:
                print(f"  {i['month']}  {i['value']:>5g}  {i['url']}")
        return 0
    res = backfill()
    print(f"목록 발표 {len(res['items'])}건, 발표문 표 {res['tables']}건, 실패 {len(res['failed'])}건"
          + (f", 차단 멈춤: {res['blocked']}" if res["blocked"] else ""))
    for it in res["failed"]:
        print(f"  실패: {KINDS[it['kind']]['label']} {it['month']} {it['url']}")
    hist = _load_json(HISTORY_PATH, {})
    for kind, meta in KINDS.items():
        s = hist.get(meta["id"]) or {}
        ks = sorted(s)
        if ks:
            miss = _missing_months(ks)
            print(f"{meta['label']}({meta['id']}): {len(ks)}건 {ks[0]} ~ {ks[-1]}, 빠진 달: {', '.join(miss) or '없음'}")
        else:
            print(f"{meta['label']}({meta['id']}): 0건")
    return 3 if res["blocked"] else 0


if __name__ == "__main__":
    sys.exit(main())
