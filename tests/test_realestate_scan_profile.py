"""프로필 후보 스캔(realestate_scan_profile) 시험. 가상 단지·가상 금액만 쓴다."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import realestate_scan as S
import realestate_scan_profile as P

PROF = {
    "districts": {"11111": "가상구"}, "min_households": 1000, "min_approval_date": "2016-01-01",
    "areas": [{"label": "59", "price_min_eok": 17, "price_max_eok": 18, "kb_min_eok": 15, "kb_max_eok": 24}],
    "basis_discount": 0.10, "title": "시험 프로필",
}
BASE = {"districts": {"22222": "나상구"}, "min_households": 1000, "entrance": "계단식",
        "areas": [{"label": "59", "price_min_eok": 9, "price_max_eok": 10}], "pause_between_complexes_sec": 0,
        "quiet_window": ["17:40", "18:40"], "lock_wait_sec": 0, "profiles": {"t": PROF}}


def prof():
    with mock.patch.object(S, "load_config", lambda: json.loads(json.dumps(BASE))):
        return P.load_profile("t")


class ProfileConfigTest(unittest.TestCase):
    def test_profile_inherits_ops_and_overrides(self):
        c = prof()
        self.assertEqual((c["districts"], c["entrance"], c["pause_between_complexes_sec"]), ({"11111": "가상구"}, None, 3))
        self.assertEqual((c["areas"][0]["excl_min"], c["areas"][0]["excl_max"]), (59.0, 60.0))
        self.assertIn("기준가 대비 -10% 이상", P.condition_text(c))

    def test_unknown_profile(self):
        with mock.patch.object(S, "load_config", lambda: json.loads(json.dumps(BASE))):
            with self.assertRaises(P.ProfileError):
                P.load_profile("nope")

    def test_profile_name_safe(self):
        with self.assertRaises(P.ProfileError):
            P.db_path("../x")


class StageTest(unittest.TestCase):
    def test_filters(self):
        c = prof()
        self.assertEqual(P.stage_for(c, 999, "2020-01-01", {"59": {"mid": 200000}})[1], "households")
        self.assertEqual(P.stage_for(c, 1500, "2015-12-31", {"59": {"mid": 200000}})[1], "approval")
        self.assertEqual(P.stage_for(c, 1500, None, {"59": {"mid": 200000}})[1], "approval")
        self.assertEqual(P.stage_for(c, 1500, "2016-01-01", {"59": {"mid": 200000}})[:2], ("keep", "ok"))
        self.assertEqual(P.stage_for(c, 1500, "2018-05-01", {"59": {"mid": 250000}})[1], "kb")
        self.assertEqual(P.stage_for(c, 1500, "2018-05-01", {"59": {"mid": None}})[1], "ok")
        self.assertEqual(P.stage_for(c, 1500, "2018-05-01", {})[1], "kb")

    def test_kb_info_parsing(self):
        m = {"준공년월일": "2016.11.29", "본번지내용": "0070", "부번지내용": "0"}
        self.assertEqual((P._approval(m), P._jibun(m)), ("2016-11-29", "70"))
        self.assertEqual(P._jibun({"본번지내용": "67", "부번지내용": "5"}), "67-5")


class JudgeTest(unittest.TestCase):
    def test_near_kind_boundaries(self):
        c = prof()
        a = c["areas"][0]
        nk = lambda price, basis: (P.near_kind(c, a, price, basis) or (None,))[0::2] if P.near_kind(c, a, price, basis) else None
        self.assertIsNone(P.near_kind(c, a, 180000, 200000))
        self.assertEqual(nk(175000, 190000), ("가", "하락률 2.1%p 부족"))
        self.assertIsNone(P.near_kind(c, a, 175000, 182000))
        self.assertEqual(nk(181000, 202000), ("나", "호가 1천만원 초과"))
        self.assertEqual(nk(185000, 210000), ("나", "호가 5천만원 초과"))
        self.assertIsNone(P.near_kind(c, a, 185100, 210000))
        self.assertIsNone(P.near_kind(c, a, 184000, 195000))
        self.assertIsNone(P.near_kind(c, a, 176000, None))

    def test_fallback_basis_top3(self):
        import types
        try:
            import realestate_trades as T
        except ImportError:
            self.skipTest("대시보드 파이썬에서만")
        trades = [{"date": d, "amount": v, "floor": f, "dong": None, "apt_nm": "가상", "area": 59.9} for d, v, f in
                  (("2026-02-06", 191500, 8), ("2026-03-21", 190000, 6), ("2026-05-01", 180000, 3), ("2026-07-03", 190000, 13),
                   ("2026-09-29", 194000, 10), ("2026-10-15", 199000, 4))]
        fake = types.SimpleNamespace(_area_trades=lambda *a: list(trades), _rgst_from=lambda *a: None, _baseline=T._baseline, _in_period=T._in_period)
        tcfg = {"baselines": {"period": {"label": "p", "from": "2026-01", "to": "2026-09"}}, "peak_window_days": 30,
                "peak_window_fallback_days": 60, "peak_window_min_trades": 3}
        area = {"label": "59", "excl_min": 59.0, "excl_max": 60.0}
        none = P.compute_basis(None, fake, tcfg, "11111", ["가상"], area)
        self.assertEqual((none["status"], none["diag"]["period_trades"], none["diag"]["windows"], none["diag"]["peak"]["date"]),
                         ("none", 5, {"30": 1, "60": 1}, "2026-09-29"))
        fb = P.compute_basis(None, fake, tcfg, "11111", ["가상"], area, 3)
        self.assertEqual((fb["status"], fb["avg"], fb["count"]), ("fallback", round((194000 + 191500 + 190000) / 3), 3))
        self.assertEqual([t["date"] for t in fb["avg_trades"]], ["2026-09-29", "2026-02-06", "2026-03-21"])
        del trades[1:4]
        self.assertEqual(P.compute_basis(None, fake, tcfg, "11111", ["가상"], area, 3)["status"], "none")

    def test_year_max_basis(self):
        import types
        try:
            import realestate_trades as T
        except ImportError:
            self.skipTest("대시보드 파이썬에서만")
        trades = [{"date": d, "amount": v, "floor": f, "dong": None, "apt_nm": "가상", "area": 59.9, "registered": r} for d, v, f, r in
                  (("2025-11-02", 230000, 9, True), ("2026-02-06", 191500, 8, True), ("2026-05-01", 180000, 3, True),
                   ("2026-09-29", 194000, 10, True), ("2026-10-15", 199000, 4, False), ("2026-12-22", 240000, 12, None))]
        fake = types.SimpleNamespace(_area_trades=lambda *a: list(trades), _rgst_from=lambda *a: None, _baseline=T._baseline, _in_period=T._in_period)
        tcfg = {"baselines": {"period": {"label": "p", "from": "2026-01", "to": "2026-09"}}, "peak_window_days": 30,
                "peak_window_fallback_days": 60, "peak_window_min_trades": 3}
        area = {"label": "59", "excl_min": 59.0, "excl_max": 60.0}
        old = P.compute_basis(None, fake, tcfg, "11111", ["가상"], area, 3)
        self.assertEqual(old, P._peak_basis(None, fake, tcfg, "11111", ["가상"], area, 3))
        self.assertEqual(old["status"], "fallback")
        y = P.compute_basis(None, fake, tcfg, "11111", ["가상"], area, 3, "year_max", "2026-01-01", "2026-12-20")
        self.assertEqual((y["status"], y["kind"], y["avg"], y["count"]), ("ok", "year_max", 199000, 4))
        self.assertEqual((y["max_trade"]["date"], y["max_trade"]["floor"], y["max_trade"]["registered"]), ("2026-10-15", 4, False))
        self.assertEqual((y["ref"]["kind"], y["ref"]["avg"]), ("fallback", old["avg"]))
        del trades[1:5]
        n = P.compute_basis(None, fake, tcfg, "11111", ["가상"], area, 3, "year_max", "2026-01-01", "2026-12-20")
        self.assertEqual((n["status"], n["avg"], n["note"]), ("none", None, "2026년 거래 없음"))

    def test_judge_rules_unrounded(self):
        c, a = prof(), prof()["areas"][0]
        basis = 190000
        self.assertEqual(P.judge(c, a, 171000, basis)[0], "ok")
        self.assertEqual(P.judge(c, a, 171001, basis)[0], "short")
        self.assertEqual(P.judge(c, a, 169999, basis)[0], "out")
        self.assertEqual(P.judge(c, a, 180001, basis)[0], "out")
        self.assertEqual(P.judge(c, a, 175000, None), ("undecided", None))
        self.assertAlmostEqual(P.judge(c, a, 171000, basis)[1], -10.0)


class MatchTest(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.execute("CREATE TABLE apt_trades (lawd_cd TEXT, umd_cd TEXT, apt_nm TEXT, jibun TEXT)")
        self.con.executemany("INSERT INTO apt_trades VALUES ('11111', ?, ?, ?)", [
            ("10100", "가상파크", "100"), ("10100", "다른단지", "200"), ("10100", "나눔뷰1단지", "300"), ("10100", "나눔뷰2단지", "301"),
            ("10200", "같은지번1단지", "50"), ("10200", "같은지번2단지", "50"), ("10200", "섞임A", "60"), ("10200", "섞임B", "60"),
            ("10300", "가상파크", "1"), ("10400", "동나눔101동~116동", "528"), ("10400", "동나눔117동~125동", "528-1"),
            ("10400", "동나눔뷰", "528-2")])

    def test_jibun_or_name_single(self):
        self.assertEqual(P.match_molit(self.con, "11111", "10100", "100", "KB다른이름")[:2], ("ok", ["가상파크"]))
        self.assertEqual(P.match_molit(self.con, "11111", "10100", "999", "다른단지")[:2], ("ok", ["다른단지"]))

    def test_split_merged(self):
        self.assertEqual(P.match_molit(self.con, "11111", "10100", "999", "나눔뷰")[:2], ("ok", ["나눔뷰1단지", "나눔뷰2단지"]))
        self.assertEqual(P.match_molit(self.con, "11111", "10200", "50", "같은지번")[:2], ("ok", ["같은지번1단지", "같은지번2단지"]))

    def test_split_by_dong_range_same_lot(self):
        st, names, note = P.match_molit(self.con, "11111", "10400", "528", "KB동나눔")
        self.assertEqual((st, names), ("ok", ["동나눔101동~116동", "동나눔117동~125동"]))
        self.assertIn("합침", note)

    def test_ambiguous_needs_check(self):
        self.assertEqual(P.match_molit(self.con, "11111", "10200", "60", "섞임")[0], "check")
        self.assertEqual(P.match_molit(self.con, "11111", "10100", "100", "다른단지")[0], "check")
        self.assertEqual(P.match_molit(self.con, "11111", "10100", "999", "없는단지")[0], "check")
        self.assertEqual(P.match_molit(self.con, "11111", None, "100", "가상파크")[0], "check")


class DefaultUnchangedTest(unittest.TestCase):
    def test_profiles_key_does_not_change_default_judgement(self):
        plain = {k: v for k, v in BASE.items() if k != "profiles"}
        u = [{"unit_id": "naver-1", "price": 95000, "price_max": 95000, "excl_area": 59.9, "type_name": "59A", "tenant": False,
              "check": False, "low": False, "rep_article_no": "1"},
             {"unit_id": "naver-2", "price": 170000, "price_max": 170000, "excl_area": 59.9, "type_name": "59A", "tenant": False,
              "check": False, "low": False, "rep_article_no": "2"}]
        out = []
        for c in (plain, BASE):
            with mock.patch.object(S, "_read_json", lambda path, default: json.loads(json.dumps(c))):
                cfg = S.load_config()
            out.append((S.judge_units(cfg, u, {}, "계단식"), S.condition_text(cfg), S.stage_decision(cfg, 1500, "복도식", {"59": {"mid": 1}})))
        self.assertEqual(out[0], out[1])
        self.assertEqual([x["unit_id"] for x in out[0][0]], ["naver-1"])

    def test_default_round_condition_text(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(S, "CACHE_DIR", d), mock.patch.object(S, "DB_PATH", os.path.join(d, "s.db")):
            con = S.connect()
            c = json.loads(json.dumps({k: v for k, v in BASE.items() if k != "profiles"}))
            for a in c["areas"]:
                a["excl_min"], a["excl_max"] = 59.0, 60.0
            rid, _ = S._open_round(con, c, False)
            self.assertEqual(con.execute("SELECT condition_text FROM scan_rounds WHERE id=?", (rid,)).fetchone()[0], S.condition_text(c))
            con.close()


class PayloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = mock.patch.object(S, "CACHE_DIR", self.tmp.name)
        self.p.start()
        self.cfg = prof()
        self.con = P.connect("t")
        rows = [("k1", "11111", "가1동", "가상A", 1500, 2018, "901", '{"59": {"mid": 200000}}', '["59"]', "keep"),
                ("k2", "11111", "가2동", "가상B", 1200, 2020, "902", '{"59": {"mid": null}}', '["59"]', "keep")]
        for r in rows:
            self.con.execute("""INSERT INTO scan_complexes (kb_no, lawd_cd, dong_name, name, households, build_year, naver_no, kb_prices, labels, stage)
                                VALUES (?,?,?,?,?,?,?,?,?,?)""", r)
        b = {"59": {"status": "ok", "avg": 195000, "count": 4, "window_days": 30, "peak_year": {"date": "2026-06-01", "amount": 200000},
                    "recent": {"date": "2026-12-01", "amount": 185000}}}
        self.con.execute("INSERT INTO profile_complexes (kb_no, filter_step, match_status, molit_names, basis) VALUES ('k1','ok','ok','[\"가상A\"]',?)",
                         (json.dumps(b),))
        self.con.execute("INSERT INTO profile_complexes (kb_no, filter_step, match_status, molit_names, basis) VALUES ('k2','ok','check','[]','{}')")
        self.con.commit()
        with mock.patch.object(S, "load_config", lambda: json.loads(json.dumps(BASE))):
            self.rid, _ = S._open_round(self.con, self.cfg, False, condition="x")
        mk = lambda price, uid, tenant=False: dict(unit_id=uid, price=price, price_max=price, excl_area=59.9, type_name="59A", tenant=tenant,
                                                   check=False, low=False, dong="101", floor_text="5/20", floor=5, direction="SS",
                                                   rep_article_no=uid, article_nos=[uid], exposure_date="2026-12-01", area_label="59",
                                                   entrance=None, struct_check=False)
        c1 = {"naver_no": "901", "kb_no": "k1"}
        c2 = {"naver_no": "902", "kb_no": "k2"}
        S.save_result(self.con, self.rid, c1, "ok", 3, 1.0, 4, [mk(172000, "a1"), mk(175000, "a2", True), mk(178000, "a3"), mk(165000, "a4")], "")
        S.save_result(self.con, self.rid, c2, "ok", 2, 1.0, 1, [mk(176000, "b1")], "")

    def tearDown(self):
        self.con.close()
        self.p.stop()
        self.tmp.cleanup()

    def test_payload_groups(self):
        with mock.patch.object(S, "load_config", lambda: json.loads(json.dumps(BASE))), \
                mock.patch.object(P, "basis_rule_text", lambda *a: "규칙"):
            d = P._payload(self.cfg, self.con)
        self.assertEqual([r["name"] for r in d["complexes"]], ["가상A"])
        r = d["complexes"][0]
        self.assertEqual((r["count"], r["min_price"], r["tenant_min_price"]), (2, 172000, 175000))
        self.assertAlmostEqual(r["min_pct"], (172000 / 195000 - 1) * 100)
        self.assertEqual([u["rep_article_no"] for u in r["units"]], ["a1", "a2"])
        self.assertEqual([(u["name"], u["reason"], u["count"]) for u in d["undecided"]], [("가상B", "매칭 확인 필요", 1)])
        self.assertEqual([(r["name"], r["kind"], r["reason"], r["gap"], [u["rep_article_no"] for u in r["units"]]) for r in d["near"]],
                         [("가상A", "가", "하락률 부족", "하락률 1.3%p 부족", ["a3"])])
        self.assertEqual(d["complexes"][0]["basis_kind"], "peak")

    def test_fallback_basis_and_over_range(self):
        b = {"59": {"status": "fallback", "avg": 210000, "count": 3, "avg_trades": [{"date": "2026-09-01", "amount": 212000, "floor": 9}]}}
        self.con.execute("UPDATE profile_complexes SET match_status='ok', molit_names='[\"가상B\"]', basis=? WHERE kb_no='k2'", (json.dumps(b),))
        S.save_result(self.con, self.rid, {"naver_no": "902", "kb_no": "k2"}, "ok", 2, 1.0, 2,
                      [dict(unit_id="b1", price=176000, price_max=176000, excl_area=59.91, type_name="59.91B", tenant=False, check=False, low=False,
                            dong="1", floor_text="3/9", floor=3, direction="SS", rep_article_no="b1", article_nos=["b1"], exposure_date=None,
                            area_label="59", entrance=None, struct_check=False),
                       dict(unit_id="b2", price=184000, price_max=184000, excl_area=59.78, type_name="59.78A", tenant=False, check=False, low=False,
                            dong="2", floor_text="7/9", floor=7, direction="SS", rep_article_no="b2", article_nos=["b2"], exposure_date=None,
                            area_label="59", entrance=None, struct_check=False)], "")
        with mock.patch.object(S, "load_config", lambda: json.loads(json.dumps(BASE))), \
                mock.patch.object(P, "basis_rule_text", lambda *a: "규칙"):
            d = P._payload(self.cfg, self.con)
        r = [x for x in d["complexes"] if x["name"] == "가상B"][0]
        self.assertEqual((r["basis_kind"], r["basis"], [u["rep_article_no"] for u in r["units"]]), ("fallback", 210000, ["b1"]))
        self.assertEqual(P._basis_cell(r), "21.00 보조")
        nb = [x for x in d["near"] if x["kind"] == "나"]
        self.assertEqual([(x["name"], x["gap"], x["units"][0]["type_name"]) for x in nb], [("가상B", "호가 4천만원 초과", "59.78A")])
        tabs = P._sheet_values(self.cfg, d)
        self.assertEqual(tuple(tabs), P.SHEET_TABS)
        self.assertIn("59.78A (전용 59.78㎡)", tabs["아깝게 미달"][1:][-1])
        self.assertTrue(any("2026-09-01 9층 21.20억" in str(c) for c in tabs["후보 단지"][1]))

    def test_sorted_by_pct_ascending(self):
        b = {"59": {"status": "ok", "avg": 200000, "count": 3}}
        self.con.execute("UPDATE profile_complexes SET match_status='ok', molit_names='[\"가상B\"]', basis=? WHERE kb_no='k2'", (json.dumps(b),))
        self.con.commit()
        with mock.patch.object(S, "load_config", lambda: json.loads(json.dumps(BASE))), \
                mock.patch.object(P, "basis_rule_text", lambda *a: "규칙"):
            d = P._payload(self.cfg, self.con)
        self.assertEqual([r["name"] for r in d["complexes"]], ["가상B", "가상A"])
        self.assertLess(d["complexes"][0]["min_pct"], d["complexes"][1]["min_pct"])

    def test_fixed_list_and_kb_filter_off(self):
        c = dict(self.cfg, kb_filter=False)
        self.assertEqual(P.stage_for(c, 1500, "2018-01-01", {"59": {"mid": 300000}})[:2], ("keep", "ok"))
        self.assertEqual(P.stage_for(self.cfg, 1500, "2018-01-01", {"59": {"mid": 300000}})[:2], ("drop", "kb"))
        self.con.execute("INSERT INTO scan_complexes (kb_no, lawd_cd, name, households, stage) VALUES ('k3','11111','가상C',900,'drop')")
        self.con.execute("INSERT INTO scan_complexes (kb_no, lawd_cd, name, households, stage) VALUES ('k4','11111','가상D',2000,'drop')")
        self.con.execute("INSERT INTO profile_complexes (kb_no, approval_date, filter_step) VALUES ('k3','2020-01-01','households')")
        self.con.execute("INSERT INTO profile_complexes (kb_no, approval_date, filter_step) VALUES ('k4','2010-01-01','approval')")
        self.con.execute("UPDATE profile_complexes SET approval_date='2019-01-01' WHERE kb_no IN ('k1','k2')")
        self.con.commit()
        self.assertEqual(P.save_fixed(self.con, self.cfg, "2026-12-23"), 2)
        self.assertEqual([(r["name"], r["selected_on"]) for r in P.fixed_rows(self.con)], [("가상A", "2026-12-23"), ("가상B", "2026-12-23")])
        with mock.patch.object(S, "load_config", lambda: json.loads(json.dumps(BASE))), \
                mock.patch.object(P, "basis_rule_text", lambda *a: "규칙"):
            d = P._payload(self.cfg, self.con)
        self.assertEqual([(f["name"], f["min_price"]) for f in d["fixed"]], [("가상A", 165000), ("가상B", 176000)])
        self.assertEqual(d["fixed_selected_on"], "2026-12-23")
        self.assertIn("고정 단지 목록 2곳", str(P._sheet_values(self.cfg, d)["조건·기준"]))

    def test_fixed_list_empty_does_not_reselect(self):
        c = dict(self.cfg, fixed_list=True)
        with mock.patch.object(P, "load_profile", lambda n: c), mock.patch.object(P, "_run_kb", side_effect=AssertionError("전체 훑기")), \
                mock.patch.dict(sys.modules, {"realestate_kb": mock.MagicMock()}):
            with self.assertRaises(P.ProfileError):
                P.run_kb("t")

    def test_unit_diff_week_over_week(self):
        with self.con:
            self.con.execute("UPDATE scan_rounds SET status='done', finished_at='2026-12-19T10:20:00' WHERE id=?", (self.rid,))
        with mock.patch.object(S, "load_config", lambda: json.loads(json.dumps(BASE))):
            r2, _ = S._open_round(self.con, self.cfg, True, condition="x")
        mk = lambda price, uid, fl: dict(unit_id=uid, price=price, price_max=price, excl_area=59.9, type_name="59A", tenant=False, check=False, low=False,
                                         dong="101", floor_text=fl, floor=5, direction="SS", rep_article_no=uid, article_nos=[uid],
                                         exposure_date=None, area_label="59", entrance=None, struct_check=False)
        S.save_result(self.con, r2, {"naver_no": "901", "kb_no": "k1"}, "ok", 3, 1.0, 3,
                      [mk(172000, "x1", "5/20"), mk(175000, "x2", "4/20"), mk(179000, "a9", "9/20")], "")
        S.save_result(self.con, r2, {"naver_no": "902", "kb_no": "k2"}, "failed", 1, 1.0, 0, [], "x")
        d = P.unit_diff(self.con, self.cfg, r2)
        self.assertEqual(d["prev"], self.rid)
        self.assertEqual([u["unit_id"] for u in d["new"]], ["a9"])
        self.assertEqual(sorted(u["unit_id"] for u in d["removed"]), ["a3", "a4"])
        self.assertEqual(d["changed"], [])
        self.assertEqual((d["relisted"], [u["unit_id"] for u in d["relisted_units"]]), (1, ["x2"]))
        self.assertIn("재등록 추정 1", P.diff_text({"diff": d}))
        info = P._sheet_values(self.cfg, {"complexes": [], "near": [], "undecided": [], "all_rows": [], "round": {}, "condition_text": "",
                                          "basis_rule": "", "diff": d})["조건·기준"]
        lines = [r for r in info if r and r[0] in ("새로 들어옴", "빠짐", "호가 바뀜", "재등록 추정")]
        self.assertEqual([r[0] for r in lines], ["새로 들어옴", "빠짐", "빠짐", "재등록 추정"])
        self.assertEqual(lines[-1][1], "1건")

    def test_match_units_by_content(self):
        u = lambda uid, dong, fl, price, d="SS", t="59A": {"naver_no": "9", "unit_id": uid, "dong": dong, "type_name": t, "excl_area": 59.9,
                                                           "direction": d, "floor_text": fl, "floor": None, "price": price}
        old = [u("a1", "101", "5/20", 172000), u("b1", "116", "중/8", 198000), u("c1", "102", "7/20", 180000), u("d1", "103", "2/20", 190000),
               u("e1", "104", "3/20", 175000), u("e2", "104", "3/20", 175000), u("g1", "105", "고/20", 181000)]
        cur = [u("a2", "101", "5/20", 172000), u("b2", "116", "저/8", 198000), u("c2", "102", "7/20", 178000), u("f1", "106", "8/20", 177000),
               u("e3", "104", "3/20", 175000), u("e4", "104", "3/20", 175000), u("e5", "104", "3/20", 175000), u("g2", "105", "고/20", 181000, d="WW")]
        m = P.match_units(old, cur)
        self.assertEqual(sorted((o["unit_id"], c["unit_id"]) for o, c in m["same"]), [("a1", "a2"), ("e1", "e3"), ("e2", "e4")])
        self.assertEqual([(o["unit_id"], c["unit_id"]) for o, c in m["relisted"]], [("b1", "b2")])
        self.assertEqual([(o["price"], c["price"]) for o, c in m["changed"]], [(180000, 178000)])
        self.assertEqual(sorted(x["unit_id"] for x in m["new"]), ["e5", "f1", "g2"])
        self.assertEqual(sorted(x["unit_id"] for x in m["removed"]), ["d1", "g1"])

    def test_year_max_payload_and_sheet(self):
        c = dict(self.cfg, basis_mode="year_max", basis_from="2026-01-01", basis_fallback_top_n=3)
        b = {"59": {"status": "ok", "kind": "year_max", "avg": 195000, "count": 7,
                    "max_trade": {"date": "2026-10-15", "amount": 195000, "floor": 4, "registered": False},
                    "ref": {"status": "fallback", "avg": 190000, "kind": "fallback", "count": 3,
                            "avg_trades": [{"date": "2026-09-01", "amount": 191000, "floor": 9}]}}}
        self.con.execute("UPDATE profile_complexes SET basis=? WHERE kb_no='k1'", (json.dumps(b),))
        self.con.commit()
        with mock.patch.object(S, "load_config", lambda: json.loads(json.dumps(BASE))), \
                mock.patch.object(P, "basis_rule_text", lambda *a: "규칙"), mock.patch.object(P, "ref_label", lambda *a: "1~9월 고점 평균가"):
            d = P._payload(c, self.con)
        r = d["complexes"][0]
        self.assertEqual((d["basis_mode"], r["basis_kind"], r["basis"], r["basis_trade"]["registered"], r["ref_basis"], r["ref_kind"]),
                         ("year_max", "year_max", 195000, False, 190000, "fallback"))
        self.assertAlmostEqual(r["ref_min_pct"], (172000 / 190000 - 1) * 100)
        self.assertEqual([u["rep_article_no"] for u in r["units"]], ["a1", "a2"])
        tabs = P._sheet_values(c, d)
        h = tabs["후보 단지"][0]
        row = dict(zip(h, tabs["후보 단지"][1]))
        self.assertEqual((row["기준가(억)"], row["기준가 거래(계약일 층)"], row["등기"], row["참고: 1~9월 고점 평균가(억)"]),
                         (19.5, "2026-10-15 4층 등기 전", "등기 전", "19.00 보조"))
        self.assertNotIn("기준가 거래 건수", h)
        self.assertEqual(len(tabs["충족 매물"][0]), len(tabs["충족 매물"][1]))
        self.assertEqual(len(tabs["아깝게 미달"][0]), len(tabs["아깝게 미달"][1]))
        self.assertTrue(any("참고: 1~9월 고점 평균가에 보조 기준" in str(x) for x in tabs["조건·기준"]))
        self.assertIn("기준가(2026년 최고가) 대비 -10% 이상", P.condition_text(c))

    def test_peak_mode_output_unchanged(self):
        self.assertEqual((self.cfg["basis_mode"], self.cfg["basis_from"]), ("peak_avg", None))
        self.assertEqual(P.condition_text(self.cfg), "가상 · 1,000세대 이상 · 준공 2016년 이후 · 59㎡ 17~18억 · 기준가 대비 -10% 이상")
        with mock.patch.object(S, "load_config", lambda: json.loads(json.dumps(BASE))), \
                mock.patch.object(P, "basis_rule_text", lambda *a: "규칙"):
            d = P._payload(self.cfg, self.con)
        tabs = P._sheet_values(self.cfg, d)
        self.assertEqual(tabs["후보 단지"][0], ["구", "동", "단지명", "세대수", "준공연도", "KB 일반가(억)", "기준가(억)", "기준가 거래 건수",
                                              "2026년 최고가(억)", "최고가 계약월", "충족 매물 수", "최저 호가(억)", "기준가 대비(%)",
                                              "세 낀 매물 최저 호가(억)", "최근 실거래(억)", "최근 실거래 일자", "네이버 단지 링크",
                                              "보조 기준에 쓴 거래(계약일 층 금액)"])
        self.assertEqual(len(tabs["충족 매물"][0]), 13)
        self.assertEqual(len(tabs["아깝게 미달"][0]), 16)
        self.assertIsNone(d["ref_label"])
        with self.assertRaises(P.ProfileError):
            bad = json.loads(json.dumps(BASE))
            bad["profiles"]["t"]["basis_mode"] = "year_max"
            with mock.patch.object(S, "load_config", lambda: bad):
                P.load_profile("t")

    def test_failed_week_keeps_sheet(self):
        with self.con:
            self.con.execute("UPDATE scan_rounds SET status='blocked', message='403' WHERE id=?", (self.rid,))
        sent, lines = [], []
        import types
        fake_t = types.SimpleNamespace(tg_send=sent.append, load_config=lambda: {}, DB_PATH=":memory:")
        cfg = dict(self.cfg, sheet_env="TEST_SHEET_ID")
        with mock.patch.object(P, "load_profile", lambda n: cfg), mock.patch.object(P, "connect", lambda n: self.con), \
                mock.patch.object(P, "refresh_basis", lambda *a: 0), mock.patch.object(P, "basis_rule_text", lambda *a: "규칙"), \
                mock.patch.object(P, "write_sheet", side_effect=AssertionError("시트 덮어씀")), \
                mock.patch.object(P, "write_failure_line", lambda cfg, when, reason: lines.append(reason)), \
                mock.patch.dict(sys.modules, {"realestate_trades": fake_t}):
            rc = P.run_report("t")
        self.assertEqual(rc, 1)
        self.assertEqual(len(sent), 1)
        self.assertIn("스캔 실패", sent[0])
        self.assertEqual(lines, ["회차 상태 blocked: 403"])

    def test_default_db_untouched(self):
        self.assertNotEqual(P.db_path("t"), S.DB_PATH)
        self.assertTrue(P.db_path("t").startswith(self.tmp.name))


MINP = {
    "districts": {"11111": "가상구", "33333": "다상구"}, "min_households": 1000, "judge_mode": "min_price", "entrance_check": True,
    "areas": [{"label": "59", "price_min_eok": 19, "price_max_eok": 21, "kb_min_eok": 17, "kb_max_eok": 26},
              {"label": "84", "price_min_eok": 19, "price_max_eok": 21, "kb_min_eok": 17, "kb_max_eok": 26}],
    "approval_by_district": {"11111": "2014-01-01"},
    "legal_dongs": {"allow": {"11111": ["가1동", "가2동"], "33333": ["*"]}, "deny": {"11111": ["가9동"], "33333": ["다9동"]}},
    "exclude_names": ["가상공공"], "public_keywords": ["LH", "보금자리"], "card_merge": True, "card_tag": "19~21억",
    "unhide_if_matched": ["가상A"], "title": "최저 호가 시험",
}


def minprof():
    base = json.loads(json.dumps(BASE))
    base["profiles"]["m"] = json.loads(json.dumps(MINP))
    with mock.patch.object(S, "load_config", lambda: base):
        return P.load_profile("m")


class MinPriceStageTest(unittest.TestCase):
    def info(self, **k):
        d = {"hh": 1500, "dong": "가1동", "name": "가상A", "entrance": "계단식", "lawd": "11111", "approval": "2018-03-01"}
        d.update(k)
        return d

    def test_filters_in_order(self):
        c = minprof()
        st = lambda **k: P.stage_min(c, self.info(**k), None)[:2]
        self.assertEqual(st(hh=900), ("drop", "households"))
        self.assertEqual(st(name="가상공공"), ("drop", "public_known"))
        self.assertEqual(st(name="가상LH1단지"), ("drop", "public_suspect"))
        self.assertEqual(st(dong="가9동"), ("drop", "location"))
        self.assertEqual(st(entrance="복도식"), ("drop", "entrance"))
        self.assertEqual(st(), ("keep", "pre"))
        self.assertEqual(P.stage_min(c, self.info(dong="가5동"), None)[3]["location"], "check")
        self.assertTrue(P.stage_min(c, self.info(approval="2013-12-31"), None)[3]["community"])
        self.assertTrue(P.stage_min(c, self.info(approval=None), None)[3]["community"])
        self.assertFalse(P.stage_min(c, self.info(lawd="33333", dong="다1동", approval="1999-01-01"), None)[3]["community"])
        self.assertEqual(P.location_of(c, "33333", "다1동"), "ok")
        self.assertEqual(P.location_of(c, "33333", "다9동"), "deny")

    def test_kb_filter_either_area(self):
        c = minprof()
        st, step, _, fl = P.stage_min(c, self.info(), {"59": {"mid": 160000}, "84": {"mid": 250000}})
        self.assertEqual((st, step, fl["labels"]), ("keep", "ok", ["84"]))
        st, step, _, fl = P.stage_min(c, self.info(), {"59": {"mid": 160000}, "84": {"mid": 270000}})
        self.assertEqual((st, step), ("drop", "kb"))
        st, step, _, fl = P.stage_min(c, self.info(), {"84": {"mid": None}})
        self.assertEqual((st, fl["labels"]), ("keep", ["84"]))

    def test_judge_min(self):
        c = minprof()
        a = c["areas"][0]
        self.assertEqual(P.judge_min(c, a, [190000, 230000])[0], "ok")
        self.assertEqual(P.judge_min(c, a, [210000])[0], "ok")
        self.assertEqual(P.judge_min(c, a, [185000, 195000])[:2], ("near", "가"))
        self.assertEqual(P.judge_min(c, a, [185000, 215000])[0], "out")
        self.assertEqual(P.judge_min(c, a, [214000])[:2], ("near", "나"))
        self.assertEqual(P.judge_min(c, a, [215001])[0], "out")
        self.assertEqual(P.judge_min(c, a, [])[0], "none")

    def test_other_profiles_unchanged_by_new_options(self):
        c = prof()
        self.assertEqual((c["judge_mode"], c["entrance_check"], c["card_merge"], c["legal_dongs"]), ("basis", False, False, None))
        self.assertNotIn("최저 호가", P.condition_text(c))


class MinPricePayloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = mock.patch.object(S, "CACHE_DIR", self.tmp.name)
        self.p.start()
        self.cfg = minprof()
        self.con = P.connect("m")
        rows = [("k1", "11111", "가1동", "가상A", 1500, 2018, "901", '{"59": {"mid": 200000}, "84": {"mid": 240000}}', '["59", "84"]', "keep", "계단식",
                 {"location": "ok", "community": False}),
                ("k2", "11111", "가5동", "가상B", 1200, 2016, "902", '{"84": {"mid": 210000}}', '["84"]', "keep", "계단식, 복도식",
                 {"location": "check", "community": False}),
                ("k3", "11111", "가2동", "가상C", 2000, 2005, "903", '{"59": {"mid": 200000}}', '["59"]', "keep", "계단식",
                 {"location": "ok", "community": True}),
                ("k4", "33333", "다1동", "가상보금자리", 1100, 2012, None, None, "[]", "drop", None, {})]
        for r in rows:
            self.con.execute("""INSERT INTO scan_complexes (kb_no, lawd_cd, dong_name, name, households, build_year, naver_no, kb_prices, labels, stage, entrance,
                                stage_note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", r[:11] + ("공공택지 의심(보금자리)" if r[0] == "k4" else "",))
            step = "public_suspect" if r[0] == "k4" else "ok"
            self.con.execute("INSERT INTO profile_complexes (kb_no, filter_step, flags) VALUES (?,?,?)", (r[0], step, json.dumps(r[11])))
        self.con.commit()
        with mock.patch.object(S, "load_config", lambda: json.loads(json.dumps(BASE))):
            self.rid, _ = S._open_round(self.con, self.cfg, False, condition="x")
        mk = lambda price, uid, label, low=False, tenant=False, sc=False: dict(
            unit_id=uid, price=price, price_max=price, excl_area=59.9 if label == "59" else 84.9, type_name=label + "A", tenant=tenant, check=False,
            low=low, dong="101", floor_text="2/20" if low else "9/20", floor=2 if low else 9, direction="SS", rep_article_no=uid, article_nos=[uid],
            exposure_date=None, area_label=label, entrance="계단식", struct_check=sc)
        S.save_result(self.con, self.rid, {"naver_no": "901", "kb_no": "k1"}, "ok", 3, 1.0, 3,
                      [mk(195000, "a1", "59", low=True), mk(205000, "a2", "59", tenant=True), mk(225000, "a3", "84")], "")
        S.save_result(self.con, self.rid, {"naver_no": "902", "kb_no": "k2"}, "ok", 3, 1.0, 2, [mk(185000, "b1", "84", sc=True), mk(200000, "b2", "84")], "")
        S.save_result(self.con, self.rid, {"naver_no": "903", "kb_no": "k3"}, "ok", 3, 1.0, 1, [mk(199000, "c1", "59")], "")
        with self.con:
            self.con.execute("UPDATE scan_rounds SET status='done', finished_at='2026-12-28T15:00:00' WHERE id=?", (self.rid,))

    def tearDown(self):
        self.con.close()
        self.p.stop()
        self.tmp.cleanup()

    def test_payload_lists(self):
        d = P.payload_min(self.cfg, self.con)
        self.assertEqual([(r["name"], r["area_label"], r["min_price"], r["low_min"], r["tenant_min_price"]) for r in d["complexes"]],
                         [("가상A", "59", 195000, True, 205000)])
        self.assertEqual([(r["name"], r["area_label"], r["kind"]) for r in d["near"]], [("가상B", "84", "가")])
        self.assertTrue(d["near"][0]["struct_check"] and d["near"][0]["loc_check"])
        self.assertEqual([(r["name"], r["verdict"]) for r in d["community"]], [("가상C", "ok")])
        self.assertEqual([r["name"] for r in d["public_suspect"]], ["가상보금자리"])
        self.assertEqual(d["funnel"]["가상구"]["satisfied"], 1)
        self.assertEqual(d["funnel"]["가상구"]["community"], 1)
        self.assertNotIn("가상A", [r["name"] for r in d["near"]])

    def test_card_rows_and_unhide(self):
        with mock.patch.object(P, "load_profile", lambda n: self.cfg):
            cr = P.card_rows("m")
        self.assertEqual((cr["tag"], [r["name"] for r in cr["rows"]]), ("19~21억", ["가상A"]))
        hp = os.path.join(self.tmp.name, "hidden.json")
        S._write_json(hp, {"complexes": {"901": {"name": "가상A"}, "999": {"name": "다른"}}})
        self.assertEqual(P.unhide_matched(self.cfg, P.payload_min(self.cfg, self.con), hp), ["가상A"])
        self.assertEqual(list(S._read_json(hp, {})["complexes"]), ["999"])
        self.assertEqual(P.unhide_matched(self.cfg, {"complexes": []}, hp), [])
        self.assertIn("19~21억", P.summary_text_min(self.cfg, P.payload_min(self.cfg, self.con), ["가상A"]))

    def test_report_skips_sheet_and_basis(self):
        sent = []
        import types
        fake_t = types.SimpleNamespace(tg_send=sent.append, load_config=lambda: {}, DB_PATH=":memory:")
        with mock.patch.object(P, "load_profile", lambda n: self.cfg), mock.patch.object(P, "connect", lambda n: self.con), \
                mock.patch.object(P, "refresh_basis", side_effect=AssertionError("기준가 계산")), \
                mock.patch.object(P, "write_sheet", side_effect=AssertionError("시트")), \
                mock.patch.object(P, "unhide_matched", lambda *a: []), \
                mock.patch.dict(sys.modules, {"realestate_trades": fake_t}):
            self.assertEqual(P.run_report("m"), 0)
        self.assertEqual(len(sent), 1)
        self.assertIn("충족 1곳", sent[0])


if __name__ == "__main__":
    unittest.main()
