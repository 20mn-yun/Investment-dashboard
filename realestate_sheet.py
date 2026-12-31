"""부동산 매물 추적 결과를 구글 시트(REALESTATE_SHEET_ID)에 쓴다.

탭 3개('기준가표', '현재 매물', '실거래')만 다룬다. 없으면 만들고, 있으면 그 탭 전체를 새 값으로 바꾼다.
금액은 억 단위 숫자(소수 둘째 자리), 퍼센트는 숫자(예: -10.7)로 넣어 시트에서 계산·정렬이 되게 한다.
기본은 시험 모드(쓸 내용 요약만 출력). --apply 를 줘야 실제로 쓴다.

  python3 realestate_sheet.py [--apply] [--tabs basis,listings,trades] [--verify]
"""
import argparse
import os
import sqlite3
import sys
from datetime import datetime

from dotenv import load_dotenv

_BD = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_BD, ".env"))

import realestate_tracker
import realestate_trades

KEY_PATH = os.path.join(_BD, "portfolio-sync-key.json")
TRADES_FROM = "2021-01-01"
CHECK_NOTE = "입주 가능 표기 있음 — 임대차 확인 필요"
TABS = {"basis": "기준가표", "listings": "현재 매물", "trades": "실거래"}
DIR_KO = {"EE": "동향", "WW": "서향", "SS": "남향", "NN": "북향", "ES": "남동향", "WS": "남서향", "EN": "북동향", "WN": "북서향",
          "SE": "남동향", "SW": "남서향", "NE": "북동향", "NW": "북서향"}


class SheetFail(Exception):
    pass


def sheet_id():
    sid = os.getenv("REALESTATE_SHEET_ID", "").strip()
    if not sid:
        raise SheetFail("REALESTATE_SHEET_ID 가 .env 에 없음")
    if sid == os.getenv("HOLDINGS_SHEET_ID", "").strip():
        raise SheetFail("REALESTATE_SHEET_ID 가 투자총괄표(HOLDINGS_SHEET_ID)와 같음 — 쓰지 않음")
    return sid


def eok(v):
    return None if v is None else round(v / 10000, 2)


def grade_text(level, basis_ok):
    if not basis_ok:
        return "기준 없음"
    return {3: "🟣", 2: "🔴", 1: "🟡"}.get(level, "")


def reg_text(r):
    return "등기 전" if r is False else ("등기" if r is True else "정보 없음")


def _cell(v):
    return "" if v is None else v


def _info_row(payload, title):
    labels = payload.get("labels") or {}
    pw = payload.get("peak_window") or {}
    note = (f"기준: {labels.get('period', '')} 고점 평균가(최고가 계약일 앞뒤 {pw.get('peak_window_days', 30)}일 안 거래 평균, "
            f"{pw.get('peak_window_min_trades', 3)}건 미만이면 {pw.get('peak_window_fallback_days', 60)}일, 기간 안 거래만). "
            f"해제·직거래 제외. 🟡 -10% 이하 · 🔴 -15% 이하 · 🟣 -20% 이하(텔레그램 알림은 🔴·🟣만)")
    return [f"부동산 매물 추적 — {title}", f"갱신 {datetime.now().strftime('%Y-%m-%d %H:%M')}", note]


BASIS_GROUPS = [("", 2), ("KB시세", 4), ("기준: 고점 평균가", 7), ("현재 매물", 13), ("참고: 2026년 최고가", 7), ("참고: 역사적", 4),
                ("참고: 21~22년", 6), ("기타", 4)]
