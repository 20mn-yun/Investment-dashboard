"""매물 추적 등급(🟡 -10%·🔴 -15%·🟣 -20%)·알림 기준(alert_min_discount)·지정가(🚨)와의 관계·단지 순서 시험.
실제 네이버·KB·국토부·텔레그램·운영 DB 는 쓰지 않는다(임시 폴더, 가짜 수집기, 가짜 발송).

실행: python3 -m unittest discover -s tests -p 'test_realestate*.py'
"""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import realestate_listings as L
try:
    import realestate_tracker as T
except ImportError:
    T = None
from test_realestate_designated import Base, FakeFinLand, item, A, B

D = {"10": 225000, "15": 212500, "20": 200000}


class LevelBoundaryTest(unittest.TestCase):
    def check(self, fn):
        for price, want in ((225000, 1), (225001, 0), (224999, 1), (212500, 2), (212501, 1), (212499, 2),
                            (200000, 3), (200001, 2), (199999, 3), (150000, 3), (260000, 0)):
            self.assertEqual(fn(price), want, price)

    def test_listings_grade(self):
        barea = {"target": {"amount": 250000, "discounts": D}}
        self.check(lambda p: L.grade(p, barea)[0])

    def test_tracker_level(self):
        if T is None:
            self.skipTest("대시보드 파이썬에서만")
        target = {"amount": 250000, "status": "ok", "discounts": D}
        self.check(lambda p: T._level(p, target))

    def test_summary_without_20_never_purple(self):
        d = {"10": 225000, "15": 212500}
        self.assertEqual(L.grade(150000, {"target": {"amount": 250000, "discounts": d}})[0], 2)
        if T is None:
            return
        self.assertEqual(T._level(150000, {"amount": 250000, "discounts": d}), 2)
        self.assertEqual(L.level_of(150000, {}), 0)

    def test_no_basis(self):
        self.assertEqual(L.grade(100000, None), (0, None))
        if T is not None:
            self.assertIsNone(T._level(100000, {"status": "none"}))

    def test_min_alert_level(self):
        self.assertEqual(L.min_alert_level({}), 2)
        self.assertEqual(L.min_alert_level({"alert_min_discount": 0.15}), 2)
        self.assertEqual(L.min_alert_level({"alert_min_discount": 0.10}), 1)
        self.assertEqual(L.min_alert_level({"alert_min_discount": 0.20}), 3)
        self.assertEqual(L.min_alert_level({"alert_min_discount": "x"}), 2)


def grp(no, price, excl=84.9, dong="101", floor=7):
    return {"article_nos": [str(no)], "rep_article_no": str(no), "excl_area": excl, "price": price, "realtor_count": 1,
            "dong": dong, "floor": floor}


class JudgeTest(unittest.TestCase):
    cx = {"key": "k", "areas": [{"label": "84", "excl_min": 84.0, "excl_max": 85.0}], "filters": {}}
    base = {"complexes": [{"key": "k", "areas": [{"label": "84", "target": {"amount": 250000, "discounts": D}}]}]}

    def one(self, price, old=None, min_level=2):
        units = {"u1": old} if old else {}
        by_article = {"1": "u1"} if old else {}
        return L.judge(self.cx, [grp(1, price)], units, by_article, self.base, min_level)[0]

    def test_yellow_no_alert(self):
        j = self.one(220000)
        self.assertEqual(j["level"], 1)
        self.assertFalse(j["notify"])
        self.assertTrue(self.one(220000, min_level=1)["notify"])

    def test_red_and_purple_new(self):
        self.assertTrue(self.one(212500)["notify"])
        self.assertEqual(self.one(200000)["level"], 3)
        self.assertTrue(self.one(200000)["notify"])

    def test_old_yellow_level_then_red(self):
        old = {"price": 220000, "alert_level": 1, "active": 1, "history": [], "alert_price": 220000}
        j = self.one(212000, old)
        self.assertEqual((j["level"], j["kind"], j["notify"]), (2, "price_down", True))

    def test_red_then_cut_to_purple(self):
        old = {"price": 210000, "alert_level": 2, "active": 1, "history": [], "alert_price": 210000}
        j = self.one(199000, old)
        self.assertEqual((j["level"], j["notify"]), (3, True))

    def test_deploy_same_price_already_below_20_no_alert(self):
        old = {"price": 199000, "alert_level": 2, "active": 1, "history": [], "alert_price": 199000}
        self.assertFalse(self.one(199000, old)["notify"])
        gone = dict(old, active=0)
        self.assertFalse(self.one(199000, gone)["notify"])

    def test_reactivated_after_yellow_alert_notifies_red(self):
        old = {"price": 212000, "alert_level": 1, "active": 0, "history": [], "alert_price": 220000}
        self.assertTrue(self.one(212000, old)["notify"])


