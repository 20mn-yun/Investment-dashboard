"""부동산 매물 추적 탭의 서버 쪽 로직(대시보드 app.py 에서 import).

playwright 는 import 하지 않는다. 네이버 단지 정보·매물 수집은 .venv-realestate 파이썬으로
realestate_listings.py 를 별도 프로세스로 부르고, 실거래 백필은 realestate_trades.py 를 별도 프로세스로 부른다.
"""
import json
import os
from decimal import Decimal, InvalidOperation
import re
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import date, datetime
from urllib.parse import parse_qs, unquote, urlparse

import requests

from watchlist import atomic_write_json

_BD = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(_BD, "realestate_config.json")
EXAMPLE_PATH = os.path.join(_BD, "realestate_config.example.json")
CACHE_DIR = os.path.join(_BD, "cache")
DB_PATH = os.path.join(CACHE_DIR, "realestate.db")
SUMMARY_PATH = os.path.join(CACHE_DIR, "realestate_summary.json")
LISTINGS_SUMMARY_PATH = os.path.join(CACHE_DIR, "realestate_listings_summary.json")
KB_SUMMARY_PATH = os.path.join(CACHE_DIR, "realestate_kb_summary.json")
MANUAL_RUNS_PATH = os.path.join(CACHE_DIR, "realestate_manual_runs.json")
LISTINGS_LOCK_PATH = os.path.join(CACHE_DIR, "realestate_listings.lock")
LOG_DIR = os.path.join(_BD, "logs")
VENV_PY = os.path.join(_BD, ".venv-realestate", "bin", "python")
LISTINGS_PY = os.path.join(_BD, "realestate_listings.py")
TRADES_PY = os.path.join(_BD, "realestate_trades.py")
KB_PY = os.path.join(_BD, "realestate_kb.py")
KB_LINK = "https://kbland.kr/c/{}"
ARTICLE_LINK = "https://fin.land.naver.com/articles/{}"
COMPLEX_LINK = "https://fin.land.naver.com/complexes/{}"
BACKFILL_FROM = "200601"
MANUAL_LIMIT = 3
PREVIEW_TTL = 3600
COMPLEX_INFO_TIMEOUT = 240

SEOUL_GU = {
    "11110": "종로구", "11140": "중구", "11170": "용산구", "11200": "성동구", "11215": "광진구",
    "11230": "동대문구", "11260": "중랑구", "11290": "성북구", "11305": "강북구", "11320": "도봉구",
    "11350": "노원구", "11380": "은평구", "11410": "서대문구", "11440": "마포구", "11470": "양천구",
    "11500": "강서구", "11530": "구로구", "11545": "금천구", "11560": "영등포구", "11590": "동작구",
    "11620": "관악구", "11650": "서초구", "11680": "강남구", "11710": "송파구", "11740": "강동구",
}
DEFAULT_AREA_LABELS = {"58", "59", "60", "83", "84", "85"}

_cfg_lock = threading.Lock()
_jobs_lock = threading.Lock()
_jobs = {}
_previews = {}


class TrackerError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def load_config():
    cfg = _read_json(CONFIG_PATH, None)
    if cfg is None:
        cfg = _read_json(EXAMPLE_PATH, {"complexes": []})
    cfg.setdefault("complexes", [])
    return cfg


def _save_config(cfg):
    atomic_write_json(CONFIG_PATH, cfg)


LZ_KEY = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+-$"


def lz_decompress_uri(s):
    s = (s or "").replace(" ", "+")
    try:
        vals = [LZ_KEY.index(c) for c in s]
    except ValueError:
        return None
    if not vals:
        return ""
    return _lz_decompress(len(vals), 32, lambda i: vals[i])


def _lz_decompress(length, reset, get):
    dictionary = {0: 0, 1: 1, 2: 2}
    enlarge, dict_size, num_bits = 4, 4, 3
    result = []
    data = {"val": get(0), "pos": reset, "index": 1}

    def bits(n):
        r, p, mx = 0, 1, 1 << n
        while p != mx:
            resb = data["val"] & data["pos"]
            data["pos"] >>= 1
            if data["pos"] == 0:
                data["pos"] = reset
                data["val"] = get(data["index"]) if data["index"] < length else 0
                data["index"] += 1
            r |= (1 if resb > 0 else 0) * p
            p <<= 1
        return r

    nxt = bits(2)
    if nxt == 0:
        c = chr(bits(8))
    elif nxt == 1:
        c = chr(bits(16))
    else:
        return ""
    dictionary[3] = c
    w = c
    result.append(c)
    while True:
        if data["index"] > length:
            return ""
        c = bits(num_bits)
        if c == 0:
            dictionary[dict_size] = chr(bits(8))
            dict_size += 1
            c = dict_size - 1
            enlarge -= 1
        elif c == 1:
            dictionary[dict_size] = chr(bits(16))
            dict_size += 1
            c = dict_size - 1
            enlarge -= 1
        elif c == 2:
            return "".join(result)
        if enlarge == 0:
            enlarge = 1 << num_bits
            num_bits += 1
        if c in dictionary:
            entry = dictionary[c]
        elif c == dict_size:
            entry = w + w[0]
        else:
            return None
        result.append(entry)
        dictionary[dict_size] = w + entry[0]
        dict_size += 1
        enlarge -= 1
        w = entry
        if enlarge == 0:
            enlarge = 1 << num_bits
            num_bits += 1


def _complex_no_from_finland(url):
    u = urlparse(url)
    if u.scheme != "https" or u.hostname != "fin.land.naver.com":
        raise TrackerError("fin.land.naver.com 주소가 아님")
    m = re.match(r"^/complexes/(\d{1,12})(?:/|$)", u.path)
    if m:
        return m.group(1)
    q = parse_qs(u.query)
    for k in ("complexNumber", "complexNo", "complexId"):
        if q.get(k) and re.fullmatch(r"\d{1,12}", q[k][0]):
            return q[k][0]
    for layer in q.get("layer", []):
        decoded = lz_decompress_uri(unquote(layer)) or lz_decompress_uri(layer)
        if not decoded:
            continue
        m = re.search(r'"complex(?:Id|Number|No)"\s*:\s*"?(\d{1,12})', decoded)
        if m:
            return m.group(1)
    raise TrackerError("주소에서 단지 번호를 찾지 못함(단지 상세 화면의 링크를 넣어 주세요)")