BASIS_HEAD = ["단지", "평형",
              "KB 일반가(억)", "KB 하한가(억)", "KB 상한가(억)", "KB 시세기준일",
              "고점 평균가(억)", "건수", "기간(일)", "기본선 -10%(억)", "목표가 -15%(억)", "-20%(억)", "기준 상태",
              "세 낀 최저가(억)", "세 낀 등급", "세 낀 딱지", "세 낀 최저가 매물 수",
              "일반 최저가(억)", "일반 등급", "일반 딱지", "일반 최저가 매물 수",
              "최저가의 고점 평균가 대비(%)", "세 낀 매물 수", "일반 매물 수", "확인 필요 수", "필터 제외 수",
              "최고가(억)", "계약일", "등기", "-10%(억)", "-15%(억)", "-20%(억)", "최저가의 최고가 대비(%)",
              "역사적 최고가(억)", "계약일", "역사적 고점 평균가(억)", "건수",
              "전고점(억)", "계약일", "전고점 대비 상승률(%)", "고점 평균가(억)", "건수", "그 대비 상승률(%)",
              "최근 실거래(억)", "최근 실거래 일자", "실거래 갱신", "매물 갱신"]


def _tags(m):
    if not m:
        return ""
    return ", ".join(x for x in ("저층" if m.get("low") else "", "확인 필요" if m.get("check") else "") if x)


def basis_rows(payload):
    labels = payload.get("labels") or {}
    groups = [g if g != "참고: 2026년 최고가" else f"참고: {labels.get('period', '2026년').split('(')[0]} 최고가" for g, _ in BASIS_GROUPS]
    grow = []
    for (g, n), name in zip(BASIS_GROUPS, groups):
        grow += [name] + [""] * (n - 1)
    rows = [_info_row(payload, "기준가표"), grow, BASIS_HEAD]
    for r in payload["rows"]:
        b, l, pm, kb = r["basis"], r["listings"], r.get("period_max") or {}, r.get("kb") or {}
        ok = b["status"] == "ok"
        mt, mn = l.get("min_tenant"), l.get("min_normal")
        at, pp = r["all_time"], r["prev_peak"]
        rows.append([
            r["name"], r["area_name"],
            eok(kb.get("mid")), eok(kb.get("low")), eok(kb.get("high")), kb.get("price_date"),
            eok(b.get("avg")), b.get("count") if ok else None, b.get("window_days") if ok else None, eok(b.get("d10")), eok(b.get("d15")), eok(b.get("d20")),
            "정상" if ok else f"기준 없음({b.get('reason') or ''})",
            eok(mt["price"]) if mt else None, grade_text(mt["level"], ok) if mt else "", _tags(mt), mt["count_at_min"] if mt else None,
            eok(mn["price"]) if mn else None, grade_text(mn["level"], ok) if mn else "", _tags(mn), mn["count_at_min"] if mn else None,
            l.get("pct_avg"), l.get("count_tenant"), l.get("count_normal"), l.get("count_check"), l.get("count_filtered"),
            eok(pm.get("amount")), pm.get("date"), reg_text(pm.get("registered")) if pm else None, eok(pm.get("d10")), eok(pm.get("d15")), eok(pm.get("d20")), pm.get("pct"),
            eok((at.get("max") or {}).get("amount")), (at.get("max") or {}).get("date"),
            eok((at.get("avg") or {}).get("avg")) if (at.get("avg") or {}).get("status") == "ok" else None,
            (at.get("avg") or {}).get("count") if (at.get("avg") or {}).get("status") == "ok" else None,
            eok((pp.get("max") or {}).get("amount")), (pp.get("max") or {}).get("date"), pp.get("pct"),
            eok((pp.get("avg") or {}).get("avg")) if (pp.get("avg") or {}).get("status") == "ok" else None,
            (pp.get("avg") or {}).get("count") if (pp.get("avg") or {}).get("status") == "ok" else None, pp.get("pct_avg"),
            eok((r.get("recent") or {}).get("amount")), (r.get("recent") or {}).get("date"),
            r.get("trades_fetched_at"), r.get("listings_collected_at"),
        ])
    return [[_cell(v) for v in row] for row in rows]


LISTING_HEAD = ["단지", "평형", "동", "층", "향", "호가(억)", "최고 호가(억)", "고점 평균가 대비(%)", "최고가 대비(%)", "등급",
                "세 낀/일반", "확인 필요", "저층", "최초 등록(묶음 기준)", "중개사 수", "매물 링크", "필터 제외", "판정 근거 표현"]


