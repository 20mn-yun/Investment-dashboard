"""후보 단지 스캔(realestate_scan) 판정 시험. 가상 단지·가상 금액만 쓴다."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import realestate_scan as S

CFG = {
    "districts": {"11111": "가상구", "22222": "나상구"},
    "min_households": 1000, "entrance": "계단식",
    "areas": [
        {"label": "84", "price_min_eok": 11, "price_max_eok": 12, "kb_min_eok": 10, "kb_max_eok": 14},
        {"label": "59", "price_min_eok": 9, "price_max_eok": 10, "kb_min_eok": 8, "kb_max_eok": 12},
    ],
    "pause_between_complexes_sec": 0, "max_naver_requests": 2000, "quiet_window": ["17:40", "18:40"], "lock_wait_sec": 0,
}


def cfg():
    c = json.loads(json.dumps(CFG))
    for a in c["areas"]:
        a["excl_min"], a["excl_max"] = float(a["label"]), float(a["label"]) + 1.0
    return c


def unit(price, excl=84.9, type_name="84A", tenant=False, uid="naver-1"):
    return {"unit_id": uid, "price": price, "price_max": price, "excl_area": excl, "type_name": type_name, "tenant": tenant,
            "check": False, "low": False, "dong": "101", "floor_text": "5/20", "floor": 5, "direction": "SS",
            "rep_article_no": uid.split("-")[1], "article_nos": [uid.split("-")[1]], "exposure_date": "2026-12-01"}


class StageTest(unittest.TestCase):
    def test_small_complex_dropped(self):
        self.assertEqual(S.stage_decision(cfg(), 999, "계단식", {"84": {"mid": 120000}})[0], "drop")

    def test_corridor_complex_dropped(self):
        st, note, _ = S.stage_decision(cfg(), 2000, "복도식", {"84": {"mid": 120000}})
        self.assertEqual(st, "drop")
        self.assertIn("복도식", note)

    def test_mixed_and_unknown_entrance_kept(self):
        for ent in ("복합식", None, ""):
            self.assertEqual(S.stage_decision(cfg(), 2000, ent, {"84": {"mid": 120000}})[0], "keep")

    def test_kb_range_per_area(self):
        st, _, labels = S.stage_decision(cfg(), 2000, "계단식", {"84": {"mid": 150000}, "59": {"mid": 90000}})
        self.assertEqual((st, labels), ("keep", ["59"]))
        st, note, labels = S.stage_decision(cfg(), 2000, "계단식", {"84": {"mid": 150000}, "59": {"mid": 130000}})
        self.assertEqual((st, labels), ("drop", []))
        self.assertIn("범위 밖", note)

    def test_kb_price_missing_kept(self):
        self.assertEqual(S.stage_decision(cfg(), 2000, "계단식", {"84": {"mid": None}})[2], ["84"])

    def test_no_target_area_dropped(self):
        self.assertEqual(S.stage_decision(cfg(), 2000, "계단식", {})[0], "drop")

    def test_kb_prices_rep_type(self):
        items = [{"전용면적": "84.9", "시세제공여부": "1", "매매일반거래가": 110000, "세대수": 100, "면적일련번호": 1},
                 {"전용면적": "84.5", "시세제공여부": "1", "매매일반거래가": 120000, "세대수": 300, "면적일련번호": 2},
                 {"전용면적": "59.9", "시세제공여부": "0", "매매일반거래가": None, "세대수": 50, "면적일련번호": 3},
                 {"전용면적": "114", "시세제공여부": "1", "매매일반거래가": 200000, "세대수": 50, "면적일련번호": 4}]
        p = S.kb_prices_for(cfg(), items)
        self.assertEqual(p["84"]["mid"], 120000)
        self.assertIsNone(p["59"]["mid"])
        self.assertNotIn("114", p)


class JudgeTest(unittest.TestCase):
    def test_price_bounds_inclusive(self):
        c = cfg()
        got = S.judge_units(c, [unit(110000, uid="naver-1"), unit(120000, uid="naver-2"), unit(109999, uid="naver-3"),
                                unit(120001, uid="naver-4")], {}, "계단식")
        self.assertEqual(sorted(u["unit_id"] for u in got), ["naver-1", "naver-2"])

    def test_area_outside_windows_dropped(self):
        self.assertEqual(S.judge_units(cfg(), [unit(110000, excl=74.9)], {}, "계단식"), [])

    def test_type_entrance_from_naver(self):
        types = {1: {"exclusiveArea": 84.9, "nameType": "A", "entrance": "계단식"},
                 2: {"exclusiveArea": 84.9, "nameType": "B", "entrance": "복도식"}}
        a = S.judge_units(cfg(), [unit(110000, type_name="84A")], types, "복합식")
        b = S.judge_units(cfg(), [unit(110000, type_name="84B")], types, "복합식")
        self.assertEqual(len(a), 1)
        self.assertFalse(a[0]["struct_check"])
        self.assertEqual(b, [])

    def test_unknown_type_kept_with_check(self):
        types = {1: {"exclusiveArea": 84.9, "nameType": "A", "entrance": None}}
        got = S.judge_units(cfg(), [unit(110000, type_name="84A")], types, None)
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0]["struct_check"])

    def test_ambiguous_types_kept_with_check(self):
        types = {1: {"exclusiveArea": 84.9, "nameType": "A", "entrance": "계단식"},
                 2: {"exclusiveArea": 84.9, "nameType": "B", "entrance": "복도식"}}
        got = S.judge_units(cfg(), [unit(110000, type_name="84")], types, "복합식")
        self.assertTrue(got[0]["struct_check"])

    def test_kb_stairs_complex_trusted(self):
        got = S.judge_units(cfg(), [unit(110000)], {}, "계단식")
        self.assertEqual(got[0]["entrance_source"], "kb")
        self.assertFalse(got[0]["struct_check"])


class RoundTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = [mock.patch.object(S, "CACHE_DIR", self.tmp.name), mock.patch.object(S, "DB_PATH", os.path.join(self.tmp.name, "s.db")),
                  mock.patch.object(S, "LISTINGS_LOCK_PATH", os.path.join(self.tmp.name, "l.lock"))]
        for x in self.p:
            x.start()
        self.con = S.connect()
        with self.con:
            for kb_no, lawd, no, name in (("1", "22222", "901", "가상단지B"), ("2", "11111", "902", "가상단지A")):
                self.con.execute("INSERT INTO scan_complexes (kb_no, lawd_cd, name, naver_no, stage, labels, households, entrance, kb_prices) "
                                 "VALUES (?,?,?,?,?,?,?,?,?)", (kb_no, lawd, name, no, "keep", '["84"]', 2000, "계단식", '{"84": {"mid": 115000}}'))

    def tearDown(self):
        self.con.close()
        for x in self.p:
            x.stop()
        self.tmp.cleanup()

    def test_candidates_ordered_by_district(self):
        self.assertEqual([c["naver_no"] for c in S.candidates(self.con, cfg())], ["902", "901"])

    def test_estimate_counts(self):
        e = S.estimate(self.con, cfg())
        self.assertEqual(e, {"complexes": 2, "requests": 6})

    def test_estimate_uses_last_round_requests(self):
        rid, _ = S._open_round(self.con, cfg(), False)
        S.save_result(self.con, rid, S.candidates(self.con, cfg())[0], "ok", 9, 1.0, 0, [], "")
        self.assertEqual(S.estimate(self.con, cfg())["requests"], 2 + 9 + 2)

    def test_round_diff_new_dropped_down(self):
        c902, c901 = S.candidates(self.con, cfg())
        r1, _ = S._open_round(self.con, cfg(), False)
        S.save_result(self.con, r1, c902, "ok", 3, 1.0, 1, S.judge_units(cfg(), [unit(118000, uid="naver-1")], {}, "계단식"), "")
        with self.con:
            self.con.execute("UPDATE scan_rounds SET status='done', finished_at='x' WHERE id=?", (r1,))
        r2, _ = S._open_round(self.con, cfg(), False)
        S.save_result(self.con, r2, c902, "ok", 3, 1.0, 1, S.judge_units(cfg(), [unit(113000, uid="naver-2")], {}, "계단식"), "")
        S.save_result(self.con, r2, c901, "ok", 3, 1.0, 1, S.judge_units(cfg(), [unit(111000, uid="naver-3")], {}, "계단식"), "")
        d = S.round_diff(self.con, r2, cfg=cfg())
        self.assertEqual((d["prev"], d["new"], d["dropped"]), (r1, ["901"], []))
        self.assertEqual(d["down"], {"902": [("84", 118000, 113000)]})
        self.assertEqual(S.round_diff(self.con, r2, hidden={"901"}, cfg=cfg())["new"], [])
        self.assertEqual(S.round_diff(self.con, r1, cfg=cfg())["prev"], None)

    def test_resume_and_result_rows(self):
        rid, created = S._open_round(self.con, cfg(), False)
        self.assertTrue(created)
        c = S.candidates(self.con, cfg())[0]
        hits = S.judge_units(cfg(), [unit(115000, uid="naver-7"), unit(111000, tenant=True, uid="naver-8")], {}, "계단식")
        S.save_result(self.con, rid, c, "ok", 3, 1.0, 2, hits, "")
        rid2, created2 = S._open_round(self.con, cfg(), False)
        self.assertEqual((rid2, created2), (rid, False))
        with mock.patch.object(S, "_read_json", return_value=cfg()):
            rows = S.result_rows(self.con, rid, cfg())
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["count"], r["min_price"], r["tenant_min_price"], r["gu"], r["kb_mid"]), (2, 111000, 111000, "가상구", 115000))

    def test_quiet_window(self):
        self.assertTrue(S._in_quiet(cfg(), datetime(2026, 1, 1, 17, 50)))
        self.assertFalse(S._in_quiet(cfg(), datetime(2026, 1, 1, 18, 40)))
        self.assertFalse(S._in_quiet(cfg(), datetime(2026, 1, 1, 10, 0)))

    def test_lock_busy_returns_false(self):
        import fcntl
        f = open(S.LISTINGS_LOCK_PATH, "w")
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            self.assertFalse(S._Lock(S.LISTINGS_LOCK_PATH, 0).acquire())
        finally:
            f.close()
        lk = S._Lock(S.LISTINGS_LOCK_PATH, 0)
        self.assertTrue(lk.acquire())
        lk.release()


if __name__ == "__main__":
    unittest.main()


class GroupHideTest(unittest.TestCase):
    def setUp(self):
        try:
            import realestate_tracker
        except ImportError:
            self.skipTest("대시보드 파이썬에서만")
        self.T = realestate_tracker
        self.tmp = tempfile.TemporaryDirectory()
        self.p = mock.patch.object(self.T, "SCAN_HIDDEN_PATH", os.path.join(self.tmp.name, "hidden.json"))
        self.p.start()
        self.rows = [
            {"naver_no": "902", "name": "가상단지A", "gu": "가상구", "area_label": "84", "min_price": 115000, "count": 2},
            {"naver_no": "901", "name": "가상단지B", "gu": "나상구", "area_label": "84", "min_price": 120000, "count": 1},
            {"naver_no": "902", "name": "가상단지A", "gu": "가상구", "area_label": "59", "min_price": 95000, "count": 3},
            {"naver_no": "903", "name": "가상단지C", "gu": "가상구", "area_label": "59", "min_price": 99000, "count": 1},
        ]

    def tearDown(self):
        if hasattr(self, "p"):
            self.p.stop()
            self.tmp.cleanup()

    def test_group_order(self):
        g = self.T._group_scan(self.rows)
        self.assertEqual([c["naver_no"] for c in g], ["902", "903", "901"])
        self.assertEqual([a["area_label"] for a in g[0]["areas"]], ["59", "84"])
        self.assertEqual(g[0]["min_price"], 95000)

    def test_merge_profile_rows(self):
        import realestate_scan_profile as P
        base = [dict(r, source="기본", fetched_at="2026-12-26T10:30:00", loc_check=False) for r in self.rows]
        prof = {"profile": "m", "tag": "19~21억", "condition_text": "조건", "round": {"id": 1}, "pending": None, "rows": [
            {"naver_no": "902", "area_label": "84", "min_price": 199000, "count": 5, "fetched_at": "2026-12-28T15:00:00", "loc_check": False,
             "name": "가상단지A", "units": [{"price": 199000, "dong": "1", "type_name": "84A"}]},
            {"naver_no": "901", "area_label": "84", "min_price": 200000, "count": 4, "fetched_at": "2026-12-20T15:00:00", "loc_check": False,
             "name": "가상단지B", "units": []},
            {"naver_no": "905", "area_label": "59", "min_price": 195000, "count": 2, "fetched_at": "2026-12-28T15:00:00", "loc_check": True,
             "name": "가상단지E", "units": []}]}
        cfg = {"profiles": {"m": {"card_merge": True}, "b": {"card_merge": False}}}
        import realestate_scan
        with mock.patch.object(realestate_scan, "_read_json", lambda path, d: cfg), mock.patch.object(P, "card_rows", lambda n: prof):
            rows, profiles = self.T._merge_profile_rows(base, {"905": "k5"})
        by = {(r["naver_no"], r["area_label"]): r for r in rows}
        self.assertEqual(by[("902", "84")]["min_price"], 199000)
        self.assertEqual(by[("902", "84")]["source"], "19~21억")
        self.assertEqual(by[("902", "59")]["min_price"], 95000)
        self.assertEqual(by[("901", "84")]["min_price"], 120000)
        self.assertEqual(by[("902", "59")]["sources"], ["기본", "19~21억"])
        self.assertEqual(by[("903", "59")]["sources"], ["기본"])
        self.assertEqual((by[("905", "59")]["sources"], by[("905", "59")]["loc_check"], by[("905", "59")]["tracked"]), (["19~21억"], True, True))
        self.assertEqual([p["tag"] for p in profiles], ["19~21억"])
        g = self.T._group_scan(rows)
        self.assertEqual(len(g), 4)
        with mock.patch.object(realestate_scan, "_read_json", lambda path, d: cfg), \
                mock.patch.object(P, "card_rows", side_effect=RuntimeError("x")):
            rows2, profiles2 = self.T._merge_profile_rows(base, {})
        self.assertEqual(len(rows2), len(base))
        self.assertIn("error", profiles2[0])

    def test_hide_and_unhide_keep_data(self):
        with mock.patch.object(self.T, "scan_payload", return_value={"rows": self.rows}):
            self.T.hide_scan({"complex_no": "902"})
            self.assertIn("902", self.T.scan_hidden())
            with self.assertRaises(self.T.TrackerError):
                self.T.hide_scan({"complex_no": "999"})
            self.T.unhide_scan({"complex_no": "902"})
            self.assertEqual(self.T.scan_hidden(), {})
            with self.assertRaises(self.T.TrackerError):
                self.T.unhide_scan({"complex_no": "902"})
        with self.assertRaises(self.T.TrackerError):
            self.T.hide_scan({"complex_no": "x1"})


class TradesLockTest(unittest.TestCase):
    def test_trades_schedule_lock_waits_then_gives_up(self):
        try:
            import realestate_trades as T
        except ImportError:
            self.skipTest("대시보드 파이썬에서만")
        import fcntl
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "t.lock")
            with mock.patch.object(T, "SCHEDULE_LOCK_PATH", path), mock.patch.object(T, "SCHEDULE_LOCK_WAIT", 0):
                f = open(path, "w")
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    self.assertIsNone(T._schedule_lock())
                finally:
                    f.close()
                got = T._schedule_lock()
                self.assertIsNotNone(got)
                got.close()