def parse_naver_link(url):
    url = (url or "").strip()
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise TrackerError("링크 형식이 아님")
    if u.hostname == "naver.me":
        try:
            r = requests.get("https://naver.me" + u.path, allow_redirects=False, timeout=10,
                             headers={"User-Agent": "Mozilla/5.0"})
        except requests.RequestException as e:
            raise TrackerError(f"줄임 링크 확인 실패: {type(e).__name__}", 502)
        loc = r.headers.get("Location", "")
        if r.status_code not in (301, 302, 303, 307, 308) or not loc:
            raise TrackerError(f"줄임 링크가 이동하지 않음(HTTP {r.status_code})")
        if urlparse(loc).hostname != "fin.land.naver.com":
            raise TrackerError("줄임 링크의 이동 주소가 네이버 부동산(fin.land.naver.com)이 아님")
        return _complex_no_from_finland(loc)
    return _complex_no_from_finland(url)


def run_complex_info(complex_no):
    if not os.path.exists(VENV_PY):
        raise TrackerError(".venv-realestate 가 없음(docs/RESTORE.md 의 가상환경 만들기 참고)", 500)
    try:
        p = subprocess.run([VENV_PY, LISTINGS_PY, "--complex-info", str(complex_no)], cwd=_BD,
                           capture_output=True, text=True, timeout=COMPLEX_INFO_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise TrackerError("네이버 단지 정보 확인 시간 초과", 504)
    lines = [ln for ln in (p.stdout or "").splitlines() if ln.strip().startswith("{")]
    if not lines:
        raise TrackerError(f"네이버 단지 정보 확인 실패(코드 {p.returncode})", 502)
    d = json.loads(lines[-1])
    if not d.get("ok"):
        raise TrackerError(f"네이버 단지 정보 확인 실패: {d.get('error')}", 502)
    return d


def area_options(pyeong_types):
    groups = {}
    for t in pyeong_types or []:
        ex = t.get("exclusive")
        if ex is None:
            continue
        label = str(int(float(ex)))
        g = groups.setdefault(label, {"label": label, "excl_min": float(label), "excl_max": float(label) + 1.0,
                                      "types": [], "households": 0})
        g["types"].append(f"{t.get('name')}({ex}㎡)")
        g["households"] += t.get("households") or 0
    out = sorted(groups.values(), key=lambda g: float(g["label"]))
    for g in out:
        g["name"] = f"전용 {g['label']}㎡"
        g["default"] = g["label"] in DEFAULT_AREA_LABELS
    return out


def _db():
    con = sqlite3.connect(DB_PATH, timeout=10)
    return con


def lawd_status(lawd):
    job = _job_state(f"backfill-{lawd}")
    if job and job["running"]:
        return {"status": "collecting", "note": "실거래 수집 중"}
    prog = os.path.join(CACHE_DIR, f"realestate_trades_progress_{lawd}.json")
    months, fetched = 0, None
    if os.path.exists(DB_PATH):
        con = _db()
        try:
            r = con.execute("SELECT COUNT(*), MAX(fetched_at) FROM trade_months WHERE lawd_cd=?", (lawd,)).fetchone()
            months, fetched = r[0], r[1]
        except sqlite3.Error:
            pass
        finally:
            con.close()
    if job and job.get("rc") not in (None, 0):
        return {"status": "failed", "note": f"실거래 수집 실패(코드 {job['rc']})", "months": months, "fetched_at": fetched}
    if os.path.exists(prog):
        return {"status": "interrupted", "note": "실거래 수집이 중간에 멈춤", "months": months, "fetched_at": fetched}
    if months == 0:
        return {"status": "no_data", "note": "실거래 없음(수집 필요)", "months": 0, "fetched_at": None}
    return {"status": "ok", "months": months, "fetched_at": fetched}


def molit_candidates(lawd, umd_cd):
    if not os.path.exists(DB_PATH):
        return []
    con = _db()
    try:
        rows = con.execute("SELECT apt_nm, umd_nm, jibun, build_year, COUNT(*), MIN(deal_date), MAX(deal_date) FROM apt_trades "
                           "WHERE lawd_cd=? AND umd_cd=? GROUP BY apt_nm ORDER BY apt_nm", (lawd, umd_cd)).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        con.close()
    return [{"apt_nm": r[0], "umd_nm": r[1], "jibun": r[2], "build_year": r[3], "trades": r[4], "first": r[5], "last": r[6]}
            for r in rows]


def _norm(s):
    return re.sub(r"\s+", "", s or "")


def auto_molit(cands, name):
    same = [c["apt_nm"] for c in cands if _norm(c["apt_nm"]) == _norm(name)]
    return same if len(same) == 1 else []


def preview(url):
    no = parse_naver_link(url)
    cfg = load_config()
    dup = any(str(c.get("naver_complex_no")) == no for c in cfg["complexes"])
    info = run_complex_info(no)
    addr = info.get("address") or {}
    legal = str(addr.get("legalDivisionNumber") or "")
    lawd, umd = legal[:5], legal[5:10]
    if lawd not in SEOUL_GU:
        raise TrackerError(f"서울 25개 구 밖의 단지는 추가할 수 없음(법정동코드 {legal or '없음'})")
    st = lawd_status(lawd)
    cands = molit_candidates(lawd, umd) if st["status"] == "ok" else []
    item = {
        "complex_no": no, "name": info.get("name"), "type": info.get("type"),
        "address": " ".join(x for x in (addr.get("city"), addr.get("division"), addr.get("sector"), addr.get("jibun")) if x),
        "road_address": addr.get("roadName"), "legal_code": legal, "lawd_cd": lawd, "umd_cd": umd, "gu_name": SEOUL_GU[lawd],
        "households": info.get("households"), "dong_count": info.get("dong_count"), "use_approval_date": info.get("use_approval_date"),
        "naver_url": COMPLEX_LINK.format(no), "areas": area_options(info.get("pyeong_types")),
        "molit": {"status": st["status"], "note": st.get("note"), "candidates": cands, "auto": auto_molit(cands, info.get("name"))},
        "duplicate": dup, "backfill_needed": st["status"] != "ok",
    }
    _previews[no] = (time.time(), item)
    return item


def _cached_preview(no):
    hit = _previews.get(str(no))
    if not hit or time.time() - hit[0] > PREVIEW_TTL:
        raise TrackerError("미리보기가 없거나 오래됨 — 링크 확인부터 다시 해 주세요")
    return hit[1]


def _clean_filters(f):
    f = f or {}
    mf = f.get("min_floor")
    if mf in ("", None):
        mf = None
    else:
        try:
            mf = int(mf)
        except (TypeError, ValueError):
            raise TrackerError("최저 층은 숫자")
        if not 1 <= mf <= 80:
            raise TrackerError("최저 층은 1~80")
    dongs = f.get("exclude_dongs") or []
    if isinstance(dongs, str):
        dongs = re.split(r"[\s,]+", dongs)
    dongs = [re.sub(r"동$", "", str(d).strip()) for d in dongs if str(d).strip()]
    if any(not re.fullmatch(r"[0-9A-Za-z가-힣-]{1,10}", d) for d in dongs):
        raise TrackerError("제외 동 형식이 올바르지 않음")
    return {"min_floor": mf, "exclude_dongs": sorted(set(dongs))}


def sorted_areas(areas):
    """단지 안의 평형을 전용면적 오름차순으로. 설정 순서와 상관없이 표·시트·MCP 순서를 맞춘다."""
    def k(a):
        try:
            return (float(a.get("excl_min")), float(a.get("excl_max") or 0), str(a.get("label")))
        except (TypeError, ValueError):
            return (float("inf"), 0.0, str(a.get("label")))
    return sorted(areas or [], key=k)


def _pick_areas(options, labels):
    labels = [str(x) for x in (labels or [])]
    by = {o["label"]: o for o in options}
    bad = [x for x in labels if x not in by]
    if bad:
        raise TrackerError(f"없는 평형: {', '.join(bad)}")
    if not labels:
        raise TrackerError("평형을 하나 이상 골라 주세요")
    return sorted_areas([{"label": by[x]["label"], "excl_min": by[x]["excl_min"], "excl_max": by[x]["excl_max"]} for x in dict.fromkeys(labels)])


def parse_designated(v):
    """지정가 입력(억, 소수 가능)을 숫자로. 빈 값은 None(지정가 없음). 잘못되면 TrackerError."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, bool):
        raise TrackerError("지정가는 억 단위 숫자")
    try:
        d = Decimal(str(v).strip().replace(",", "").removesuffix("억").strip())
    except InvalidOperation:
        raise TrackerError("지정가는 억 단위 숫자(예: 18.75)")
    if not d.is_finite() or d <= 0 or d >= 1000:
        raise TrackerError("지정가는 0보다 크고 1000억보다 작아야 함")
    if d.as_tuple().exponent < -4:
        raise TrackerError("지정가는 만원 단위까지(소수 넷째 자리까지)")
    return int(d) if d == d.to_integral_value() else float(d)


def _apply_designated(areas, old_areas, designated):
    """평형 목록에 지정가를 붙인다. designated 가 None 이면 기존 값을 그대로 옮긴다."""
    old = {str(a.get("label")): a.get("designated_eok") for a in old_areas or [] if a.get("designated_eok") is not None}
    labels = {str(a["label"]) for a in areas}
    if designated is not None:
        if not isinstance(designated, dict):
            raise TrackerError("지정가 형식이 올바르지 않음")
        bad = [str(k) for k in designated if str(k) not in labels]
        if bad:
            raise TrackerError(f"추적하지 않는 평형의 지정가: {', '.join(bad)}")
        for k, v in designated.items():
            old[str(k)] = parse_designated(v)
    for a in areas:
        a.pop("designated_eok", None)
        v = old.get(str(a["label"]))
        if v is not None:
            a["designated_eok"] = v
    return areas


def _pick_molit(lawd, umd, names):
    names = [str(n) for n in (names or []) if str(n).strip()]
    if not names:
        return []
    allowed = {c["apt_nm"] for c in molit_candidates(lawd, umd)}
    bad = [n for n in names if n not in allowed]
    if bad:
        raise TrackerError(f"국토부 단지명 후보에 없는 이름: {', '.join(bad)}")
    return sorted(set(names))


def add_complex(payload):
    payload = payload or {}
    no = str(payload.get("complex_no") or "")
    pv = _cached_preview(no)
    with _cfg_lock:
        cfg = load_config()
        if any(str(c.get("naver_complex_no")) == no for c in cfg["complexes"]):
            raise TrackerError("이미 추가된 단지", 409)
        cx = {
            "key": f"naver-{no}", "name": pv["name"], "naver_complex_no": no, "naver_url": pv["naver_url"],
            "lawd_cd": pv["lawd_cd"], "umd_cd": pv["umd_cd"],
            "molit_names": _pick_molit(pv["lawd_cd"], pv["umd_cd"], payload.get("molit_names")),
            "areas": _pick_areas(pv["areas"], payload.get("areas")),
            "area_options": [{k: o[k] for k in ("label", "excl_min", "excl_max", "types")} for o in pv["areas"]],
            "filters": _clean_filters(payload.get("filters")),
            "address": pv["address"],
            "added_at": datetime.now().isoformat(timespec="seconds"),
        }
        if payload.get("kb_complex_no"):
            import realestate_kb
            kb_no = realestate_kb.parse_kb_no(payload.get("kb_complex_no"))
            if not kb_no:
                raise TrackerError("KB 단지 번호는 숫자 또는 kbland.kr/c/번호 주소")
            cx["kb_complex_no"] = kb_no
        cfg["complexes"].append(cx)
        _save_config(cfg)
    st = lawd_status(cx["lawd_cd"])
    started = False
    if st["status"] in ("no_data", "interrupted", "failed"):
        started = start_backfill(cx["lawd_cd"])
    recompute_summary()
    kb_started = start_kb(cx["key"])
    return {"complex": cx, "backfill_started": started, "kb_started": kb_started, "trades_status": lawd_status(cx["lawd_cd"])}


def _find(cfg, key):
    for c in cfg["complexes"]:
        if c.get("key") == key:
            return c
    raise TrackerError("없는 단지", 404)


def update_complex(key, payload):
    payload = payload or {}
    with _cfg_lock:
        cfg = load_config()
        cx = _find(cfg, key)
        if "filters" in payload:
            cx["filters"] = _clean_filters(payload.get("filters"))
        old_areas = [dict(a) for a in cx.get("areas", [])]
        if "areas" in payload:
            opts = cx.get("area_options") or [dict(a, types=[]) for a in cx.get("areas", [])]
            cx["areas"] = _pick_areas(opts, payload.get("areas"))
        if "areas" in payload or "designated" in payload:
            cx["areas"] = _apply_designated(cx["areas"], old_areas, payload.get("designated"))
        if "molit_names" in payload:
            umd = cx.get("umd_cd")
            if not umd:
                raise TrackerError("이 단지는 법정동 코드가 없어 화면에서 단지명을 바꿀 수 없음(설정 파일에서 수정)")
            cx["molit_names"] = _pick_molit(cx["lawd_cd"], umd, payload.get("molit_names"))
        kb_new = False
        if "kb_complex_no" in payload:
            import realestate_kb
            no = realestate_kb.parse_kb_no(payload.get("kb_complex_no"))
            if no is None:
                raise TrackerError("KB 단지 번호는 숫자 또는 kbland.kr/c/번호 주소")
            kb_new = bool(no) and no != str(cx.get("kb_complex_no") or "")
            if no:
                cx["kb_complex_no"] = no
            else:
                cx.pop("kb_complex_no", None)
        _save_config(cfg)
    recompute_summary()
    kb_started = start_kb(key) if kb_new else False
    return {"complex": cx, "kb_started": kb_started}


def delete_complex(key):
    with _cfg_lock:
        cfg = load_config()
        cx = _find(cfg, key)
        cfg["complexes"] = [c for c in cfg["complexes"] if c.get("key") != key]
        _save_config(cfg)
    recompute_summary()
    return {"removed": cx.get("key")}


def recompute_summary():
    import realestate_trades
    return realestate_trades.write_summary()


def _job_state(name):
    with _jobs_lock:
        j = _jobs.get(name)
        if not j:
            return None
        return {"running": j["proc"].poll() is None if j.get("proc") else j.get("running", False), "rc": j.get("rc"),
                "started": j["started"], "finished": j.get("finished"), "log": j["log"]}


def _start_job(name, args, log_name, after=None):
    with _jobs_lock:
        j = _jobs.get(name)
        if j and j.get("proc") and j["proc"].poll() is None:
            return False
        os.makedirs(LOG_DIR, exist_ok=True)
        log = os.path.join(LOG_DIR, log_name)
        logf = open(log, "a", encoding="utf-8")
        logf.write(f"\n===== {datetime.now().isoformat(timespec='seconds')} {' '.join(os.path.basename(a) for a in args)}\n")
        logf.flush()
        proc = subprocess.Popen(args, cwd=_BD, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        _jobs[name] = {"proc": proc, "started": datetime.now().isoformat(timespec="seconds"), "log": os.path.relpath(log, _BD)}

    def wait():
        rc = proc.wait()
        logf.close()
        with _jobs_lock:
            _jobs[name]["rc"] = rc
            _jobs[name]["finished"] = datetime.now().isoformat(timespec="seconds")
        if after:
            try:
                after(rc)
            except Exception as e:
                with open(log, "a", encoding="utf-8") as f:
                    f.write(f"후처리 실패: {type(e).__name__}: {e}\n")

    threading.Thread(target=wait, daemon=True).start()
    return True


def _after_backfill(lawd):
    def after(rc):
        if rc != 0:
            return
        with _cfg_lock:
            cfg = load_config()
            changed = False
            for c in cfg["complexes"]:
                if c.get("lawd_cd") == lawd and not c.get("molit_names") and c.get("umd_cd"):
                    auto = auto_molit(molit_candidates(lawd, c["umd_cd"]), c.get("name"))
                    if auto:
                        c["molit_names"] = auto
                        changed = True
            if changed:
                _save_config(cfg)
        recompute_summary()
    return after


def start_backfill(lawd):
    if lawd not in SEOUL_GU:
        raise TrackerError("서울 25개 구가 아님")
    return _start_job(f"backfill-{lawd}", [sys.executable, TRADES_PY, "--backfill", f"--from={BACKFILL_FROM}", f"--lawd={lawd}"],
                      f"realestate_backfill_{lawd}.log", _after_backfill(lawd))


def backfill_for(key):
    cx = _find(load_config(), key)
    st = lawd_status(cx["lawd_cd"])
    if st["status"] == "collecting":
        return {"started": False, "trades_status": st}
    if st["status"] == "ok":
        raise TrackerError("이미 실거래가 있음(매일 갱신으로 이어짐)", 409)
    return {"started": start_backfill(cx["lawd_cd"]), "trades_status": lawd_status(cx["lawd_cd"])}


def start_kb(key):
    return _start_job(f"kb-{key}", [sys.executable, KB_PY, "--once", "--only", key], "realestate_kb_manual.log")


def listings_busy():
    """매물 수집 잠금(예약 회차·지정가 회차·지금 수집 공통)을 누가 잡고 있는가."""
    import fcntl
    if not os.path.exists(LISTINGS_LOCK_PATH):
        return False
    try:
        f = open(LISTINGS_LOCK_PATH, "a")
    except OSError:
        return False
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(f, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        f.close()


def manual_runs():
    d = _read_json(MANUAL_RUNS_PATH, {})
    used = d.get("count", 0) if d.get("date") == date.today().isoformat() else 0
    job = _job_state("listings-manual")
    running = bool(job and job["running"])
    return {"used": used, "limit": MANUAL_LIMIT, "left": max(0, MANUAL_LIMIT - used),
            "running": running, "busy": running or listings_busy(), "last": job}


def collect_now(key):
    cx = _find(load_config(), key)
    if not os.path.exists(VENV_PY):
        raise TrackerError(".venv-realestate 가 없음", 500)
    m = manual_runs()
    if m["running"]:
        raise TrackerError("지금 수집이 이미 진행 중", 409)
    if m["busy"]:
        raise TrackerError("예약된 매물 수집이 진행 중 — 끝난 뒤 다시 눌러 주세요(횟수는 쓰지 않음)", 409)
    if m["left"] <= 0:
        raise TrackerError(f"오늘 수동 수집 {MANUAL_LIMIT}회를 다 썼음(매일 오후 6시에 자동 수집)", 429)
    started = _start_job("listings-manual", [VENV_PY, LISTINGS_PY, "--once", "--only", str(cx["naver_complex_no"])],
                         "realestate_listings_manual.log")
    if started:
        os.makedirs(CACHE_DIR, exist_ok=True)
        atomic_write_json(MANUAL_RUNS_PATH, {"date": date.today().isoformat(), "count": m["used"] + 1})
    return {"started": started, "manual": manual_runs()}


def _floor_kind(text):
    m = re.match(r"\s*(-?\d+|[저중고])\s*/\s*(\d+)", text or "")
    if not m:
        return None, None
    v = m.group(1)
    return (None, v) if v in "저중고" else (int(v), None)


def _passes(filters, it):
    f = filters or {}
    if f.get("exclude_dongs") and str(it.get("dong") or "") in {str(d) for d in f["exclude_dongs"]}:
        return False
    if f.get("min_floor") is not None and it.get("floor") is not None and it["floor"] < int(f["min_floor"]):
        return False
    return True


def _level(price, target):
    if not target or target.get("status") == "none" or not target.get("amount"):
        return None
    d = target.get("discounts") or {}
    for lvl, pct in ((3, "20"), (2, "15"), (1, "10")):
        if d.get(pct) is not None and price <= d[pct]:
            return lvl
    return 0


def _addr_dong(address):
    for w in str(address or "").split():
        if re.fullmatch(r"\S+(동|가)", w) and not w.endswith("구"):
            return w
    return ""


def _order_match(rule, cx):
    if str(rule.get("lawd_cd") or "") != str(cx.get("lawd_cd") or ""):
        return False
    if rule.get("umd_cd") and cx.get("umd_cd"):
        return str(rule["umd_cd"]) == str(cx["umd_cd"])
    if rule.get("dong"):
        return rule["dong"] == _addr_dong(cx.get("address"))
    return not rule.get("umd_cd")


def ordered_complexes(cfg):
    """설정 complex_order.groups 순서로 묶은 단지 목록. 묶음 안은 규칙 순서 → 추가한 순서, 기타는 같은 구끼리
    (구 순서는 그 구에서 먼저 추가된 단지 기준). 규칙이 없으면 설정 순서 그대로. 설정 파일은 바꾸지 않는다."""
    cxs = list(cfg.get("complexes") or [])
    groups = ((cfg.get("complex_order") or {}).get("groups")) or []
    if not groups:
        return cxs
    keyed = []
    for i, cx in enumerate(cxs):
        hit = next(((gi, ri) for gi, g in enumerate(groups) for ri, r in enumerate(g.get("match") or []) if _order_match(r, cx)), None)
        keyed.append((hit, i, cx))
    gu_rank = {}
    for hit, i, cx in keyed:
        if hit is None:
            gu_rank.setdefault(str(cx.get("lawd_cd") or ""), i)
    def sort_key(t):
        hit, i, cx = t
        if hit is not None:
            return (hit[0], 0, hit[1], i)
        return (len(groups), gu_rank[str(cx.get("lawd_cd") or "")], 0, i)
    return [cx for _, _, cx in sorted(keyed, key=sort_key)]


def _pct(a, b):
    return None if (a is None or not b) else round((a / b - 1) * 100, 1)


def _min_of(items, target):
    if not items:
        return None
    p = min(x["price"] for x in items)
    same = [x for x in items if x["price"] == p]
    return {"price": p, "count_at_min": len(same), "low": all(x.get("low") for x in same),
            "check": all(x.get("check") for x in same), "level": _level(p, target)}


def _trade(t):
    if not t:
        return None
    return {k: t.get(k) for k in ("date", "apt_nm", "dong", "floor", "area", "amount", "registered")}


def _avg_block(b):
    a = (b or {}).get("avg") or {}
    return {"status": a.get("status"), "avg": a.get("avg"), "count": a.get("count"), "window_days": a.get("window_days"),
            "fallback": a.get("fallback"), "discounts": a.get("discounts"),
            "trades": [_trade(t) for t in a.get("trades") or []]}


def tracker_payload(refresh=False):
    if refresh:
        recompute_summary()
    cfg = load_config()
    summ = _read_json(SUMMARY_PATH, {"complexes": []})
    lsum = _read_json(LISTINGS_SUMMARY_PATH, {"complexes": {}})
    ksum = _read_json(KB_SUMMARY_PATH, {"complexes": {}})
    low_max = int(cfg.get("low_floor_max", 3))
    by_key = {c.get("key"): c for c in summ.get("complexes", [])}
    complexes, rows = [], []
    for cx in ordered_complexes(cfg):
        key = cx.get("key")
        sc = by_key.get(key) or {}
        lc = (lsum.get("complexes") or {}).get(key) or {}
        kc = (ksum.get("complexes") or {}).get(key) or {}
        if str(kc.get("kb_complex_no") or "") != str(cx.get("kb_complex_no") or ""):
            kc = {}
        st = lawd_status(cx.get("lawd_cd")) if cx.get("lawd_cd") else {"status": "no_data"}
        complexes.append({
            "key": key, "name": cx.get("name"), "naver_complex_no": cx.get("naver_complex_no"),
            "naver_url": cx.get("naver_url") or COMPLEX_LINK.format(cx.get("naver_complex_no")),
            "lawd_cd": cx.get("lawd_cd"), "gu_name": SEOUL_GU.get(cx.get("lawd_cd"), ""), "umd_cd": cx.get("umd_cd"),
            "address": cx.get("address"), "molit_names": cx.get("molit_names") or [],
            "molit_candidates": molit_candidates(cx["lawd_cd"], cx["umd_cd"]) if cx.get("umd_cd") and st["status"] == "ok" else None,
            "areas": [str(a.get("label")) for a in sorted_areas(cx.get("areas"))],
            "designated": {str(a.get("label")): a["designated_eok"] for a in sorted_areas(cx.get("areas")) if a.get("designated_eok") is not None},
            "area_options": cx.get("area_options") or [dict(a, types=[]) for a in cx.get("areas", [])],
            "filters": cx.get("filters") or {"min_floor": None, "exclude_dongs": []},
            "trades_status": st, "listings_collected_at": lc.get("collected_at"), "added_at": cx.get("added_at"),
            "kb_complex_no": cx.get("kb_complex_no") or "", "kb_url": KB_LINK.format(cx["kb_complex_no"]) if cx.get("kb_complex_no") else None,
            "kb_collected_at": kc.get("collected_at"), "kb_job": _job_state(f"kb-{key}"),
        })
        sareas = {str(a.get("label")): a for a in sc.get("areas", [])}
        for area in sorted_areas(cx.get("areas")):
            label = str(area.get("label"))
            a = sareas.get(label) or {}
            target = a.get("target")
            period, all_time, prev = a.get("period") or {}, a.get("all_time") or {}, a.get("prev_peak") or {}
            la = (lc.get("areas") or {}).get(label) or {}
            listings = []
            for it in la.get("listings", []):
                it = dict(it)
                it["passes_filters"] = _passes(cx.get("filters"), it)
                if it.get("floor") is not None:
                    it["low"] = it["floor"] <= low_max
                else:
                    it["low"] = _floor_kind(it.get("floor_text"))[1] == "저"
                it["level"] = _level(it["price"], target)
                it["link"] = ARTICLE_LINK.format(it.get("rep_article_no"))
                listings.append(it)
            active = [x for x in listings if x["passes_filters"]]
            ten = [x for x in active if x.get("tenant")]
            nor = [x for x in active if not x.get("tenant")]
            min_all = min((x["price"] for x in active), default=None)
            avg = (period.get("avg") or {}).get("avg") if (period.get("avg") or {}).get("status") == "ok" else None
            pmax = (period.get("max") or {}) if period.get("status") == "ok" else {}
            prev_max = (prev.get("max") or {}) if prev.get("status") == "ok" else {}
            prev_avg = (prev.get("avg") or {}).get("avg") if (prev.get("avg") or {}).get("status") == "ok" else None
            for it in listings:
                it["pct_avg"] = _pct(it["price"], avg)
                it["pct_max"] = _pct(it["price"], pmax.get("amount"))
            recent = (a.get("recent_trades") or [None])[0]
            ka = (kc.get("areas") or {}).get(label) or {}
            krep = ka.get("rep") or {}
            rows.append({
                "key": key, "name": cx.get("name"), "label": label, "area_name": f"전용 {label}㎡",
                "basis": {"status": "ok" if avg else "none", "note": None if avg else "기준 없음",
                          "reason": None if avg else ("거래 부족" if (period.get("avg") or {}).get("status") == "insufficient" else "거래 없음"),
                          "avg": avg, "count": (period.get("avg") or {}).get("count"), "window_days": (period.get("avg") or {}).get("window_days"),
                          "fallback": (period.get("avg") or {}).get("fallback"),
                          "d10": ((target or {}).get("discounts") or {}).get("10") if avg else None,
                          "d15": ((target or {}).get("discounts") or {}).get("15") if avg else None,
                          "d20": ((target or {}).get("discounts") or {}).get("20") if avg else None},
                "listings": {"min_tenant": _min_of(ten, target), "min_normal": _min_of(nor, target), "min_all": min_all,
                             "pct_avg": _pct(min_all, avg), "count_tenant": len(ten), "count_normal": len(nor),
                             "count_check": sum(1 for x in ten if x.get("check")), "count_filtered": len(listings) - len(active),
                             "collected_at": lc.get("collected_at")},
                "period_max": {"amount": pmax.get("amount"), "date": pmax.get("date"), "registered": pmax.get("registered"),
                               "d10": (pmax.get("discounts") or {}).get("10"), "d15": (pmax.get("discounts") or {}).get("15"),
                               "d20": (pmax.get("discounts") or {}).get("20"),
                               "pct": _pct(min_all, pmax.get("amount"))} if pmax else None,
                "all_time": {"max": _trade(all_time.get("max")) if all_time.get("status") == "ok" else None,
                             "avg": {k: v for k, v in _avg_block(all_time).items() if k != "trades"}},
                "prev_peak": {"max": _trade(prev_max) if prev_max else None, "pct": _pct(min_all, prev_max.get("amount")),
                              "avg": {k: v for k, v in _avg_block(prev).items() if k != "trades"}, "pct_avg": _pct(min_all, prev_avg)},
                "kb": {"mid": krep.get("mid"), "low": krep.get("low"), "high": krep.get("high"), "type": krep.get("type"),
                       "households": krep.get("households"), "price_date": ka.get("price_date"), "base_date": ka.get("base_date"),
                       "rule": ka.get("rule"), "types": ka.get("types") or [], "collected_at": kc.get("collected_at")} if krep else None,
                "recent": _trade(recent), "trades_fetched_at": st.get("fetched_at"), "listings_collected_at": lc.get("collected_at"),
                "detail": {"listings": listings, "recent_trades": [_trade(t) for t in a.get("recent_trades") or []],
                           "avg_trades": {"period": _avg_block(period)["trades"], "all_time": _avg_block(all_time)["trades"],
                                          "prev_peak": _avg_block(prev)["trades"]}},
            })
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"), "summary_generated_at": summ.get("generated_at"),
        "labels": summ.get("baselines") or {k: v.get("label") for k, v in (cfg.get("baselines") or {}).items()},
        "peak_window": summ.get("peak_window"), "low_floor_max": low_max,
        "manual": manual_runs(), "complexes": complexes, "rows": rows,
        "kb_price_dates": sorted({r["kb"]["price_date"] for r in rows if r.get("kb") and r["kb"].get("price_date")}, reverse=True),
    }


SCAN_DB_PATH = os.path.join(CACHE_DIR, "realestate_scan.db")
SCAN_HIDDEN_PATH = os.path.join(_BD, "realestate_scan_hidden.json")
_hidden_lock = threading.Lock()


def scan_hidden():
    """후보 표에서 숨긴 단지 {네이버 단지 번호: {"name", "gu", "hidden_at"}}. 스캔을 다시 돌려도 유지된다."""
    d = _read_json(SCAN_HIDDEN_PATH, {})
    return d.get("complexes", {}) if isinstance(d, dict) else {}


def _group_scan(rows):
    out = {}
    for r in rows:
        c = out.setdefault(r["naver_no"], {k: r.get(k) for k in ("naver_no", "kb_no", "gu", "dong_name", "name", "households", "build_year",
                                                                    "naver_url", "tracked", "tracked_key", "is_new", "sources", "loc_check")})
        c.setdefault("areas", []).append({k: r.get(k) for k in ("area_label", "count", "min_price", "tenant_min_price", "kb_mid",
                                                                 "struct_check", "units", "change", "prev_min_price", "source")})
    for c in out.values():
        c["areas"].sort(key=lambda a: float(a["area_label"]))
        c["min_price"] = min(a["min_price"] for a in c["areas"])
    return sorted(out.values(), key=lambda c: (c["min_price"], c["name"] or ""))


_ROUND_COLS = "id, started_at, finished_at, status, condition_text, message, kb_requests, naver_requests"


def _scan_round(con):
    """표에 보여 줄 회차(마지막으로 끝난 회차, 없으면 가장 최근 회차)와 그보다 새로운 미완료 회차.

    읽기 전용으로 열기 때문에, 스캔이 아직 새 열을 만들기 전의 DB 면 그 열은 NULL 로 읽는다.
    """
    have = {r[1] for r in con.execute("PRAGMA table_info(scan_rounds)")}
    cols = ", ".join(c if c in have else f"NULL AS {c}" for c in (x.strip() for x in _ROUND_COLS.split(",")))
    done = con.execute(f"SELECT {cols} FROM scan_rounds WHERE status='done' ORDER BY id DESC LIMIT 1").fetchone()
    last = con.execute(f"SELECT {cols} FROM scan_rounds WHERE status != 'abandoned' ORDER BY id DESC LIMIT 1").fetchone()
    shown = done or last
    pending = last if last and shown and last[0] > shown[0] else None
    return shown, pending


DEFAULT_TAG = "기본"
_ROW_KEYS = ("naver_no", "area_label", "count", "min_price", "tenant_min_price", "struct_check", "kb_no", "lawd_cd", "gu", "dong_name", "name",
             "households", "build_year", "kb_mid", "kb_entrance", "naver_url", "fetched_at", "loc_check")
_UNIT_KEYS = ("dong", "floor_text", "floor", "direction", "price", "price_max", "tenant", "check", "low", "struct_check", "url", "exposure_date")


def _merge_profile_rows(rows, tracked):
    """card_merge 프로필(예 screen21)의 충족 줄을 기본 후보 줄에 합친다. 같은 단지·평형이 양쪽에 있으면 더 최근에 수집한 쪽 값을 쓰고,
    단지마다 어느 조건으로 들어왔는지(sources, 기본 = '기본')를 붙인다. 프로필 쪽 오류는 기본 카드를 막지 않는다. (rows, profiles)"""
    import realestate_scan
    try:
        import realestate_scan_profile as P
        names = [n for n, v in ((realestate_scan._read_json(realestate_scan.CONFIG_PATH, {}) or {}).get("profiles") or {}).items()
                 if isinstance(v, dict) and v.get("card_merge")]
    except Exception as e:
        return rows, [{"error": f"{type(e).__name__}: {e}"}]
    by_key = {(r["naver_no"], r["area_label"]): r for r in rows}
    tags, loc = {}, {}
    for r in rows:
        tags.setdefault(r["naver_no"], set()).add(DEFAULT_TAG)
    profiles = []
    for name in names:
        try:
            cr = P.card_rows(name)
        except Exception as e:
            profiles.append({"profile": name, "error": f"{type(e).__name__}: {e}"})
            continue
        if not cr:
            continue
        profiles.append({k: cr.get(k) for k in ("profile", "tag", "condition_text", "round", "pending")})
        for pr in cr["rows"]:
            row = {k: pr.get(k) for k in _ROW_KEYS}
            row.update(units=[{k: u.get(k) for k in _UNIT_KEYS} for u in pr.get("units") or []], source=cr["tag"], is_new=False,
                       change=None, prev_min_price=None, tracked=pr["naver_no"] in tracked, tracked_key=tracked.get(pr["naver_no"]))
            key = (pr["naver_no"], pr["area_label"])
            old = by_key.get(key)
            if old is None or (row["fetched_at"] or "") > (old.get("fetched_at") or ""):
                by_key[key] = row
            tags.setdefault(pr["naver_no"], set()).add(cr["tag"])
            loc[pr["naver_no"]] = loc.get(pr["naver_no"], False) or bool(pr.get("loc_check"))
    order = [DEFAULT_TAG] + [p.get("tag") for p in profiles if p.get("tag")]
    out = list(by_key.values())
    for r in out:
        r["sources"] = sorted(tags.get(r["naver_no"], {r.get("source")}), key=lambda t: order.index(t) if t in order else 99)
        r["loc_check"] = loc.get(r["naver_no"], False)
    out.sort(key=lambda r: (r["min_price"], float(r["area_label"]), r["name"] or ""))
    return out, profiles


def scan_payload():
    """후보 단지 스캔 결과(최근 회차). get_realestate_tracker 응답에는 넣지 않는다."""
    if not os.path.exists(SCAN_DB_PATH):
        return {"round": None, "rows": []}
    import realestate_scan
    tracked = {str(c.get("naver_complex_no")): c.get("key") for c in load_config()["complexes"]}
    con = sqlite3.connect(f"file:{SCAN_DB_PATH}?mode=ro", uri=True, timeout=10)
    try:
        rnd, pending = _scan_round(con)
        if not rnd:
            return {"round": None, "rows": []}
        rid = rnd[0]
        rows = realestate_scan.result_rows(con, rid)
        diff = realestate_scan.round_diff(con, rid)
        done = con.execute("SELECT COUNT(*), SUM(status='ok'), SUM(requests) FROM scan_results WHERE round_id=?", (rid,)).fetchone()
        fetched = dict(con.execute("SELECT naver_no, fetched_at FROM scan_results WHERE round_id=?", (rid,)).fetchall())
        units = {}
        for r in con.execute("""SELECT naver_no, area_label, dong, floor_text, floor, direction, price, price_max, tenant, tenant_check,
                                       low_floor, struct_check, rep_article_no, exposure_date FROM scan_units WHERE round_id=?
                                ORDER BY price, dong, floor""", (rid,)):
            units.setdefault(f"{r[0]}|{r[1]}", []).append({
                "dong": r[2], "floor_text": r[3], "floor": r[4], "direction": r[5], "price": r[6], "price_max": r[7],
                "tenant": bool(r[8]), "check": bool(r[9]), "low": bool(r[10]), "struct_check": bool(r[11]),
                "url": ARTICLE_LINK.format(r[12]) if r[12] else None, "exposure_date": r[13]})
    finally:
        con.close()
    for r in rows:
        r["tracked"] = r["naver_no"] in tracked
        r["tracked_key"] = tracked.get(r["naver_no"])
        r["units"] = units.get(f"{r['naver_no']}|{r['area_label']}", [])
        old = diff["prev_min"].get((r["naver_no"], r["area_label"]))
        r["prev_min_price"] = old
        r["change"] = (r["min_price"] - old) if old is not None else None
        r["is_new"] = bool(diff["prev"]) and r["naver_no"] in diff["new"]
        r["source"], r["fetched_at"], r["loc_check"] = DEFAULT_TAG, fetched.get(r["naver_no"]), False
    rows, profiles = _merge_profile_rows(rows, tracked)
    hidden = scan_hidden()
    groups = _group_scan(rows)
    return {"round": {"id": rid, "started_at": rnd[1], "finished_at": rnd[2], "status": rnd[3], "condition_text": rnd[4],
                      "message": rnd[5], "complexes_done": int(done[1] or 0), "complexes_tried": int(done[0] or 0),
                      "naver_requests": int(done[2] or 0), "kb_requests": rnd[6], "prev_round": diff["prev"]},
            "pending": {"id": pending[0], "started_at": pending[1], "status": pending[3], "message": pending[5]} if pending else None,
            "rows": rows, "profiles": profiles,
            "complexes": [c for c in groups if c["naver_no"] not in hidden],
            "hidden": sorted(({"naver_no": no, **v} for no, v in hidden.items()), key=lambda h: (h.get("gu") or "", h.get("name") or ""))}


def add_from_scan(payload):
    """후보 표의 [추적에 추가]: 기존 단지 추가와 같은 절차(미리보기 → 추가). 평형은 조건에 걸린 평형, KB 번호는 스캔 값."""
    no = str((payload or {}).get("complex_no") or "")
    if not re.fullmatch(r"\d{1,12}", no):
        raise TrackerError("네이버 단지 번호가 올바르지 않음")
    data = scan_payload()
    rows = [r for r in data["rows"] if r["naver_no"] == no]
    if not rows:
        raise TrackerError("후보 표에 없는 단지", 404)
    if any(str(c.get("naver_complex_no")) == no for c in load_config()["complexes"]):
        raise TrackerError("이미 추가된 단지", 409)
    pv = preview(COMPLEX_LINK.format(no))
    have = {o["label"] for o in pv["areas"]}
    labels = [r["area_label"] for r in rows if r["area_label"] in have]
    if not labels:
        raise TrackerError("네이버 평형 목록에 조건 평형이 없음 — 단지 추가 화면에서 직접 추가해 주세요")
    res = add_complex({"complex_no": no, "areas": sorted(set(labels), key=float), "molit_names": pv["molit"]["auto"],
                       "kb_complex_no": rows[0].get("kb_no")})
    res["molit_auto"] = bool(pv["molit"]["auto"])
    return res


def _scan_no(payload):
    no = str((payload or {}).get("complex_no") or "")
    if not re.fullmatch(r"\d{1,12}", no):
        raise TrackerError("네이버 단지 번호가 올바르지 않음")
    return no


def hide_scan(payload):
    """[후보에서 삭제]: 숨김 목록에 넣는다. 스캔 결과·추적 단지는 지우지 않는다."""
    no = _scan_no(payload)
    rows = [r for r in scan_payload()["rows"] if r["naver_no"] == no]
    if not rows:
        raise TrackerError("후보 표에 없는 단지", 404)
    with _hidden_lock:
        d = _read_json(SCAN_HIDDEN_PATH, {}) or {}
        items = d.setdefault("complexes", {})
        items[no] = {"name": rows[0].get("name"), "gu": rows[0].get("gu"), "hidden_at": datetime.now().isoformat(timespec="seconds")}
        atomic_write_json(SCAN_HIDDEN_PATH, d)
    return {"hidden": no, "count": len(items)}


def unhide_scan(payload):
    no = _scan_no(payload)
    with _hidden_lock:
        d = _read_json(SCAN_HIDDEN_PATH, {}) or {}
        items = d.setdefault("complexes", {})
        if items.pop(no, None) is None:
            raise TrackerError("숨김 목록에 없는 단지", 404)
        atomic_write_json(SCAN_HIDDEN_PATH, d)
    return {"unhidden": no, "count": len(items)}