def listing_rows(payload):
    rows = [_info_row(payload, "현재 매물"), LISTING_HEAD]
    for r in payload["rows"]:
        ok = r["basis"]["status"] == "ok"
        for x in r["detail"]["listings"]:
            floor = f"{x['floor']}/{x.get('total_floor') or ''}" if x.get("floor") is not None else (x.get("floor_text") or "")
            rows.append([
                r["name"], r["area_name"], x.get("dong"), floor, DIR_KO.get(x.get("direction"), x.get("direction") or ""),
                eok(x["price"]), eok(x["price_max"]) if x.get("price_max") and x["price_max"] != x["price"] else None,
                x.get("pct_avg"), x.get("pct_max"), grade_text(x.get("level"), ok),
                "세 낀" if x.get("tenant") else "일반",
                CHECK_NOTE if x.get("check") else "", "저층" if x.get("low") else "",
                x.get("exposure_date"), x.get("realtor_count"), x.get("link"), "" if x.get("passes_filters") else "필터 제외",
                ", ".join((x.get("tenant_terms") or []) + (x.get("movein_terms") or [])),
            ])
    return [[_cell(v) for v in row] for row in rows]


TRADE_HEAD = ["추적 단지", "평형(설정)", "계약일", "단지명", "동", "층", "전용면적(㎡)", "금액(억)", "거래유형", "해제 여부", "등기 여부"]


def trade_rows(payload):
    cfg = realestate_tracker.load_config()
    rows = [_info_row(payload, f"실거래(후보 단지, {TRADES_FROM[:4]}년 이후, 해제·직거래 포함 전체)"), TRADE_HEAD]
    con = sqlite3.connect(realestate_trades.DB_PATH)
    try:
        for cx in realestate_tracker.ordered_complexes(cfg):
            names = cx.get("molit_names") or []
            if not names or not cx.get("lawd_cd"):
                continue
            rgst_from = realestate_trades._rgst_from(con, cx["lawd_cd"])
            q = ("SELECT deal_date, apt_nm, apt_dong, floor, excl_area, amount, dealing_gbn, cancelled, cancel_date, rgst_date, deal_ymd "
                 f"FROM apt_trades WHERE lawd_cd=? AND apt_nm IN ({','.join('?' * len(names))}) AND deal_date>=? "
                 "ORDER BY deal_date DESC, amount DESC")
            for d, nm, dong, fl, area, amt, gbn, canc, cdate, rdate, ym in con.execute(q, [cx["lawd_cd"], *names, TRADES_FROM]):
                label = next((str(a["label"]) for a in cx.get("areas", []) if a["excl_min"] <= (area or 0) <= a["excl_max"]), "")
                if rdate:
                    reg = f"등기 {rdate}"
                elif rgst_from and ym >= rgst_from:
                    reg = "등기 전"
                else:
                    reg = "정보 없음"
                rows.append([cx.get("name"), f"전용 {label}㎡" if label else "", d, nm, dong or "", fl, area, eok(amt), gbn or "",
                             f"해제 {cdate}" if canc else "", reg])
    finally:
        con.close()
    return [[_cell(v) for v in row] for row in rows]


def build(tabs):
    payload = realestate_tracker.tracker_payload()
    out = {}
    if "basis" in tabs:
        out["basis"] = basis_rows(payload)
    if "listings" in tabs:
        out["listings"] = listing_rows(payload)
    if "trades" in tabs:
        out["trades"] = trade_rows(payload)
    return out


def _open():
    import gspread
    if not os.path.exists(KEY_PATH):
        raise SheetFail("portfolio-sync-key.json 없음")
    return gspread.service_account(filename=KEY_PATH).open_by_key(sheet_id())


def _freeze_for(key):
    return {"basis": (3, 2), "listings": (2, 2), "trades": (2, 3)}[key]