class TierRunTest(Base):
    def setUp(self):
        super().setUp()
        self.cfg["alert_min_discount"] = 0.15
        self.set_designated(23)
        self.write_baseline(D)
        FakeFinLand.data["1001"] = [item(11, "101", 5, "SS", 260000, excl=59.9), item(12, "102", 8, "SS", 260000)]
        FakeFinLand.data["1002"] = [item(21, "201", 4, "SS", 260000, cx="1002")]
        self.run_full()

    def write_baseline(self, disc):
        base = {"complexes": [{"key": k, "areas": [{"label": lb, "period": {"status": "ok", "avg": {"status": "ok", "avg": 250000},
                                                                             "max": {"amount": 270000}},
                                                    "target": {"amount": 250000, "discounts": dict(disc)}}
                                                   for lb in ("59", "84")]} for k in (A, B)]}
        with open(L.BASELINE_PATH, "w") as f:
            json.dump(base, f)

    def tiers(self):
        return [t for t in self.sent if t.startswith("[부동산]") and any(x in t for x in ("🟡", "🔴", "🟣"))]

    def test_designated_only(self):
        FakeFinLand.data["1001"] = [item(31, "103", 9, "SS", 228000)]
        self.run_full()
        self.assertEqual(len(self.alerts()), 1)
        head = self.alerts()[0].splitlines()[0]
        self.assertNotIn("🔴", head)
        self.assertNotIn("🟣", head)
        self.assertNotIn("🟡", head)
        self.assertEqual(self.tiers(), [])

    def test_designated_and_yellow(self):
        FakeFinLand.data["1001"] = [item(32, "103", 9, "SS", 220000)]
        self.run_targets()
        self.assertEqual(len(self.alerts()), 1)
        self.assertNotIn("🟡", self.alerts()[0].splitlines()[0])
        self.run_full()
        self.assertEqual(self.sent, [])

    def test_designated_and_red_one_message(self):
        FakeFinLand.data["1001"] = [item(33, "103", 9, "SS", 210000)]
        self.run_full()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("🔴 -15% 이하", self.alerts()[0].splitlines()[0])
        self.assertEqual(self.db("SELECT alert_level FROM listings WHERE unit_id='naver-33'"), [(2,)])

    def test_designated_and_purple_one_message(self):
        FakeFinLand.data["1001"] = [item(34, "103", 9, "SS", 199000)]
        self.run_targets()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("🟣 -20% 이하", self.alerts()[0].splitlines()[0])
        self.run_full()
        self.assertEqual(self.sent, [])

    def test_designated_then_cut_red_to_purple(self):
        FakeFinLand.data["1001"] = [item(35, "103", 9, "SS", 210000)]
        self.run_full()
        self.assertEqual(len(self.sent), 1)
        FakeFinLand.data["1001"] = [item(35, "103", 9, "SS", 199000)]
        self.run_full()
        self.assertEqual(len(self.sent), 1)
        msg = self.alerts()[0]
        self.assertIn("🟣 -20% 이하", msg.splitlines()[0])
        self.assertIn("19.9억", msg)
        self.assertIn("가격 인하", msg)
        self.assertEqual(self.tiers(), [])

    def test_morning_run_keeps_evening_red(self):
        FakeFinLand.data["1002"] = [item(41, "202", 9, "SS", 210000, cx="1002")]
        FakeFinLand.data["1001"] = [item(42, "104", 9, "SS", 210000, excl=59.9)]
        self.run_targets()
        self.assertEqual(self.sent, [])
        self.run_full()
        tiers = self.tiers()
        self.assertEqual(len(tiers), 2)
        self.assertTrue(all("🔴" in t for t in tiers))

    def test_red_then_purple_without_designated(self):
        FakeFinLand.data["1002"] = [item(43, "203", 9, "SS", 210000, cx="1002")]
        self.run_full()
        self.assertEqual(len(self.tiers()), 1)
        self.assertIn("🔴", self.tiers()[0])
        FakeFinLand.data["1002"] = [item(43, "203", 9, "SS", 199000, cx="1002")]
        self.run_full()
        self.assertEqual(len(self.tiers()), 1)
        self.assertIn("🟣", self.tiers()[0])

    def test_old_yellow_alert_level_then_red(self):
        self.cfg["alert_min_discount"] = 0.10
        self.write_cfg()
        FakeFinLand.data["1002"] = [item(44, "204", 9, "SS", 220000, cx="1002")]
        self.run_full()
        self.assertIn("🟡", self.tiers()[0])
        self.assertEqual(self.db("SELECT alert_level FROM listings WHERE unit_id='naver-44'"), [(1,)])
        self.cfg["alert_min_discount"] = 0.15
        self.write_cfg()
        FakeFinLand.data["1002"] = [item(44, "204", 9, "SS", 212000, cx="1002")]
        self.run_full()
        self.assertEqual(len(self.tiers()), 1)
        self.assertIn("🔴", self.tiers()[0])

    def test_deploy_does_not_realert_existing_below_20(self):
        self.write_baseline({"10": 225000, "15": 212500})
        FakeFinLand.data["1002"] = [item(45, "205", 9, "SS", 199000, cx="1002")]
        self.run_full()
        self.assertEqual(len(self.tiers()), 1)
        self.write_baseline(D)
        self.run_full()
        self.assertEqual(self.sent, [])

    def test_yellow_never_alerts(self):
        FakeFinLand.data["1002"] = [item(46, "206", 9, "SS", 220000, cx="1002")]
        self.run_full()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.db("SELECT alert_level FROM listings WHERE unit_id='naver-46'"), [(0,)])


