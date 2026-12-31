"""ism_pmi 시험 — 네트워크 없이 가상 HTML·가짜 요청 함수로."""

import os
import sys
import json
import tempfile
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import ism_pmi as I
except ImportError as e:
    raise unittest.SkipTest(f"대시보드 파이썬에서만(ism_pmi 의존 모듈 없음: {e.name})")

R = "\u00ae"
T_MFG_NEW = f"Manufacturing PMI{R} at 55.4%; November 2026 ISM{R} Manufacturing PMI{R} Report"
T_SVC_INT = f"Services PMI{R} at 54%; June 2026 ISM{R} Services PMI{R} Report"
T_MFG_COMMA = f"Manufacturing PMI{R} at 60.8%, October 2021 Manufacturing ISM{R} Report On Business{R}"
T_SVC_NOSEP = f"Services PMI{R} at 58.3% March 2022 Services ISM{R} Report On Business{R}"
T_HOSPITAL = f"Hospital PMI{R} at 52.1%; November 2026 Hospital ISM{R} Report On Business{R}"
T_OLD = f"PMI{R} at 50.1%; September 2019 Manufacturing ISM{R} Report On Business{R}"
T_GENERAL = "Institute for Supply Management Announces New Board Members"


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def list_html(entries):
    links = "".join(
        f'<li><a href="/news-releases/{u}.html"><h3>Dec 01, 2026, 10:00 ET {t}</h3>'
        f'<p>Economic activity in the sector …</p></a></li>' for t, u in entries)
    return f"<html><body><ul>{links}</ul></body></html>"


def table_html(pairs):
    rows = []
    for i in range(0, len(pairs), 2):
        cells = "".join(f"<td>{m}</td><td>{v}</td>" for m, v in pairs[i:i + 2])
        rows.append(f"<tr>{cells}</tr>")
    return ("<html><body><p>The report…</p><table>"
            "<tr><td>Month</td><td>Manufacturing PMI</td><td>Month</td><td>Manufacturing PMI</td></tr>"
            + "".join(rows) +
            "<tr><td colspan='4'>Average for 12 months – 53.6</td></tr></table></body></html>")


PAIRS_NOV26 = [("Nov 2026", "55.4"), ("May 2026", "54.0"), ("Oct 2026", "55.5"), ("Apr 2026", "52.7"),
               ("Sep 2026", "54.5"), ("Mar 2026", "52.7"), ("Aug 2026", "54.6"), ("Feb 2026", "52.4"),
               ("Jul 2026", "55.6"), ("Jan 2026", "52.6"), ("Jun 2026", "53.3"), ("Dec 2025", "47.9")]


class TitleTest(unittest.TestCase):
    def test_four_formats(self):
        a = I.parse_title(T_MFG_NEW)
        self.assertEqual((a["kind"], a["value"], a["month"]), ("manufacturing", 55.4, "2026-11"))
        b = I.parse_title(T_SVC_INT)
        self.assertEqual((b["kind"], b["value"], b["month"]), ("services", 54.0, "2026-06"))
        c = I.parse_title(T_MFG_COMMA)
        self.assertEqual((c["kind"], c["value"], c["month"]), ("manufacturing", 60.8, "2021-10"))
        d = I.parse_title(T_SVC_NOSEP)
        self.assertEqual((d["kind"], d["value"], d["month"]), ("services", 58.3, "2022-03"))

    def test_with_date_prefix(self):
        a = I.parse_title("Dec 03, 2026, 10:00 ET " + T_MFG_NEW + " Economic activity …")
        self.assertEqual(a["month"], "2026-11")

    def test_excluded(self):
        self.assertIsNone(I.parse_title(T_HOSPITAL))
        self.assertIsNone(I.parse_title("Dec 01, 2026, 10:00 ET " + T_HOSPITAL))
        self.assertIsNone(I.parse_title(T_OLD))
        self.assertIsNone(I.parse_title("Oct 01, 2019, 10:00 ET " + T_OLD))
        self.assertIsNone(I.parse_title(T_GENERAL))

    def test_out_of_range_value(self):
        self.assertIsNone(I.parse_title(f"Manufacturing PMI{R} at 85.0%; November 2026 ISM{R} Report"))

    def test_parse_list(self):
        html = list_html([(T_MFG_NEW, "m-nov"), (T_HOSPITAL, "h"), (T_GENERAL, "g"),
                          (T_SVC_INT, "s-jun"), (T_MFG_NEW, "m-nov")])
        items = I.parse_list(html)
        self.assertEqual([(i["kind"], i["month"]) for i in items],
                         [("manufacturing", "2026-11"), ("services", "2026-06")])
        self.assertEqual(items[0]["url"], "https://www.prnewswire.com/news-releases/m-nov.html")


