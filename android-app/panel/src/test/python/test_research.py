import json
import tempfile
import unittest
from pathlib import Path

from research import get_research


class ResearchPayloadTest(unittest.TestCase):
    def test_liver_detail_and_blood_reports_are_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "panel.sqlite").write_bytes(b"")
            payload = {
                "research_liver": {
                    "samples": [{"time": 1797955200000, "value": 4.7}],
                    "details": [{"time": 1797986058012, "value": 4.7, "blood_valid": 0}],
                    "history": [{"time": 1797955200000, "value": 4.7}],
                    "blood_reports": [{"time": 1797986058012, "liver_function": {"ALT": 20}}],
                }
            }
            (root / "research-summary.json").write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
            result = get_research(root / "panel.sqlite", "research_liver")
            self.assertEqual(result["details"][0]["time"], 1797986058012)
            self.assertEqual(result["blood_reports"][0]["liver_function"], {"ALT": 20})
            self.assertEqual(result["history"][0]["value"], 4.7)
            self.assertNotIn("sections", result)

            alias = get_research(root / "panel.sqlite", "research_fatty_liver")
            self.assertEqual(alias["details"], result["details"])
            self.assertEqual(alias["blood_reports"], result["blood_reports"])

    def test_other_metrics_still_strip_large_lists(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "panel.sqlite").write_bytes(b"")
            payload = {"research_heart": {"samples": [{"time": 1}], "predictions": [{"time": 1}]}}
            (root / "research-summary.json").write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
            result = get_research(root / "panel.sqlite", "research_heart")
            self.assertNotIn("predictions", result)
            self.assertEqual(result["sections"]["predictions"], 1)


if __name__ == "__main__":
    unittest.main()
