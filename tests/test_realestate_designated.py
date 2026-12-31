"""지정가(🚨) 알림 시험. 실제 네이버·텔레그램·운영 DB 는 쓰지 않는다(임시 폴더, 가짜 수집기, 가짜 발송).

실행: python3 -m unittest discover -s tests -p 'test_realestate*.py'
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import realestate_listings as L

A, B = "naver-1001", "naver-1002"


def item(no, dong, floor, direction, man, excl=84.9, desc="", total=25, cx="1001"):
    return {"representativeArticleInfo": {
        "articleNumber": str(no), "complexNumber": cx, "dongName": dong,
        "spaceInfo": {"exclusiveSpace": excl, "exclusiveSpaceName": "84A" if excl > 80 else "59A", "supplySpace": excl + 25},
        "articleDetail": {"floorInfo": f"{floor}/{total}", "direction": direction, "articleFeatureDescription": desc},
        "priceInfo": {"dealPrice": man * 10000},
        "verificationInfo": {"exposureStartDate": "2026-12-01", "articleConfirmDate": "2026-12-02"}}}


class FakeFinLand:
    instances = 0
    data = {}
    block = False
    asked = []

    def __init__(self, *a, **k):
        FakeFinLand.instances += 1
        self.requests = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def target_pyeong_types(self, cx):
        self.requests += 1
        FakeFinLand.asked.append((cx["naver_complex_no"], tuple(str(a["label"]) for a in cx["areas"])))
        return [str(a["label"]) for a in cx["areas"]]

    def sale_articles(self, no, types):
        self.requests += 1
        if FakeFinLand.block:
            raise L.BlockedError("차단 응답 HTTP 429: 시험")
        rows = FakeFinLand.data.get(no, [])
        return [r for r in rows if str(int(r["representativeArticleInfo"]["spaceInfo"]["exclusiveSpace"])) in types]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="re_designated_")
        self.saved = {k: getattr(L, k) for k in ("CONFIG_PATH", "CACHE_DIR", "DB_PATH", "BASELINE_PATH", "LISTINGS_SUMMARY_PATH",
                                                 "STATE_PATH", "LOCK_PATH", "FinLand", "tg_send")}
        L.CONFIG_PATH = os.path.join(self.tmp, "config.json")
        L.CACHE_DIR = self.tmp
        L.DB_PATH = os.path.join(self.tmp, "re.db")
        L.BASELINE_PATH = os.path.join(self.tmp, "baseline.json")
        L.LISTINGS_SUMMARY_PATH = os.path.join(self.tmp, "listings_summary.json")
        L.STATE_PATH = os.path.join(self.tmp, "state.json")
        L.LOCK_PATH = os.path.join(self.tmp, "lock")
        L.FinLand = FakeFinLand
        FakeFinLand.instances, FakeFinLand.data, FakeFinLand.block, FakeFinLand.asked = 0, {}, False, []
        self.sent = []
        self.send_ok = True

        def fake_send(text):
            self.sent.append(text)
            return self.send_ok
        L.tg_send = fake_send
        self.cfg = {
            "baselines": {"period": {"label": "2026년(1~9월)"}}, "low_floor_max": 3,
            "tenant_keywords": ["세안고"], "movein_keywords": ["입주"],
            "complexes": [
                {"key": A, "name": "가상단지A", "naver_complex_no": "1001",
                 "areas": [{"label": "59", "excl_min": 59.0, "excl_max": 60.0},
                           {"label": "84", "excl_min": 84.0, "excl_max": 85.0, "designated_eok": 20}],
                 "filters": {"min_floor": None, "exclude_dongs": []}},
                {"key": B, "name": "가상단지B", "naver_complex_no": "1002",
                 "areas": [{"label": "84", "excl_min": 84.0, "excl_max": 85.0}],
                 "filters": {"min_floor": None, "exclude_dongs": []}}]}
        self.write_cfg()
        base = {"complexes": [{"key": k, "areas": [{"label": lb, "period": {"status": "ok", "avg": {"status": "ok", "avg": 250000},
                                                                             "max": {"amount": 270000}},
                                                    "target": {"amount": 250000, "discounts": {"10": 225000, "15": 212500}}}
                                                   for lb in ("59", "84")]} for k in (A, B)]}
        with open(L.BASELINE_PATH, "w") as f:
            json.dump(base, f)

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(L, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_cfg(self):
        with open(L.CONFIG_PATH, "w") as f:
            json.dump(self.cfg, f, ensure_ascii=False)

    def set_designated(self, v):
        self.cfg["complexes"][0]["areas"][1]["designated_eok"] = v
        self.write_cfg()

    def alerts(self, icon=L.DESIGNATED_ICON):
        return [t for t in self.sent if t.startswith(icon)]

    def yr(self):
        return [t for t in self.sent if t.startswith("[부동산]") and ("🟡" in t or "🔴" in t or "🟣" in t)]

    def run_targets(self):
        self.sent.clear()
        return L.run(targets=True)

    def run_full(self):
        self.sent.clear()
        return L.run()

    def db(self, sql, *args):
        con = sqlite3.connect(L.DB_PATH)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()


class DesignatedAlertTest(Base):
    def test_equal_price_alerts(self):
        FakeFinLand.data["1001"] = [item(1, "101", 7, "SS", 200000)]
        self.run_targets()
        self.assertEqual(len(self.alerts()), 1)
        t = self.alerts()[0]
        for part in ("가상단지A 전용 84㎡", "호가 20.0억 (지정가 20.0억)", "대비 -20.0%", "101동 · 7층 · 남향", "일반 매물",
                     "최초 등록(묶음 기준) 2026-12-01", "https://fin.land.naver.com/articles/1"):
            self.assertIn(part, t)
        self.assertNotIn("중개", t)
        self.assertEqual(len(self.db("SELECT * FROM designated_alerts")), 1)

    def test_above_designated_no_alert(self):
        FakeFinLand.data["1001"] = [item(1, "101", 7, "SS", 200001)]
        self.run_targets()
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.db("SELECT * FROM designated_alerts"), [])

    def test_duplicate_once(self):
        FakeFinLand.data["1001"] = [item(1, "101", 7, "SS", 199000)]
        self.run_targets()
        self.run_targets()
        self.assertEqual(self.alerts(), [])
        self.run_full()
        self.assertEqual(self.alerts(), [])
        self.assertEqual(len(self.db("SELECT * FROM designated_alerts")), 1)

    def test_price_drop_realerts_even_with_new_article_number(self):
        FakeFinLand.data["1001"] = [item(1, "101", 7, "SS", 199000)]
        self.run_targets()
        FakeFinLand.data["1001"] = [item(2, "101", 7, "SS", 198000)]
        self.run_targets()
        self.assertEqual(len(self.alerts()), 1)
        self.assertIn("가격 인하: 지난 🚨 알림 19.9억 → 19.8억", self.alerts()[0])
        FakeFinLand.data["1001"] = [item(2, "101", 7, "SS", 198500)]
        self.run_targets()
        self.assertEqual(self.alerts(), [])

    def test_ambiguous_same_house_alerts(self):
        FakeFinLand.data["1001"] = [item(1, "101", "고", "SS", 199000)]
        self.run_targets()
        FakeFinLand.data["1001"] = [item(3, "101", "고", "SS", 199000)]
        self.run_targets()
        self.assertEqual(len(self.alerts()), 1)

    def test_low_floor_and_tenant_tags_kept(self):
        FakeFinLand.data["1001"] = [item(1, "102", 2, "WS", 195000, desc="세안고 입주 협의")]
        self.run_targets()
        t = self.alerts()[0]
        for part in ("2층", "남서향", "세 낀 매물", "저층", "확인 필요", L.CHECK_NOTE):
            self.assertIn(part, t)

    def test_designated_change_realerts_once(self):
        FakeFinLand.data["1001"] = [item(1, "101", 7, "SS", 199000)]
        self.run_targets()
        self.set_designated(19.95)
        self.run_targets()
        self.assertEqual(len(self.alerts()), 1)
        self.assertIn("지정가가 바뀌어 다시 알림", self.alerts()[0])
        self.run_targets()
        self.assertEqual(self.alerts(), [])

    def test_new_designated_alerts_existing_listing(self):
        self.set_designated(None)
        FakeFinLand.data["1001"] = [item(1, "101", 7, "SS", 199000)]
        self.run_full()
        self.assertEqual(self.alerts(), [])
        self.set_designated(20)
        self.run_targets()
        self.assertEqual(len(self.alerts()), 1)

    def test_failed_send_not_recorded(self):
        FakeFinLand.data["1001"] = [item(1, "101", 7, "SS", 199000)]
        self.send_ok = False
        self.run_targets()
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(self.db("SELECT * FROM designated_alerts"), [])
        self.send_ok = True
        self.run_targets()
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(len(self.db("SELECT * FROM designated_alerts")), 1)

    def test_dry_run_sends_and_records_nothing(self):
        import contextlib
        import io
        FakeFinLand.data["1001"] = [item(1, "101", 7, "SS", 199000)]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code, res, label = L.run(dry=True, targets=True)
            L.print_results(res, label)
            code2, res2, label2 = L.run(dry=True)
            L.print_results(res2, label2)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.db("SELECT * FROM designated_alerts"), [])
        self.assertFalse(os.path.exists(L.STATE_PATH))
        self.assertEqual(out.getvalue().count("🚨 지정가 알림이 갔을 매물 1건"), 2)

    def test_filters_respected(self):
        self.cfg["complexes"][0]["filters"] = {"min_floor": None, "exclude_dongs": ["101"]}
        self.write_cfg()
        FakeFinLand.data["1001"] = [item(1, "101", 7, "SS", 199000)]
        self.run_targets()
        self.assertEqual(self.alerts(), [])


class PartialRunTest(Base):
    def seed(self):
        FakeFinLand.data["1001"] = [item(11, "101", 5, "SS", 240000, excl=59.9), item(12, "102", 8, "SS", 260000),
                                    item(13, "103", 9, "EE", 255000)]
        FakeFinLand.data["1002"] = [item(21, "201", 4, "SS", 250000, cx="1002")]
        self.run_full()

    def test_partial_run_keeps_other_complexes_and_areas(self):
        self.seed()
        before_rows = self.db("SELECT * FROM listings ORDER BY unit_id")
        with open(L.LISTINGS_SUMMARY_PATH, "rb") as f:
            before_summary = f.read()
        with open(L.STATE_PATH) as f:
            before_init = json.load(f)["initialized"]
        FakeFinLand.asked.clear()
        FakeFinLand.data["1001"] = [item(14, "104", 6, "SS", 199000)]
        self.run_targets()
        self.assertEqual(FakeFinLand.asked, [("1001", ("84",))])
        self.assertEqual(self.db("SELECT * FROM listings ORDER BY unit_id"), before_rows)
        with open(L.LISTINGS_SUMMARY_PATH, "rb") as f:
            self.assertEqual(f.read(), before_summary)
        with open(L.STATE_PATH) as f:
            self.assertEqual(json.load(f)["initialized"], before_init)
        self.assertEqual(len(self.alerts()), 1)
        modes = {r[0] for r in self.db("SELECT mode FROM listing_runs")}
        self.assertEqual(modes, {"full", "targets"})

    def test_evening_yellow_red_alerts_survive_partial_runs(self):
        self.seed()
        FakeFinLand.data["1001"] = [item(12, "102", 8, "SS", 260000), item(15, "105", 10, "SS", 222000),
                                    item(16, "106", 11, "WW", 198000), item(19, "109", 9, "SS", 210000)]
        self.run_targets()
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(self.yr(), [])
        self.run_full()
        self.assertEqual(self.alerts(), [])
        yr = self.yr()
        self.assertEqual(len(yr), 1)
        self.assertIn("🔴", yr[0])
        self.assertIn("21.0억", yr[0])
        self.assertFalse(any("22.2억" in t for t in self.sent))

    def test_evening_designated_suppresses_same_price_yellow_red(self):
        self.seed()
        FakeFinLand.data["1001"] = [item(17, "107", 12, "SS", 199000)]
        self.run_full()
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(self.yr(), [])
        self.assertEqual(self.db("SELECT alert_level FROM listings WHERE unit_id='naver-17'"), [(2,)])

    def test_evening_failed_designated_keeps_yellow_red(self):
        self.seed()
        FakeFinLand.data["1001"] = [item(18, "108", 12, "SS", 199000)]
        self.send_ok = False
        self.run_full()
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(len(self.yr()), 1)


class BlockTest(Base):
    def test_morning_block_skips_afternoon_not_evening(self):
        FakeFinLand.data["1001"] = [item(1, "101", 7, "SS", 199000)]
        FakeFinLand.block = True
        code, _, _ = self.run_targets()
        self.assertEqual(code, 1)
        self.assertTrue(any("매물 수집 실패" in t and "차단" in t for t in self.sent))
        with open(L.STATE_PATH) as f:
            self.assertEqual(json.load(f)["blocked_on"], datetime.now().date().isoformat())
        FakeFinLand.block = False
        n = FakeFinLand.instances
        code, res, _ = self.run_targets()
        self.assertEqual((code, res), (0, {}))
        self.assertEqual(FakeFinLand.instances, n)
        self.run_full()
        self.assertEqual(FakeFinLand.instances, n + 1)
        self.assertEqual(len(self.alerts()), 1)

    def test_afternoon_block_does_not_stop_evening(self):
        FakeFinLand.block = True
        self.run_targets()
        FakeFinLand.block = False
        FakeFinLand.data["1001"] = [item(1, "101", 7, "SS", 199000)]
        n = FakeFinLand.instances
        self.run_full()
        self.assertEqual(FakeFinLand.instances, n + 1)

    def test_no_designated_never_connects(self):
        self.set_designated(None)
        code, res, _ = self.run_targets()
        self.assertEqual((code, res, FakeFinLand.instances), (0, {}, 0))


class LockAndDbTest(Base):
    def test_lock_waits_then_skips(self):
        held = L._lock(0)
        self.assertIsNotNone(held)
        t0 = time.time()
        self.assertIsNone(L._lock(6))
        self.assertGreaterEqual(time.time() - t0, 5)
        held.close()
        again = L._lock(0)
        self.assertIsNotNone(again)
        again.close()

    def test_concurrent_kb_write_does_not_fail(self):
        L.connect().close()
        ready = threading.Event()

        def hold():
            kb = sqlite3.connect(L.DB_PATH, timeout=30, isolation_level=None)
            kb.execute("CREATE TABLE IF NOT EXISTS kb_prices (x INTEGER)")
            kb.execute("BEGIN IMMEDIATE")
            kb.execute("INSERT INTO kb_prices VALUES (1)")
            ready.set()
            time.sleep(3)
            kb.execute("COMMIT")
            kb.close()
        th = threading.Thread(target=hold)
        th.start()
        ready.wait()
        FakeFinLand.data["1001"] = [item(1, "101", 7, "SS", 199000)]
        t0 = time.time()
        self.run_targets()
        waited = time.time() - t0
        th.join()
        self.assertGreater(waited, 1.5)
        self.assertEqual(len(self.db("SELECT * FROM designated_alerts")), 1)


class TrackerConfigTest(unittest.TestCase):
    def setUp(self):
        try:
            import realestate_tracker
        except ImportError as e:
            self.skipTest(f"realestate_tracker import 불가: {e}")
        self.T = realestate_tracker

    def test_parse(self):
        p = self.T.parse_designated
        self.assertEqual(p("18.75"), 18.75)
        self.assertEqual(p("20억"), 20)
        self.assertEqual(p(19.95), 19.95)
        self.assertIsNone(p(""))
        self.assertIsNone(p(None))
        for bad in ("abc", "0", "-1", "1000", "1.23456", True):
            with self.assertRaises(self.T.TrackerError):
                p(bad)

    def test_apply_keeps_and_clears(self):
        old = [{"label": "59", "excl_min": 59.0, "excl_max": 60.0}, {"label": "84", "excl_min": 84.0, "excl_max": 85.0, "designated_eok": 20}]
        kept = self.T._apply_designated([dict(a) for a in old if a["label"] != "59"] + [{"label": "59", "excl_min": 59.0, "excl_max": 60.0}],
                                        old, None)
        self.assertEqual({a["label"]: a.get("designated_eok") for a in kept}, {"59": None, "84": 20})
        cleared = self.T._apply_designated([dict(a) for a in old], old, {"84": None, "59": "18.5"})
        self.assertEqual({a["label"]: a.get("designated_eok") for a in cleared}, {"59": 18.5, "84": None})
        with self.assertRaises(self.T.TrackerError):
            self.T._apply_designated([dict(old[0])], old, {"84": 20})


if __name__ == "__main__":
    unittest.main()