class ReleaseTest(unittest.TestCase):
    def test_twelve_pairs(self):
        data = I.parse_release(table_html(PAIRS_NOV26))
        self.assertEqual(len(data), 12)
        self.assertEqual(data["2026-11"], 55.4)
        self.assertEqual(data["2025-12"], 47.9)
        self.assertEqual(data["2026-05"], 54.0)

    def test_no_table(self):
        self.assertEqual(I.parse_release("<html><body><p>Month Nov 2026 55.4</p></body></html>"), {})
        self.assertEqual(I.parse_release("<table><tr><td>Nov 2026</td><td>55.4</td></tr></table>"), {})

    def test_value_check(self):
        self.assertIsNone(I.valid("19.9"))
        self.assertIsNone(I.valid("80.1"))
        self.assertIsNone(I.valid("x"))
        self.assertEqual(I.valid("20"), 20.0)
        self.assertEqual(I.valid("80"), 80.0)
        data = I.parse_release(table_html([("Nov 2026", "55.4"), ("Oct 2026", "95.5")]))
        self.assertEqual(data, {"2026-11": 55.4})


class MergeTest(unittest.TestCase):
    def test_table_over_title_latest_wins(self):
        items = [
            {"kind": "manufacturing", "month": "2025-11", "value": 48.2, "url": "u-nov25"},
            {"kind": "manufacturing", "month": "2026-01", "value": 52.6, "url": "u-jan26"},
            {"kind": "manufacturing", "month": "2025-12", "value": 47.9, "url": "u-dec25"},
        ]
        tables = {
            "u-nov25": {"2025-11": 48.2, "2025-10": 48.7},
            "u-jan26": {"2026-01": 52.6, "2025-12": 47.9, "2025-11": 48.0},
        }
        out = I.merge_releases(items, tables)["manufacturing"]
        self.assertEqual(out["2025-11"], 48.0)
        self.assertEqual(out["2025-10"], 48.7)
        self.assertEqual(out["2025-12"], 47.9)
        self.assertEqual(out["2026-01"], 52.6)


class FakeFetch:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        return self.pages.get(url)


IND = [{"id": "ism_mfg_pmi", "source": "manual",
        "source_params": {"auto": "ism_prnewswire", "kind": "manufacturing"}},
       {"id": "ism_svc_pmi", "source": "manual",
        "source_params": {"auto": "ism_prnewswire", "kind": "services"}}]
MFG_URL = "https://www.prnewswire.com/news-releases/m-nov.html"
SVC_URL = "https://www.prnewswire.com/news-releases/s-nov.html"
T_SVC_NOV = f"Services PMI{R} at 55.8%; November 2026 ISM{R} Services PMI{R} Report"


class CollectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "state.json")
        self.sent = []
        self.now = datetime(2026, 12, 5, 9, 0, tzinfo=I.KST)
        self.pages = {
            I.LIST_URL.format(page=1): list_html([(T_SVC_NOV, "s-nov"), (T_MFG_NEW, "m-nov")]),
            MFG_URL: table_html(PAIRS_NOV26),
            SVC_URL: "<html><body>no table</body></html>",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def run_collect(self, hist, fetch, now=None):
        return I.collect(hist, IND, now=now or self.now, fetcher=fetch,
                         state_path=self.state, notifier=self.sent.append)

    def test_first_then_same_url_skips_release(self):
        hist = {"ism_mfg_pmi": {"2026-11": 50.0, "2020-01": 47.0}}
        f = FakeFetch(self.pages)
        self.run_collect(hist, f)
        self.assertIn(MFG_URL, f.calls)
        self.assertEqual(hist["ism_mfg_pmi"]["2026-11"], 55.4)
        self.assertEqual(hist["ism_mfg_pmi"]["2025-12"], 47.9)
        self.assertEqual(hist["ism_mfg_pmi"]["2020-01"], 47.0)
        self.assertEqual(hist["ism_svc_pmi"], {"2026-11": 55.8})
        st = read_json(self.state)
        self.assertEqual(st["last_url"]["manufacturing"], MFG_URL)
        self.assertNotIn("services", st["last_url"])

        hist2 = {"ism_mfg_pmi": {"2026-11": 50.0}}
        f2 = FakeFetch(self.pages)
        self.run_collect(hist2, f2)
        self.assertNotIn(MFG_URL, f2.calls)
        self.assertIn(SVC_URL, f2.calls)
        self.assertEqual(hist2["ism_mfg_pmi"]["2026-11"], 55.4)

    def test_list_failure_keeps_values_no_raise(self):
        hist = {}
        self.run_collect(hist, FakeFetch(self.pages))

        def boom(url):
            raise RuntimeError("network")
        hist2 = {"ism_mfg_pmi": {"2026-11": 50.0}}
        self.run_collect(hist2, boom)
        self.assertEqual(hist2["ism_mfg_pmi"]["2026-11"], 55.4)

    def test_blocked_no_raise(self):
        def blocked(url):
            raise I.Blocked("HTTP 429")
        hist = {}
        self.run_collect(hist, blocked)
        self.assertEqual(hist, {})


class AlertTest(unittest.TestCase):
    def st(self):
        return {"last_url": {}, "values": {}, "alerts": {}}

    def test_before_10th_no_alert(self):
        hist = {"ism_mfg_pmi": {"2026-10": 55.5}, "ism_svc_pmi": {"2026-10": 54.5}}
        self.assertEqual(I.missing_alerts(hist, self.st(), datetime(2026, 12, 9, 23, 0, tzinfo=I.KST)), [])

    def test_after_10th_alert_once_per_month(self):
        hist = {"ism_mfg_pmi": {"2026-10": 55.5}, "ism_svc_pmi": {"2026-11": 55.8}}
        st = self.st()
        now = datetime(2026, 12, 10, 9, 0, tzinfo=I.KST)
        self.assertEqual(I.missing_alerts(hist, st, now), [("manufacturing", "2026-10")])
        self.assertEqual(I.missing_alerts(hist, st, datetime(2026, 12, 20, tzinfo=I.KST)), [])
        self.assertEqual(I.missing_alerts(hist, st, datetime(2027, 1, 12, tzinfo=I.KST)),
                         [("manufacturing", "2026-10"), ("services", "2026-11")])

    def test_up_to_date_no_alert(self):
        hist = {"ism_mfg_pmi": {"2026-11": 55.4}, "ism_svc_pmi": {"2026-11": 55.8}}
        self.assertEqual(I.missing_alerts(hist, self.st(), datetime(2026, 12, 15, tzinfo=I.KST)), [])

    def test_january_prev_month(self):
        hist = {"ism_mfg_pmi": {"2026-12": 50.0}, "ism_svc_pmi": {"2026-12": 50.0}}
        self.assertEqual(I.missing_alerts(hist, self.st(), datetime(2027, 1, 15, tzinfo=I.KST)), [])

    def test_alert_text(self):
        t = I.alert_text("manufacturing", "2026-10")
        self.assertIn("제조업", t)
        self.assertIn("2026-10", t)
        self.assertIn("연필 버튼으로 직접 입력 가능", t)

    def test_collect_sends_once(self):
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, "s.json")
            sent = []
            hist = {"ism_mfg_pmi": {"2026-10": 55.5}, "ism_svc_pmi": {"2026-11": 55.8}}
            now = datetime(2026, 12, 11, tzinfo=I.KST)
            empty = FakeFetch({})
            I.collect(hist, IND, now=now, fetcher=empty, state_path=sp, notifier=sent.append)
            I.collect(hist, IND, now=now, fetcher=empty, state_path=sp, notifier=sent.append)
            self.assertEqual(len(sent), 1)
            self.assertIn("제조업", sent[0])


