import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from body_composition import get_body_composition_detail, get_body_composition_summary
from db import open_health_db, upsert_batch
from health_import import extract_body_composition
from local_panel import import_snapshot, request


class BodyCompositionTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.panel = Path(temporary.name) / "panel.sqlite"
        self.source = Path(temporary.name) / "huawei.sqlite"
        self.tz = timezone(timedelta(hours=8))
        self.start = int(datetime(2026, 12, 1, 8, 18, tzinfo=self.tz).timestamp() * 1000)
        self.prior = self.start - 86_400_000
        with closing(sqlite3.connect(self.source)) as con, con:
            con.executescript("""
                CREATE TABLE sample_point_health (
                    _id INTEGER PRIMARY KEY, type_id INT, start_time INT, value REAL,
                    client_id INT, merged INT DEFAULT 0, modified_time INT
                );
                CREATE TABLE hihealth_user (_id INTEGER PRIMARY KEY, sex INT, age INT, height REAL);
                INSERT INTO hihealth_user VALUES (1, NULL, NULL, NULL), (2, 1, 30, 176);
            """)

    def insert(self, start, values, *, client=7, modified=None):
        with closing(sqlite3.connect(self.source)) as con, con:
            con.executemany("""
                INSERT INTO sample_point_health(type_id, start_time, value, client_id, modified_time)
                VALUES (?, ?, ?, ?, ?)
            """, [(kind, start, value, client, start if modified is None else modified)
                  for kind, value in values.items()])

    def extract(self, since=None):
        with closing(sqlite3.connect(self.source)) as con:
            return extract_body_composition(con, self.tz, self.start + 1, since)

    def get(self, route, query="", expected_status=200):
        status, mime, _, body = json.loads(request(self.panel, f"/api/v1/dashboard/{route}", query))
        self.assertEqual((status, mime), (expected_status, "application/json"), body)
        return json.loads(body)

    def test_extracts_complete_records_and_ignores_unrelated_heart_rate(self):
        self.insert(self.prior, {2004: 5, 2022: 22})
        self.insert(self.start, {2004: 77.65, 2001: 19.4, 2022: 600, 2002: 69, 2075: 1})
        self.insert(self.start, {2002: 115, 500027719: 2}, client=4, modified=self.start + 100)
        self.insert(self.start + 1, {2004: 77.9, 2002: 112}, client=5)
        self.insert(self.start + 1, {2004: 77.8}, modified=self.start + 1)
        self.insert(self.start + 2, {2004: 77.7, 2051: 65, 2002: 72, 2054: 2, 2055: 34, 2056: 168})

        rows = self.extract()
        first, second, third = rows
        self.assertEqual(first["ts_iso"], "2026-12-01T08:18:00+08:00")
        self.assertEqual((first["weight_kg"], first["body_fat_pct"]), (77.65, 19.4))
        self.assertEqual((first["gender"], first["age"], first["height_cm"]), (1, 30, 176))
        self.assertEqual((first["heart_rate"], first["body_shape"]), (69, 2))
        self.assertNotIn("bmi", first)
        self.assertNotIn("heart_rate", second)
        self.assertEqual(second["weight_kg"], 77.8)
        self.assertEqual((third["heart_rate"], third["gender"], third["age"], third["height_cm"]), (65, 2, 34, 168))

        self.insert(self.start, {2022: 25}, modified=self.start + 200)
        updated = self.extract(self.start + 150)
        self.assertEqual(len(updated), 1)
        self.assertEqual((updated[0]["weight_kg"], updated[0]["bmi"], updated[0]["body_fat_pct"]), (77.65, 25, 19.4))

    def test_upsert_detail_derived_values_status_and_peer_reference(self):
        self.insert(self.prior, {2004: 77.6, 2001: 19.4})
        self.insert(self.start, {
            2004: 77.65, 2001: 19.4, 2022: 25, 2024: 1721, 2025: 45.97588, 2026: 8,
            2027: 3.2472143, 2029: 84, 2030: 27, 2033: 59.209114, 2051: 69, 2053: 33.46637,
            2059: 5, 2060: 9.617339, 2061: 9.5319605, 2062: 3.6385443, 2063: 3.6193614,
            2064: 7.059163, 2065: 2.2406738, 2066: 2.1751308, 2067: .72159064, 2068: .6393065,
            2069: 9.209748, 2070: .8874041, 2072: 8.525053, 2075: 2, 2090: 13.440459, 500027719: 2,
        })
        with closing(open_health_db(self.panel)) as con:
            payload = {"body_composition": self.extract()}
            self.assertEqual(upsert_batch(con, payload)["body_composition"], 2)
            upsert_batch(con, payload)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM body_composition").fetchone()[0], 2)
            self.assertEqual(con.execute("SELECT fat_trunk_kg FROM body_composition WHERE start_ms=?", (self.start,)).fetchone()[0],
                             9.209748)

        detail = get_body_composition_detail(self.panel)
        self.assertEqual(len(detail["metrics"]), 15)
        r = detail["record"]
        self.assertAlmostEqual(r["fat_mass_kg"], 15.0641)
        self.assertAlmostEqual(r["ffm_kg"], 62.5859)
        self.assertAlmostEqual(r["water_mass_kg"] + r["fat_mass_kg"] + r["bone_salt_kg"] + r["protein_mass_kg"], r["weight_kg"])
        self.assertEqual(round(r["protein_pct"], 1), 17.2)
        self.assertEqual(detail["previous"]["weight_delta_kg"], .05)
        self.assertEqual(detail["previous"]["ffm_delta_kg"], .0403)
        metrics = {item["key"]: item for item in detail["metrics"]}
        self.assertEqual((metrics["bmi"]["status_label"], metrics["bmi"]["status_tone"]), ("超重", "high"))
        self.assertEqual(metrics["visceral_fat"]["status_tone"], "warn")
        self.assertEqual(metrics["protein_pct"]["status_tone"], "low")
        self.assertEqual(metrics["ffm_kg"]["status_tone"], "normal")
        self.assertEqual(metrics["whr"]["display_value"], .88)
        self.assertIn("内脏脂肪", detail["advice"])
        self.assertEqual([part["display_jin"] for part in detail["composition"]], [91.96, 26.73, 30.12, 6.49])
        segments = detail["segments"]
        self.assertTrue(segments["has_segmental"])
        self.assertEqual(segments["fat_total_display_jin"], 30.2)
        self.assertEqual([part["display_jin"] for part in segments["fat"]], [1.4, 1.3, 18.6, 4.5, 4.4])
        self.assertEqual([part["display_jin"] for part in segments["muscle"]], [7.3, 7.2, 14.1, 19.2, 19.1])
        self.assertEqual([row["average"] for row in detail["peer_comparison"]], [23.2, 18.7, 6.9, 31.5, 7.9])
        self.assertGreater(detail["peer_comparison"][0]["current_position"], 2 / 3)

        overview = self.get("overview")
        self.assertFalse(overview["empty"])
        self.assertEqual(overview["body_composition"]["series"], [77.6, 77.65])
        self.assertEqual(overview["body_composition"]["total_count"], 2)

    def test_segmental_rates_use_anthropometric_mass_estimate_and_huawei_thresholds(self):
        self.insert(self.start, {
            2004: 77.65, 2001: 19.4, 2051: 69, 2054: 1, 2055: 44, 2056: 176, 2075: 2,
            2060: 9.617339, 2061: 9.5319605, 2062: 3.6385443, 2063: 3.6193614, 2064: 7.059163,
            2065: 2.2406738, 2066: 2.1751308, 2067: .72159064, 2068: .6393065, 2069: 9.209748,
        })
        import_snapshot(self.source, self.panel, 480)
        detail = get_body_composition_detail(self.panel)
        segments = detail["segments"]
        distribution = detail["body_fat_distribution"]
        appendicular = .72159064 + .6393065 + 2.2406738 + 2.1751308
        self.assertTrue(distribution["available"])
        self.assertAlmostEqual(distribution["value"], 9.209748 / appendicular)
        self.assertEqual(distribution["appendicular_fat_kg"], appendicular)
        self.assertNotIn("percentile", distribution)
        self.assertNotIn("status_tone", distribution)
        self.assertIn("跨设备一致性未验证", distribution["note"])
        fat = {part["key"]: part for part in segments["fat"]}
        muscle = {part["key"]: part for part in segments["muscle"]}
        self.assertAlmostEqual(fat["trunk"]["estimated_segment_mass_kg"], 77.65 * .497)
        self.assertAlmostEqual(fat["trunk"]["segment_rate_pct"], 9.209748 / (77.65 * .497) * 100)
        # Adult male trunk H5 boundary is 14–27%; the project's estimated rate is lower.
        self.assertEqual((fat["trunk"]["reference_low_rate_pct"], fat["trunk"]["reference_high_rate_pct"]), (14.0, 27.0))
        self.assertEqual(fat["trunk"]["status_tone"], "normal")
        limits = muscle["right_arm"]
        self.assertAlmostEqual(limits["reference_low_rate_pct"], limits["reference_low_kg"] * 100 / limits["estimated_segment_mass_kg"])
        # Official H5 adult male values: weight reference uses BMI-like 22.0
        # (index 11); age 44 uses upper-limb coefficient index 5.
        self.assertEqual((limits["reference_low_kg"], limits["reference_high_kg"]), (2.6, 3.5))
        self.assertEqual(limits["status_tone"], "high")
        self.assertGreater(limits["segment_rate_pct"], 90)  # display-only estimate, not grade input

    def test_legacy_panel_backfills_all_body_records_during_incremental_sync(self):
        self.insert(self.prior, {2004: 77.6, 2001: 19.4})
        self.insert(self.start, {2004: 77.65, 2001: 19.4})
        for legacy_table_exists in (False, True):
            with self.subTest(legacy_table_exists=legacy_table_exists):
                panel = self.panel.with_name(f"panel-{legacy_table_exists}.sqlite")
                watermark = self.start + 5 * 86_400_000
                with closing(open_health_db(panel)) as con:
                    upsert_batch(con, {
                        "daily_summary": [{"date": "2026-09-14", "steps": 123}],
                        "sync_meta": {"last_source_modified_ms": watermark},
                    })
                    if not legacy_table_exists:
                        con.execute("DROP TABLE body_composition")
                self.assertIsNone(get_body_composition_summary(panel))
                self.assertEqual(self.extract(watermark - 86_400_000), [])
                result = json.loads(import_snapshot(self.source, panel, 480))
                self.assertTrue(result["incremental"])
                self.assertEqual(get_body_composition_summary(panel)["total_count"], 2)
                with closing(open_health_db(panel, readonly=True)) as con:
                    self.assertEqual(con.execute("SELECT steps FROM daily_summary WHERE date='2026-09-14'").fetchone()[0], 123)

        self.insert(self.prior, {2029: 81}, modified=self.start + 1)
        import_snapshot(self.source, self.panel.with_name("panel-True.sqlite"), 480)
        detail = get_body_composition_detail(self.panel.with_name("panel-True.sqlite"), self.prior)
        self.assertEqual(detail["record"]["body_score"], 81)
        self.assertEqual(detail["record"]["weight_kg"], 77.6)

    def test_history_pagination_and_four_electrode_or_weight_only_records(self):
        self.assertTrue(self.get("body-composition")["empty"])
        self.insert(self.prior, {2004: 63})
        self.insert(self.start, {
            2004: 64, 2001: 27, 2022: 22.2, 2028: 17.8, 2033: 52, 2054: 0, 2055: 44,
            2056: 164, 2067: .7, 2070: .85, 2075: 1,
        })
        import_snapshot(self.source, self.panel, 480)
        latest = self.get("body-composition", "limit=1")
        self.assertFalse(latest["segments"]["has_segmental"])
        self.assertEqual(latest["record"]["protein_pct"], 17.8)
        self.assertAlmostEqual(latest["record"]["water_mass_kg"], 33.28)
        self.assertEqual(latest["peer_comparison"][0]["average"], 22.7)
        self.assertEqual(latest["history_before"], self.start)
        metrics = {item["key"]: item for item in latest["metrics"]}
        self.assertEqual(metrics["whr"]["status_tone"], "high")
        self.assertEqual(metrics["body_fat_pct"]["status_tone"], "normal")

        page = self.get("body-composition", f"before={self.start}&limit=1")
        self.assertEqual([row["start_ms"] for row in page["history"]], [self.prior])
        self.assertIsNone(page["history_before"])
        previous = self.get("body-composition", f"id={self.prior}&limit=1")
        self.assertEqual(previous["record"]["weight_kg"], 63)
        self.assertIsNone(previous["record"]["fat_mass_kg"])
        self.assertIsNone(previous["previous"])
        self.assertEqual(previous["next_start_ms"], self.start)
        self.assertEqual(previous["trend_history"][0]["start_ms"], self.prior)
        self.get("body-composition", "id=123", expected_status=404)
        self.get("body-composition", "id=unknown", expected_status=400)


if __name__ == "__main__":
    unittest.main()
