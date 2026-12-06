"""주간 복기: Yun 이 주말에 쓰는 글(지난주 복기 + 다음 주 대비)을 한 주 = 파일 1개로 저장하고, 다음 주에 예측을 채점한다.

저장: weekly_reviews/<week>.json (week = 그 주 월요일 YYYY-MM-DD, 공개 저장소이므로 .gitignore 대상). 같은 주는 덮어쓴다.
Cowork 대화 → MCP save_weekly_review / score_weekly_review. AI 호출 없음.
종목 메모: stocks 의 각 종목에 '[주간 복기 <week>] 생각' 메모 1건을 stock_notes.set_tagged_memo 로 유지한다(source 주간복기).
Drive 내보내기: <report_download_base>/주간복기/<week>.md. Drive 를 못 찾으면 원본 저장은 성공, 내보내기 실패만 알린다.
"""
import json
import os
import re
import threading
from datetime import date, datetime, timedelta

import stock_notes
import telegram_report
import watchlist as watchlist_store

_BD = os.path.dirname(os.path.abspath(__file__))
REVIEWS_DIR = os.path.join(_BD, "weekly_reviews")
EXPORT_SUBFOLDER = "주간복기"
MEMO_SOURCE = "주간복기"
WEEK_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

STANCES = [("bull", "강세"), ("neutral", "중립"), ("bear", "약세")]
CATEGORIES = [("macro", "매크로"), ("sector", "섹터"), ("stock", "종목"), ("flow", "수급"), ("etc", "기타")]
RESULTS = [("hit", "적중"), ("miss", "빗나감"), ("hold", "보류")]
STANCE_LABELS, CATEGORY_LABELS, RESULT_LABELS = dict(STANCES), dict(CATEGORIES), dict(RESULTS)
MAX_PREDICTIONS = 20
MAX_STOCKS = 30
_lock = threading.RLock()


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _enum(v, pairs, field, default=None):
    s = (v or "").strip() if isinstance(v, str) else ("" if v is None else None)
    if s is None:
        raise ValueError(f"{field} 는 문자열")
    if not s and default:
        return default
    ko = {label: key for key, label in pairs}
    s = ko.get(s, s.lower())
    if s not in dict(pairs):
        raise ValueError(f"{field} 는 {'|'.join(k for k, _ in pairs)} 중 하나 (한글 {'|'.join(l for _, l in pairs)} 허용)")
    return s


def _date(v, field, required=False):
    s = _str(v, field, 10, required=required)
    if not s:
        return ""
    if not WEEK_RE.match(s):
        raise ValueError(f"{field} 는 YYYY-MM-DD")
    try:
        date.fromisoformat(s)
    except ValueError:
        raise ValueError(f"{field} 는 YYYY-MM-DD")
    return s


def week_of(v):
    """YYYY-MM-DD → 그 날짜가 속한 주의 월요일(YYYY-MM-DD). 형식 오류는 ValueError"""
    d = date.fromisoformat(_date(v, "week", required=True))
    return (d - timedelta(days=d.weekday())).isoformat()


def period_of(week):
    d = date.fromisoformat(week)
    return {"start": week, "end": (d + timedelta(days=4)).isoformat()}


def _path(week):
    return os.path.join(REVIEWS_DIR, f"{week}.json")


def _str(v, field, limit, required=False):
    if v is None:
        v = ""
    if not isinstance(v, str):
        raise ValueError(f"{field} 는 문자열")
    v = v.replace("\r\n", "\n").strip()
    if required and not v:
        raise ValueError(f"{field} 필수")
    if len(v) > limit:
        raise ValueError(f"{field} 는 {limit}자 이하")
    return v