class BackfillTest(unittest.TestCase):
    def test_backfill_order_and_blocked(self):
        with tempfile.TemporaryDirectory() as d:
            hp, sp = os.path.join(d, "h.json"), os.path.join(d, "s.json")
            with open(hp, "w") as f:
                json.dump({"wti": {"2026-12-01": 70.0}}, f)
            t_jan = f"Manufacturing PMI{R} at 52.6%; January 2026 ISM{R} Manufacturing PMI{R} Report"
            t_nov = f"Manufacturing PMI{R} at 48.2%; November 2025 ISM{R} Manufacturing PMI{R} Report"
            base = "https://www.prnewswire.com/news-releases/"
            pages = {
                I.LIST_URL.format(page=1): list_html([(t_jan, "jan"), (t_nov, "nov")]),
                I.LIST_URL.format(page=2): list_html([]),
                I.LIST_URL.format(page=3): list_html([]),
                base + "nov.html": table_html([("Nov 2025", "48.2"), ("Oct 2025", "48.7")]),
                base + "jan.html": table_html([("Jan 2026", "52.6"), ("Dec 2025", "47.9"), ("Nov 2025", "48.0")]),
            }
            res = I.backfill(history_path=hp, state_path=sp, fetcher=FakeFetch(pages), pause=0)
            h = read_json(hp)
            self.assertEqual(h["ism_mfg_pmi"], {"2025-10": 48.7, "2025-11": 48.0, "2025-12": 47.9, "2026-01": 52.6})
            self.assertEqual(h["wti"], {"2026-12-01": 70.0})
            self.assertEqual(res["failed"], [])
            self.assertEqual(read_json(sp)["last_url"]["manufacturing"], base + "jan.html")

            calls = []

            def blocked_on_jan(url):
                calls.append(url)
                if url.endswith("jan.html"):
                    raise I.Blocked("HTTP 403")
                return pages.get(url)
            os.remove(hp)
            os.remove(sp)
            res = I.backfill(history_path=hp, state_path=sp, fetcher=blocked_on_jan, pause=0)
            self.assertIsNotNone(res["blocked"])
            h = read_json(hp)
            self.assertEqual(h["ism_mfg_pmi"]["2025-11"], 48.2)
            self.assertEqual(h["ism_mfg_pmi"]["2026-01"], 52.6)
            self.assertEqual(calls[-1], base + "jan.html")

    def test_missing_months(self):
        self.assertEqual(I._missing_months(["2025-11", "2026-02", "2025-12"]), ["2026-01"])


if __name__ == "__main__":
    unittest.main()
