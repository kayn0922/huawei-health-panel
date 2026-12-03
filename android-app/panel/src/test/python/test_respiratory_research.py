from contextlib import closing
from datetime import date, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from zipfile import ZipFile

from local_panel import clear_database, clear_research_archive, commit_research_archive, request, update_research_summary
from research_archive import prepare_archive
from research_records import BREATH
from vascular_research import timezone_for, window


class RespiratoryResearchTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.panel = self.root / "panel.sqlite"
        self.plugin = self.root / BREATH
        self.start, self.end = window("D", date(2026, 3, 31), timezone.utc)
        with closing(sqlite3.connect(self.plugin)) as db, db:
            db.execute("CREATE TABLE RESP_RATE_RESULT(HEALTH_CODE,SLEEP_START_TIME,SLEEP_END_TIME,AVE_RESP,MIN_RESP,MAX_RESP,DATA_UNIQUE_ID)")
            db.execute("CREATE TABLE TEMP_DATA_RESULT(HEALTH_CODE,SLEEP_START_TIME,SLEEP_END_TIME,AVE_TEMP,MIN_TEMP,MAX_TEMP,DATA_UNIQUE_ID)")
            db.execute("CREATE TABLE ALGORITHM_RESULT(END_TIMESTAMP,DATA_UNIQUE_ID,SHOW_RESP_TREND_LEVEL)")
            db.executemany("INSERT INTO RESP_RATE_RESULT VALUES (?,?,?,?,?,?,?)", [
                ("one", self.start - 3600000, self.start + 7200000, 15, 12, 18, "one1"),
                ("one", self.start + 3600000, self.start + 10800000, 16, 13, 19, "one2"),
                ("two", self.start + 3600000, self.start + 10800000, 30, 28, 32, "two1"),
            ])
            db.executemany("INSERT INTO TEMP_DATA_RESULT VALUES (?,?,?,?,?,?,?)", [
                ("one", self.start - 3600000, self.start + 7200000, 34, 33, 35, "match"),
                ("two", self.start + 3600000, self.start + 10800000, 37, 36, 38, "other"),
            ])
            db.executemany("INSERT INTO ALGORITHM_RESULT VALUES (?,?,?)", [
                (self.start + 7200000, "one1", 1), (self.start + 7200000, "unknown", 101),
            ])

    def get(self, query=""):
        status, _, _, payload = json.loads(request(self.panel, "/api/v1/dashboard/research",
                                                  "type=research_breath&view=respiratory-v2&" + query))
        return status, json.loads(payload)

    def test_import_and_clear(self):
        package = self.root / "sample.zip"
        with ZipFile(package, "w") as zip:
            zip.write(self.plugin, f"huawei-research/{BREATH}")
        staged = self.root / "staged.sqlite"
        prepare_archive(package, staged, 0)
        commit_research_archive(self.panel, staged)
        status, payload = self.get("scope=D&end=2026-03-31")
        self.assertEqual(status, 200)
        version = payload["revision"]
        commit_research_archive(self.panel, staged)
        self.assertEqual(self.get("scope=D&end=2026-03-31")[1]["revision"], version)
        clear_research_archive(self.panel)
        self.assertEqual(self.get(f"section=nights&revision={version}")[0], 409)
        self.assertIsNone(self.get()[1]["night"])

    def test_scope_and_stale(self):
        with closing(sqlite3.connect(self.plugin)) as db, db:
            db.execute("DELETE FROM RESP_RATE_RESULT WHERE HEALTH_CODE='two'")
            db.execute("DELETE FROM TEMP_DATA_RESULT WHERE HEALTH_CODE='two'")
        summary = self.root / "research-summary.json"
        self.assertTrue(update_research_summary(self.root, summary))
        overview = self.get("scope=D&end=2026-03-31")[1]
        version = overview["revision"]
        self.assertEqual(overview["night"]["respiration"]["avg"], 16)
        self.assertIsNone(overview["night"]["temperature"])
        self.assertEqual(overview["risk_points"], [])
        _, stats = self.get(f"section=statistics&revision={version}")
        self.assertEqual(stats["unknown_count"], 1)
        _, nights = self.get(f"section=nights&revision={version}")
        self.assertEqual(nights["records"][1]["temperature"]["avg"], 34)
        update_research_summary("", summary, "failed", "absent")
        stale = self.get()[1]
        self.assertEqual(stale["revision"], version)
        self.assertEqual(stale["freshness"]["state"], "stale")
        clear_database(self.panel)
        self.assertIsNone(self.get()[1]["night"])

    def test_daylight_saving(self):
        try:
            new_york = timezone_for("America/New_York")
        except Exception:
            # Windows dev boxes without an IANA tz database cannot resolve the
            # zone; CI (Linux) still covers this branch.
            self.skipTest("America/New_York unavailable in this environment")
        start, end = window("D", date(2026, 3, 8), new_york)
        self.assertEqual(end - start, 23 * 60 * 60 * 1000)