class FirstRunSummaryTest(Base):
    def test_first_summary_only_red_purple(self):
        self.cfg["alert_min_discount"] = 0.15
        self.write_cfg()
        base = {"complexes": [{"key": B, "areas": [{"label": "84", "period": {"status": "ok", "avg": {"status": "ok", "avg": 250000},
                                                                               "max": {"amount": 270000}},
                                                     "target": {"amount": 250000, "discounts": D}}]}]}
        with open(L.BASELINE_PATH, "w") as f:
            json.dump(base, f)
        FakeFinLand.data["1002"] = [item(51, "201", 9, "SS", 220000, cx="1002"), item(52, "202", 9, "SS", 210000, cx="1002"),
                                    item(53, "203", 9, "SS", 199000, cx="1002")]
        self.run_full()
        summ = [t for t in self.sent if "매물 추적 시작" in t]
        self.assertEqual(len(summ), 1)
        self.assertIn("2건", summ[0].splitlines()[0])
        self.assertIn("🔴", summ[0])
        self.assertIn("🟣", summ[0])
        self.assertNotIn("🟡", summ[0])


class OrderTest(unittest.TestCase):
    def setUp(self):
        if T is None:
            self.skipTest("대시보드 파이썬에서만")

    def cx(self, key, lawd, umd=None, address=""):
        return {"key": key, "name": key, "lawd_cd": lawd, "umd_cd": umd, "address": address}

    def test_groups_and_others(self):
        cfg = {"complex_order": {"groups": [
            {"match": [{"lawd_cd": "11440"}]},
            {"match": [{"lawd_cd": "11590", "umd_cd": "10500", "dong": "흑석동"}]},
            {"match": [{"lawd_cd": "11710"}, {"lawd_cd": "11740", "umd_cd": "10600", "dong": "둔촌동"}]},
            {"match": [{"lawd_cd": "11200", "umd_cd": "11300", "dong": "옥수동"}]}]},
            "complexes": [
                self.cx("p1", "11710", "10700"), self.cx("m1", "11440", "10100"), self.cx("d1", "11740", "10600"),
                self.cx("h1", "11590", "10500"), self.cx("x1", "11590", "10100"), self.cx("p2", "11710", "10100"),
                self.cx("o1", "11200", "11300"), self.cx("s1", "11200", "10200"), self.cx("y1", "11170", "12900"),
                self.cx("z1", "11650", "10100"), self.cx("y2", "11170", "12900"), self.cx("m2", "11440", "10500"),
                self.cx("h2", "11590", None, "서울시 동작구 흑석동 1"), self.cx("o2", "11200", None, "서울시 성동구 옥수동 2")]}
        got = [c["key"] for c in T.ordered_complexes(cfg)]
        self.assertEqual(got, ["m1", "m2", "h1", "h2", "p1", "p2", "d1", "o1", "o2", "x1", "s1", "y1", "y2", "z1"])
        self.assertEqual([c["key"] for c in cfg["complexes"]][:3], ["p1", "m1", "d1"])

    def test_no_rules_keeps_config_order(self):
        cfg = {"complexes": [self.cx("b", "11710"), self.cx("a", "11440")]}
        self.assertEqual([c["key"] for c in T.ordered_complexes(cfg)], ["b", "a"])
        cfg["complex_order"] = {"groups": []}
        self.assertEqual([c["key"] for c in T.ordered_complexes(cfg)], ["b", "a"])


class SheetColumnsTest(unittest.TestCase):
    def test_basis_groups_match_head(self):
        try:
            import realestate_sheet as S
        except Exception as e:
            self.skipTest(f"시트 모듈 없음: {type(e).__name__}")
        self.assertEqual(sum(n for _, n in S.BASIS_GROUPS), len(S.BASIS_HEAD))
        self.assertEqual(S.grade_text(3, True), "🟣")
        self.assertEqual(S.BASIS_HEAD.count("-20%(억)"), 2)


if __name__ == "__main__":
    unittest.main()
