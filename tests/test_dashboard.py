import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import serve_dashboard


class DashboardMarketBarsTest(unittest.TestCase):
    def test_day_bars_available_before_first_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data").mkdir()
            (root / "runs").mkdir()
            with (root / "data" / "SPY_3m_intraday.csv").open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["datetime_et", "datetime_utc", "open", "high", "low", "close", "volume", "turnover"])
                w.writerow(["2023-12-04T09:30:00-05:00", "2023-12-04T14:30:00Z", 100, 101, 99, 100.5, 1000, 100000])
                w.writerow(["2023-12-04T09:33:00-05:00", "2023-12-04T14:33:00Z", 100.5, 102, 100, 101, 1200, 121000])
                w.writerow(["2023-12-05T09:30:00-05:00", "2023-12-05T14:30:00Z", 101, 101, 101, 101, 10, 1000])
            name = "2023-12-04_3m_mock_agent_a01"
            (root / "runs" / name).mkdir()
            with patch.object(serve_dashboard, "PROJECT_ROOT", str(root)):
                snap = serve_dashboard.load_run(str(root / "runs"), name)
            self.assertEqual(snap["bars"], [])
            self.assertEqual([b["time"] for b in snap["day_bars"]], ["09:30", "09:33"])
            self.assertEqual(snap["day_bars"][1]["close"], 101.0)
            self.assertEqual(snap["day_bars"][1]["datetime"], "2023-12-04T09:33:00-05:00")


if __name__ == "__main__":
    unittest.main()