def write(data):
    sh = _open()
    existing = {ws.title: ws for ws in sh.worksheets()}
    for key, values in data.items():
        title = TABS[key]
        ncols = max(len(r) for r in values)
        values = [r + [""] * (ncols - len(r)) for r in values]
        ws = existing.get(title)
        if ws is None:
            ws = sh.add_worksheet(title=title, rows=len(values) + 10, cols=ncols)
        else:
            ws.clear()
            ws.resize(rows=len(values) + 10, cols=ncols)
        ws.update(values=values, range_name="A1", value_input_option="RAW")
        fr, fc = _freeze_for(key)
        ws.freeze(rows=fr, cols=fc)
        print(f"  '{title}' {len(values)}행 × {ncols}열 씀")


def _same(a, b):
    if a == "" or a is None:
        return b == ""
    if isinstance(a, (int, float)) and not isinstance(a, bool):
        try:
            return abs(float(str(b).replace(",", "")) - float(a)) < 1e-9
        except ValueError:
            return False
    return str(a) == b


def verify(data):
    sh = _open()
    ok = True
    for key, values in data.items():
        got = [r for r in sh.worksheet(TABS[key]).get_all_values() if any(c != "" for c in r)]
        hdr = 2 if key == "basis" else 1
        rows_ok = len(got) == len(values)
        head_ok = len(got) > hdr and got[hdr][:len(values[hdr])] == [str(x) for x in values[hdr]]
        bad = 0
        for exp, row in zip(values[hdr + 1:], got[hdr + 1:]):
            bad += sum(1 for a, b in zip(exp, row) if not _same(a, b))
        print(f"  '{TABS[key]}': 다시 읽은 행 {len(got)} / 쓴 행 {len(values)}, 머리글 일치 {head_ok}, 자료 칸 불일치 {bad}개")
        ok = ok and rows_ok and head_ok and bad == 0
    return ok


def summarize(data):
    for key, values in data.items():
        hdr_idx = 2 if key == "basis" else 1
        body = values[hdr_idx + 1:]
        print(f"\n[{TABS[key]}] {len(values)}행(안내 {hdr_idx}줄 + 머리글 1줄 + 자료 {len(body)}줄) × {max(len(r) for r in values)}열")
        print("  안내: " + " | ".join(str(x) for x in values[0]))
        print("  머리글: " + " | ".join(str(x) for x in values[hdr_idx]))
        for r in body[:3]:
            print("  예: " + " | ".join(str(x) for x in r))
        if len(body) > 3:
            print(f"  … 외 {len(body) - 3}줄")


def fail_alert(msg):
    realestate_trades.tg_send(f"[부동산] 시트 갱신 실패: {msg}")


def main():
    ap = argparse.ArgumentParser(description="부동산 매물 추적 → 구글 시트 (기본 시험 모드)")
    ap.add_argument("--apply", action="store_true", help="시트에 실제로 쓴다")
    ap.add_argument("--tabs", default="basis,listings,trades", help="basis,listings,trades 중 쉼표로")
    ap.add_argument("--verify", action="store_true", help="쓴 뒤 다시 읽어 확인")
    a = ap.parse_args()
    tabs = [t.strip() for t in a.tabs.split(",") if t.strip()]
    bad = [t for t in tabs if t not in TABS]
    if bad:
        print(f"모르는 탭: {', '.join(bad)}")
        return 2
    try:
        sheet_id()
        data = build(tabs)
        if not a.apply:
            print("[realestate_sheet] 시험 모드 — 시트에 쓰지 않음 (--apply 로 실제 쓰기)")
            summarize(data)
            return 0
        print(f"[realestate_sheet] 시트 쓰기: {', '.join(TABS[t] for t in tabs)}")
        write(data)
        if a.verify and not verify(data):
            raise SheetFail("다시 읽은 값이 쓴 값과 다름")
        print("[realestate_sheet] 완료")
        return 0
    except Exception as e:
        msg = f"{type(e).__name__}: {str(e).splitlines()[0][:200] if str(e) else ''}"
        print(f"[realestate_sheet] 실패: {msg}")
        if a.apply:
            fail_alert(msg)
        return 1


if __name__ == "__main__":
    sys.exit(main())