def _validate(payload):
    if not isinstance(payload, dict):
        raise ValueError("본문은 JSON 객체")
    week = week_of(payload.get("week"))
    written_on = _date(payload.get("written_on"), "written_on")
    one_line = _str(payload.get("one_line"), "one_line", 500, required=True)
    stance = _enum(payload.get("stance"), STANCES, "stance")
    review_md = _str(payload.get("review_md"), "review_md", 5000)
    plan_md = _str(payload.get("plan_md"), "plan_md", 5000)
    preds = payload.get("predictions") or []
    if not isinstance(preds, list) or len(preds) > MAX_PREDICTIONS:
        raise ValueError(f"predictions 는 {MAX_PREDICTIONS}행 이하 목록")
    predictions = []
    for i, p in enumerate(preds):
        if not isinstance(p, dict):
            raise ValueError(f"predictions[{i}] 는 객체")
        predictions.append({"id": f"p{i + 1}",
                            "text": _str(p.get("text"), f"predictions[{i}].text", 300, required=True),
                            "category": _enum(p.get("category"), CATEGORIES, f"predictions[{i}].category", default="etc"),
                            "due": _date(p.get("due"), f"predictions[{i}].due")})
    rows = payload.get("stocks") or []
    if not isinstance(rows, list) or len(rows) > MAX_STOCKS:
        raise ValueError(f"stocks 는 {MAX_STOCKS}행 이하 목록")
    stocks, seen = [], set()
    for i, s in enumerate(rows):
        if not isinstance(s, dict):
            raise ValueError(f"stocks[{i}] 는 객체")
        market = _str(s.get("market"), f"stocks[{i}].market", 2, required=True).upper()
        if market not in watchlist_store.MARKETS:
            raise ValueError(f"stocks[{i}].market 은 KR 또는 US")
        code = watchlist_store.normalize_code(market, _str(s.get("code"), f"stocks[{i}].code", 20, required=True))
        if not code:
            raise ValueError(f"stocks[{i}].code 형식 오류")
        if (market, code) in seen:
            raise ValueError(f"stocks[{i}] 종목 중복 ({market} {code})")
        seen.add((market, code))
        stocks.append({"market": market, "code": code,
                       "name": _str(s.get("name"), f"stocks[{i}].name", 100, required=True),
                       "comment": _str(s.get("comment"), f"stocks[{i}].comment", 300, required=True)})
    full_md = _str(payload.get("full_md"), "full_md", 80000, required=True)
    return {"week": week, "period": period_of(week), "written_on": written_on, "one_line": one_line, "stance": stance,
            "review_md": review_md, "plan_md": plan_md, "predictions": predictions, "stocks": stocks, "full_md": full_md}


