import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path

from research_records import LIVER, augment, timestamp


class TimestampTest(unittest.TestCase):
    def test_date_only_stays_midnight(self):
        expected = int(datetime(2026, 12, 13).timestamp() * 1000)
        self.assertEqual(timestamp("20261213"), expected)
        self.assertEqual(timestamp("2026-12-13"), expected)

    def test_datetime_strings_keep_clock_time(self):
        expected = int(datetime(2026, 12, 13, 9, 56, 26).timestamp() * 1000)
        self.assertEqual(timestamp("20261213095626"), expected)
        self.assertEqual(timestamp("2026-12-13 09:56:26"), expected)
        self.assertEqual(timestamp("2026-12-13T09:56:26"), expected)
        self.assertEqual(timestamp("2026-12-13T09:56:26.000"), expected)

    def test_epoch_milliseconds_and_seconds(self):
        ms = 1797122186000
        self.assertEqual(timestamp(ms), ms)
        self.assertEqual(timestamp(str(ms)), ms)
        self.assertEqual(timestamp(ms // 1000), ms)

    def test_invalid_values(self):
        for value in (None, "", "unknown", 0, 12345, 17971221860000000):
            self.assertIsNone(timestamp(value))


class LiverProjectionTest(unittest.TestCase):
    def test_blood_valid_is_projected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with closing(sqlite3.connect(root / LIVER)) as db:
                db.execute("""CREATE TABLE LIVER_STATISTICS_BEAN (
                    DAY TEXT, LIVER_FAT_LEVEL REAL, MEASURE_COUNT INTEGER,
                    VALID_COUNT INTEGER, ALG_COUNT INTEGER, BLOOD_VALID INTEGER)""")
                db.execute("INSERT INTO LIVER_STATISTICS_BEAN VALUES (?,?,?,?,?,?)",
                           ("20261213", 3.5, 1, 1, 1, 1))
                db.execute("""CREATE TABLE WEIGHT_DATA_BEAN (
                    START_TIME TEXT, LIVER_FAT_LVL_SMTH REAL, LIVER_FAT_LVL_ORIG REAL,
                    BFR REAL, VFL REAL, BMI REAL, WEIGHT REAL, LIVER_FAT_CAP_BC REAL,
                    TREND_CODE INTEGER, BLOOD_VALID INTEGER)""")
                db.execute("INSERT INTO WEIGHT_DATA_BEAN VALUES (?,?,?,?,?,?,?,?,?,?)",
                           ("20261213095626", 3.5, 3.5, 20, 8, 25, 75, 250, 0, 1))
                db.execute("""CREATE TABLE ALG_HISTORY_BEAN (
                    DAY TEXT, LIVER_FAT_LEVEL REAL, WEIGHT REAL, BLOOD_VALID INTEGER)""")
                db.execute("INSERT INTO ALG_HISTORY_BEAN VALUES (?,?,?,?)",
                           ("20261213", 3.5, 75, 1))
                db.commit()
            result = {"research_liver": {}}
            augment(root, result, lambda path: sqlite3.connect(path), LIVER)
            samples = result["research_liver"]["samples"]
            details = result["research_liver"]["details"]
            history = result["research_liver"]["history"]
            self.assertEqual(len(samples), 1)
            self.assertEqual(samples[0]["blood_valid"], 1)
            self.assertEqual(samples[0]["alg_count"], 1)
            self.assertEqual(details[0]["blood_valid"], 1)
            self.assertEqual(history[0]["blood_valid"], 1)
            self.assertNotIn("blood_reports", result["research_liver"])

    def test_blood_reports_are_read_from_local_research_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with closing(sqlite3.connect(root / LIVER)) as db:
                db.execute("""CREATE TABLE MEDICAL_RESULT_BEAN (
                    TIME TEXT, SUBMIT_TIME INTEGER, FROM_LABEL TEXT,
                    LIVER_FUNCTION TEXT, BLOOD_ROUTINE TEXT, BLOOD_LIPID TEXT,
                    IS_UP_LOAD_PARSE INTEGER, IS_UP_LOAD_RESEARCH INTEGER)""")
                db.execute("INSERT INTO MEDICAL_RESULT_BEAN VALUES (?,?,?,?,?,?,?,?)",
                           ("20261213", 1797122186000, "血检报告",
                            '{"ALT": 32}', '{"WBC": 6.1}', '{"TG": 1.4}', 1, 1))
                db.execute("INSERT INTO MEDICAL_RESULT_BEAN VALUES (?,?,?,?,?,?,?,?)",
                           ("20261210", 1796862986000, "血检报告", "", "", "", 0, 0))
                db.commit()
            result = {"research_liver": {}}
            augment(root, result, lambda path: sqlite3.connect(path), LIVER)
            reports = result["research_liver"]["blood_reports"]
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0]["liver_function"], {"ALT": 32})
            self.assertEqual(reports[0]["blood_routine"], {"WBC": 6.1})
            self.assertEqual(reports[0]["blood_lipid"], {"TG": 1.4})
            self.assertEqual(reports[0]["label"], "血检报告")
            self.assertEqual(reports[0]["parsed"], 1)
            self.assertEqual(timestamp("20261213"), reports[0]["time"])


if __name__ == "__main__":
    unittest.main()
