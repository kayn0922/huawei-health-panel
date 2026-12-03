from contextlib import closing
from datetime import date, datetime, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import vascular_research as vascular
from local_panel import request


class VascularResearchTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def test_windows_and_dst(self):
        anchor = date(2026, 3, 31)
        expected = {"D": date(2026, 3, 31), "W": date(2026, 3, 25), "M": date(2026, 3, 2),
                    "6M": date(2025, 10, 1), "Y": date(2025, 4, 1)}
        for scope, first in expected.items():
            start, end = vascular.window(scope, anchor, timezone.utc)
            self.assertEqual(datetime.fromtimestamp(start / 1000, timezone.utc).date(), first)
            self.assertEqual(datetime.fromtimestamp(end / 1000, timezone.utc).date(), date(2026, 4, 1))
        try:
            new_york = vascular.timezone_for("America/New_York")
        except Exception:
            # Windows dev boxes without an IANA tz database cannot resolve the
            # zone; CI (Linux) still covers this branch.
            self.skipTest("America/New_York unavailable in this environment")
        start, end = vascular.window("D", date(2026, 3, 8), new_york)
        self.assertEqual(end - start, 23 * 3600 * 1000)

    def test_account_isolation_and_signal_conflicts(self):
        path = self.root / "decrypted.sqlite"
        measurement_time = 1774915200000
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE DETECT_RESULT(TIME, ACCOUNT_ID, VELOCITY)")
            db.executemany("INSERT INTO DETECT_RESULT VALUES (?,?,?)",
                           [(measurement_time, account, value) for account, value in (("a", 8), ("a", 9), ("b", 7))])
            db.execute("CREATE TABLE ECG_BEAN(TIME, ACCOUNT_ID, ECG_DATA)")
            db.executemany("INSERT INTO ECG_BEAN VALUES (?,?,?)",
                           [(measurement_time, account, "[1,2,1]") for account in ("a", "b")])
        sources, records, signals = vascular.extract(path, "imported")
        self.assertEqual(len(sources), 2)
        self.assertEqual(sum(row[2] == "signals" for row in records), 1)
        self.assertEqual(len(signals), 2)
        self.assertIn(next(row[0] for row in records if row[4] == 7), {row[0] for row in signals})
        self.assertNotIn(next(row[0] for row in records if row[4] == 8), {row[0] for row in signals})

    def test_summary_limits_revision_and_paging(self):
        start, stop = vascular.window("D", date(2026, 3, 31), timezone.utc)
        records = [(str(i), "test", "measurements", start + i * 800, 7 + i % 5, "{}")
                   for i in range(100000)]
        records += [("older", "test", "measurements", start - 1, 6, "{}"),
                    ("next-day", "test", "measurements", stop, 10, "{}")]
        path = self.root / vascular.LOCAL_NAME
        with closing(sqlite3.connect(path)) as db, db:
            dataset = ({"test": "local"}, records, [])
            self.assertTrue(vascular.write(db, [dataset], replace=True))
            self.assertFalse(vascular.write(db, [dataset], replace=True))
            plan = db.execute("EXPLAIN QUERY PLAN SELECT time_ms FROM vascular_records WHERE source_id=? AND section=? AND time_ms>=? AND time_ms<?",
                              ("test", "measurements", start, stop)).fetchall()
            self.assertIn("vascular_by_time", str(plan))

        def get(query):
            status, _, _, body = json.loads(request(
                self.root / "panel.sqlite", "/api/v1/dashboard/research",
                "type=research_vascular&view=vascular-v2&source=test&scope=D&end=2026-03-31&" + query))
            return status, json.loads(body)

        status, summary = get("")
        self.assertEqual(status, 200)
        self.assertEqual(summary["latest"]["id"], "99999")
        self.assertLessEqual(len(summary["points"]), 180)
        self.assertEqual(summary["points"][0]["time_ms"], start)
        self.assertEqual(get("section=measurements&revision=expired")[0], 409)
        status, page = get("section=measurements&revision=" + summary["revision"])
        self.assertEqual(status, 200)
        self.assertEqual(page["next_offset"], 30)
        self.assertEqual(page["records"][0]["id"], "99999")
        self.assertEqual(len(page["records"]), 30)


if __name__ == "__main__":
    unittest.main()
