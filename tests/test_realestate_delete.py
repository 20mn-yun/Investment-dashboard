"""추적 단지 삭제 시험 — 삭제한 단지가 다음 10·14시(지정가)·18시(전체) 회차의 수집·알림에서 빠지는지.
임시 설정 파일·임시 DB·가짜 수집기·가짜 발송만 쓴다(실제 단지·네이버·텔레그램 없음).

실행: python3 -m unittest discover -s tests -p 'test_realestate*.py'
"""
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


class DeleteComplexTest(Base):
    def setUp(self):
        if T is None:
            self.skipTest("대시보드 파이썬에서만")
        super().setUp()
        self.cfg["complexes"][1]["areas"][0]["designated_eok"] = 22
        self.write_cfg()
        self.saved_t = (T.CONFIG_PATH, T.recompute_summary)
        T.CONFIG_PATH = L.CONFIG_PATH
        T.recompute_summary = lambda: None
        FakeFinLand.data["1001"] = [item(11, "101", 5, "SS", 260000)]
        FakeFinLand.data["1002"] = [item(21, "201", 4, "SS", 260000, cx="1002")]
        self.run_full()

    def tearDown(self):
        if T is not None and hasattr(self, "saved_t"):
            T.CONFIG_PATH, T.recompute_summary = self.saved_t
        super().tearDown()

    def asked_nos(self):
        return {a[0] for a in FakeFinLand.asked}

    def test_deleted_complex_skipped_in_all_runs(self):
        self.assertEqual(T.delete_complex(B), {"removed": B})
        self.assertEqual([c["key"] for c in T.load_config()["complexes"]], [A])
        FakeFinLand.data["1002"] = [item(22, "202", 9, "SS", 190000, cx="1002")]
        FakeFinLand.data["1001"] = [item(12, "102", 9, "SS", 260000)]
        FakeFinLand.asked.clear()
        self.run_targets()
        self.assertEqual(self.asked_nos(), {"1001"})
        self.assertEqual(self.sent, [])
        FakeFinLand.asked.clear()
        self.run_full()
        self.assertEqual(self.asked_nos(), {"1001"})
        self.assertFalse(any("가상단지B" in t for t in self.sent))
        self.assertEqual(self.sent, [])

    def test_delete_other_keeps_remaining_alerts(self):
        T.delete_complex(B)
        FakeFinLand.data["1001"] = [item(13, "103", 9, "SS", 199000)]
        self.run_full()
        self.assertEqual(len(self.alerts()), 1)
        self.assertIn("가상단지A", self.alerts()[0])

    def test_delete_unknown_key_changes_nothing(self):
        with self.assertRaises(Exception):
            T.delete_complex("naver-없음")
        self.assertEqual([c["key"] for c in T.load_config()["complexes"]], [A, B])

    def test_delete_keeps_records(self):
        before = self.db("SELECT COUNT(*) FROM listings WHERE complex_key=?", B)
        T.delete_complex(B)
        self.assertEqual(self.db("SELECT COUNT(*) FROM listings WHERE complex_key=?", B), before)


if __name__ == "__main__":
    unittest.main()
