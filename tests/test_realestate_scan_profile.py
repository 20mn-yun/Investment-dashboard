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
        mk = lambda price, uid: dict(unit_id=uid, price=price, price_max=price, excl_area=59.9, type_name="59A", tenant=False, check=False, low=False,
                                     dong="101", floor_text="5/20", floor=5, direction="SS", rep_article_no=uid, article_nos=[uid],
                                     exposure_date=None, area_label="59", entrance=None, struct_check=False)
        S.save_result(self.con, r2, {"naver_no": "901", "kb_no": "k1"}, "ok", 3, 1.0, 3, [mk(170000, "a1"), mk(175000, "a2"), mk(179000, "a9")], "")
        S.save_result(self.con, r2, {"naver_no": "902", "kb_no": "k2"}, "failed", 1, 1.0, 0, [], "x")
        d = P.unit_diff(self.con, self.cfg, r2)
        self.assertEqual(d["prev"], self.rid)
        self.assertEqual([u["unit_id"] for u in d["new"]], ["a9"])
        self.assertEqual(sorted(u["unit_id"] for u in d["removed"]), ["a3", "a4"])
        self.assertEqual([(u["unit_id"], u["prev_price"], u["price"]) for u in d["changed"]], [("a1", 172000, 170000)])

    def test_failed_week_keeps_sheet(self):
        with self.con:
            self.con.execute("UPDATE scan_rounds SET status='blocked', message='403' WHERE id=?", (self.rid,))
        sent, lines = [], []
        import types
        fake_t = types.SimpleNamespace(tg_send=sent.append, load_config=lambda: {}, DB_PATH=":memory:")
        with mock.patch.object(P, "load_profile", lambda n: self.cfg), mock.patch.object(P, "connect", lambda n: self.con), \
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


if __name__ == "__main__":
    unittest.main()