def _read(week):
    try:
        with open(_path(week), "r", encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    d.setdefault("scores", {})
    d.setdefault("predictions", [])
    d.setdefault("stocks", [])
    return d


def _tag(week):
    return f"[주간 복기 {week}]"


def _sync_memos(week, stocks, old_stocks):
    """이번 stocks 메모 맞추기 + 빠진 종목 메모 지우기. 예외를 밖으로 던지지 않는다."""
    tag = _tag(week)
    jobs = [(s["market"], s["code"], f"{tag} {s['comment']}", s.get("name") or "") for s in stocks]
    now_keys = {(s["market"], s["code"]) for s in stocks}
    jobs += [(s["market"], s["code"], "", "") for s in old_stocks if (s.get("market"), s.get("code")) not in now_keys]
    out = []
    for market, code, text, name in jobs:
        try:
            _, action, _ = stock_notes.set_tagged_memo(market, code, tag, text, MEMO_SOURCE, name)
            out.append({"market": market, "code": code, "action": action})
        except Exception as e:
            out.append({"market": market, "code": code, "error": f"{type(e).__name__}: {e}"})
    return out


def save(payload):
    """반환 (item, memo_results, export_result)"""
    v = _validate(payload)
    with _lock:
        old = _read(v["week"])
        now = _now()
        old_scores = (old or {}).get("scores") or {}
        old_text = {p.get("id"): p.get("text") for p in (old or {}).get("predictions") or []}
        scores = {p["id"]: old_scores[p["id"]] for p in v["predictions"]
                  if p["id"] in old_scores and old_text.get(p["id"]) == p["text"]}
        item = {**v, "scores": scores, "created_at": (old or {}).get("created_at") or now, "saved_at": now}
        if scores and (old or {}).get("scored_at"):
            item["scored_at"] = old["scored_at"]
        os.makedirs(REVIEWS_DIR, exist_ok=True)
        watchlist_store.atomic_write_json(_path(item["week"]), item)
        memos = _sync_memos(item["week"], item["stocks"], (old or {}).get("stocks") or [])
    return item, memos, export_item(item)


def score(week, rows):
    """rows = [{id, result, evidence}]. 반환 (item, export_result). 없는 주 LookupError, 잘못된 값 ValueError(아무것도 안 씀)"""
    week = week_of(week)
    if not isinstance(rows, list) or not rows:
        raise ValueError("scores 는 1행 이상 목록")
    with _lock:
        item = _read(week)
        if not item:
            raise LookupError(f"{week} 주 주간 복기가 없음")
        ids = {p.get("id") for p in item["predictions"]}
        now = _now()
        new = {}
        for i, r in enumerate(rows):
            if not isinstance(r, dict):
                raise ValueError(f"scores[{i}] 는 객체")
            pid = _str(r.get("id"), f"scores[{i}].id", 10, required=True)
            if pid not in ids:
                raise ValueError(f"scores[{i}].id {pid} 는 이 주 예측에 없음")
            new[pid] = {"result": _enum(r.get("result"), RESULTS, f"scores[{i}].result"),
                        "evidence": _str(r.get("evidence"), f"scores[{i}].evidence", 300), "scored_at": now}
        item["scores"].update(new)
        item["scored_at"] = now
        watchlist_store.atomic_write_json(_path(week), item)
    return item, export_item(item)


def get(week):
    try:
        week = week_of(week)
    except ValueError:
        return None
    return _read(week)


def delete(week):
    """반환 (removed, memo_results). 원본 파일 + 그 주 종목 메모 + Drive md 삭제"""
    try:
        week = week_of(week)
    except ValueError:
        return False, []
    with _lock:
        item = _read(week)
        try:
            os.remove(_path(week))
            removed = True
        except OSError:
            removed = False
        memos = _sync_memos(week, [], (item or {}).get("stocks") or [])
        d = _export_dir()
        if d:
            try:
                os.remove(os.path.join(d, f"{week}.md"))
            except OSError:
                pass
    return removed, memos


def all_items():
    out = []
    if not os.path.isdir(REVIEWS_DIR):
        return out
    for fn in os.listdir(REVIEWS_DIR):
        if fn.endswith(".json") and WEEK_RE.match(fn[:-5]):
            it = _read(fn[:-5])
            if it:
                out.append(it)
    out.sort(key=lambda i: i.get("week") or "", reverse=True)
    return out


def _tally(pairs):
    """pairs = [(prediction, score|None)] → counts"""
    c = {"hit": 0, "miss": 0, "hold": 0, "pending": 0}
    for _, s in pairs:
        r = (s or {}).get("result")
        c[r if r in RESULT_LABELS else "pending"] += 1
    c["total"] = len(pairs)
    c["hit_rate"] = round(c["hit"] / (c["hit"] + c["miss"]), 3) if c["hit"] + c["miss"] else None
    return c


def _pairs(item):
    sc = item.get("scores") or {}
    return [(p, sc.get(p.get("id"))) for p in item.get("predictions") or []]


def counts(item):
    return _tally(_pairs(item))


def stats(items=None):
    items = all_items() if items is None else items
    allp = [(it, p, s) for it in items for p, s in _pairs(it)]
    return {"weeks": len(items),
            "overall": _tally([(p, s) for _, p, s in allp]),
            "by_category": [{"key": k, "label": l, **_tally([(p, s) for _, p, s in allp if p.get("category") == k])} for k, l in CATEGORIES],
            "by_stance": [{"key": k, "label": l, **_tally([(p, s) for it, p, s in allp if it.get("stance") == k])} for k, l in STANCES]}


def overview():
    items = all_items()
    return {"latest": items[0] if items else None,
            "history": [{"week": i.get("week"), "period": i.get("period"), "one_line": i.get("one_line"), "stance": i.get("stance"),
                         "saved_at": i.get("saved_at"), "counts": counts(i)} for i in items],
            "stats": stats(items),
            "labels": {"stance": STANCE_LABELS, "category": CATEGORY_LABELS, "result": RESULT_LABELS}}


def _md(d):
    return f"{d[5:7]}/{d[8:10]}" if d else ""


def title(item):
    p = item.get("period") or period_of(item["week"])
    return f"주간 복기 {item['week']} 주 ({_md(p['start'])}~{_md(p['end'])})"


def _cell(s):
    return re.sub(r"\s*\n\s*", " ", (s or "").replace("|", "/")).strip()


def _count_line(c):
    rate = "-" if c["hit_rate"] is None else f"{c['hit_rate'] * 100:.1f}%"
    return f"적중 {c['hit']} · 빗나감 {c['miss']} · 보류 {c['hold']} · 미채점 {c['pending']} (적중률 {rate})"


def render_markdown(item):
    c = counts(item)
    lines = [f"# {title(item)}", "",
             f"- 시장 판단: {STANCE_LABELS.get(item.get('stance'), item.get('stance') or '-')}",
             f"- 작성일: {item.get('written_on') or (item.get('created_at') or '')[:10] or '-'}",
             f"- 채점: {_count_line(c)}", "",
             "## 한 줄 요약", "", item.get("one_line") or "(없음)", "",
             "## 지난주 복기", "", item.get("review_md") or "(없음)", "",
             "## 다음 주 대비", "", item.get("plan_md") or "(없음)", "",
             "## 다음 주 예측과 채점", ""]
    preds = item.get("predictions") or []
    if preds:
        lines += ["| 번호 | 분류 | 예측 | 결과 | 근거 |", "|---|---|---|---|---|"]
        for p, s in _pairs(item):
            res = RESULT_LABELS.get((s or {}).get("result"), "미채점")
            lines.append(f"| {p['id']} | {CATEGORY_LABELS.get(p.get('category'), '기타')} | {_cell(p.get('text'))}"
                         + (f" (기한 {p['due']})" if p.get("due") else "") + f" | {res} | {_cell((s or {}).get('evidence')) or '-'} |")
    else:
        lines.append("(없음)")
    lines += ["", "## 종목 언급", ""]
    stocks = item.get("stocks") or []
    if stocks:
        lines += ["| 종목 | 생각 |", "|---|---|"]
        lines += [f"| {_cell(s.get('name'))} ({s['code']}) | {_cell(s.get('comment'))} |" for s in stocks]
    else:
        lines.append("(없음)")
    lines += ["", "## 원문", "", item.get("full_md") or ""]
    return "\n".join(lines) + "\n"


def _export_dir():
    base = telegram_report.report_download_base()
    if not base:
        return None
    base = os.path.expanduser(base)
    return os.path.join(base, EXPORT_SUBFOLDER) if os.path.isdir(base) else None


def export_item(item):
    """반환 {"ok", "path", "bytes"} 또는 {"ok": False, "error"}"""
    d = _export_dir()
    if not d:
        return {"ok": False, "error": "Drive 를 찾지 못함 (원본은 저장됨)"}
    try:
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"{item['week']}.md")
        return {"ok": True, "path": path, "bytes": stock_notes._atomic_text(path, render_markdown(item))}
    except OSError as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e} (원본은 저장됨)"}
