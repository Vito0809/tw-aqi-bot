"""管理員使用統計模組與圖表單元測試"""
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import stats
import storage


class TestUsageStats(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_data_dir = os.environ.get("DATA_DIR")
        self._orig_admin = os.environ.get("ADMIN_USER_ID")
        os.environ["DATA_DIR"] = self._tmp.name
        stats.reset_cache()

    def tearDown(self):
        if self._orig_data_dir is None:
            os.environ.pop("DATA_DIR", None)
        else:
            os.environ["DATA_DIR"] = self._orig_data_dir
        if self._orig_admin is None:
            os.environ.pop("ADMIN_USER_ID", None)
        else:
            os.environ["ADMIN_USER_ID"] = self._orig_admin
        stats.reset_cache()
        self._tmp.cleanup()

    def test_record_and_top5_and_persistence(self):
        day1 = datetime(2026, 12, 7, 10, 0, tzinfo=stats.TW_TZ)
        counties_seq = [
            (101, "臺中市"),
            (101, "臺中市"),
            (101, "臺中市"),
            (102, "臺北市"),
            (102, "臺北市"),
            (103, "高雄市"),
            (104, "臺南市"),
            (105, "新北市"),
            (106, "桃園市"),
        ]
        for uid, county in counties_seq:
            stats.record_query(uid, county=county, now=day1)

        # 雙城 PK：算 1 次查詢，兩個縣市各 +1
        stats.record_query(102, counties=["臺北市", "高雄市"], now=day1)
        # 不帶縣市的全臺查詢（例如 /overview）
        stats.record_query(103, now=day1)

        # 驗證持久化：清空記憶體快取後從 DATA_DIR 重新載入
        self.assertTrue((Path(self._tmp.name) / "usage_stats.json").exists())
        stats.reset_cache()

        summary = stats.get_stats_summary(now=day1)
        self.assertEqual(summary["date_tw"], "2026-12-07")
        self.assertEqual(summary["total_users"], 6)
        self.assertEqual(summary["today_users"], 6)
        self.assertEqual(summary["total_queries"], 11)
        self.assertEqual(summary["today_queries"], 11)
        self.assertEqual(len(summary["top_counties"]), 5)
        self.assertEqual(summary["top_counties"][0], ("臺中市", 3))
        self.assertEqual(summary["top_counties"][1], ("臺北市", 3))
        self.assertEqual(summary["top_counties"][2], ("高雄市", 2))

    def test_utc_plus_8_day_rollover(self):
        # 2026-12-07 15:59 UTC == 2026-12-07 23:59 UTC+8
        before_midnight = datetime(2026, 12, 7, 15, 59, tzinfo=timezone.utc)
        # 2026-12-07 16:01 UTC == 2026-12-08 00:01 UTC+8
        after_midnight = datetime(2026, 12, 7, 16, 1, tzinfo=timezone.utc)

        stats.record_query(201, county="臺北市", now=before_midnight)
        stats.record_query(202, county="臺中市", now=before_midnight)
        stats.record_query(201, county="臺中市", now=after_midnight)

        summary_day2 = stats.get_stats_summary(now=after_midnight)
        self.assertEqual(summary_day2["date_tw"], "2026-12-08")
        self.assertEqual(summary_day2["total_users"], 2)
        self.assertEqual(summary_day2["today_users"], 1)
        self.assertEqual(summary_day2["total_queries"], 3)
        self.assertEqual(summary_day2["today_queries"], 1)

    def test_admin_permission_checks(self):
        os.environ.pop("ADMIN_USER_ID", None)
        self.assertFalse(stats.is_admin(123456))

        os.environ["ADMIN_USER_ID"] = "123456"
        self.assertTrue(stats.is_admin(123456))
        self.assertFalse(stats.is_admin(999999))
        self.assertFalse(stats.is_admin(None))

        os.environ["ADMIN_USER_ID"] = " 123456 , 789012, invalid "
        self.assertTrue(stats.is_admin(123456))
        self.assertTrue(stats.is_admin(789012))
        self.assertFalse(stats.is_admin(111111))

        # 支援全形逗號、頓號、空白、分號與引號
        for raw in ["123456，789012", "123456、789012", "123456 789012", "123456;789012", '"123456, 789012"']:
            os.environ["ADMIN_USER_ID"] = raw
            self.assertTrue(stats.is_admin(123456), raw)
            self.assertTrue(stats.is_admin(789012), raw)
            self.assertFalse(stats.is_admin(111111), raw)

        # 支援多個獨立環境變數 ADMIN_USER_ID、ADMIN_USER_ID_2、ADMIN_USER_ID_3
        os.environ["ADMIN_USER_ID"] = "123456"
        os.environ["ADMIN_USER_ID_2"] = "789012"
        os.environ["ADMIN_USER_ID_3"] = "345678"
        try:
            self.assertTrue(stats.is_admin(123456))
            self.assertTrue(stats.is_admin(789012))
            self.assertTrue(stats.is_admin(345678))
            self.assertFalse(stats.is_admin(999999))
        finally:
            os.environ.pop("ADMIN_USER_ID_2", None)
            os.environ.pop("ADMIN_USER_ID_3", None)

    def test_write_failure_does_not_raise(self):
        with patch.object(Path, "write_text", side_effect=PermissionError("read-only filesystem")):
            # 寫入失敗不得拋出例外，且記憶體中統計仍正常更新
            stats.record_query(301, county="花蓮縣")
        summary = stats.get_stats_summary()
        self.assertEqual(summary["total_users"], 1)
        self.assertEqual(summary["total_queries"], 1)

    def test_storage_respects_data_dir(self):
        added, favs = storage.toggle_favorite(501, "臺中市")
        self.assertTrue(added)
        self.assertEqual(favs, ["臺中市"])
        self.assertTrue((Path(self._tmp.name) / "favorites.json").exists())

    def test_format_stats_html(self):
        html_empty = stats.format_stats_html(stats.get_stats_summary())
        self.assertIn("管理員使用統計儀表板", html_empty)
        self.assertIn("尚無縣市查詢紀錄", html_empty)

        stats.record_query(401, county="臺北市")
        html_with_data = stats.format_stats_html(stats.get_stats_summary())
        self.assertIn("臺北市", html_with_data)
        self.assertIn("1 次", html_with_data)

    def test_make_stats_chart(self):
        try:
            from chart import make_stats_chart
        except ImportError:
            self.skipTest("matplotlib 未安裝於目前測試環境")

        # 空資料圖表不應崩潰
        buf_empty = make_stats_chart(stats.get_stats_summary())
        data_empty = buf_empty.read()
        self.assertTrue(data_empty.startswith(b"\x89PNG"))

        # 有資料圖表應產出有效 PNG
        stats.record_query(601, county="臺中市")
        stats.record_query(602, county="臺北市")
        stats.record_query(602, county="臺中市")
        buf = make_stats_chart(stats.get_stats_summary())
        data = buf.read()
        self.assertTrue(data.startswith(b"\x89PNG"))
        self.assertGreater(len(data), 5000)

    def test_daily_trend_and_export_and_reset(self):
        day1 = datetime(2026, 12, 5, 12, 0, tzinfo=stats.TW_TZ)
        day3 = datetime(2026, 12, 7, 12, 0, tzinfo=stats.TW_TZ)
        stats.record_query(701, county="臺北市", now=day1)
        stats.record_query(702, county="臺中市", now=day3)
        stats.record_query(701, county="臺中市", now=day3)

        self.assertEqual(sorted(stats.get_all_user_ids()), [701, 702])

        trend = stats.get_daily_trend(days=7, now=day3)
        self.assertEqual(len(trend), 7)
        self.assertEqual(trend[-1]["full_date"], "2026-12-07")
        self.assertEqual(trend[-1]["queries"], 2)
        self.assertEqual(trend[-1]["users"], 2)
        self.assertEqual(trend[-3]["full_date"], "2026-12-05")
        self.assertEqual(trend[-3]["queries"], 1)

        fname, csv_bytes = stats.export_stats_csv(now=day3)
        self.assertEqual(fname, "tw_aqi_stats_20261207.csv")
        self.assertTrue(csv_bytes.startswith(b"\xef\xbb\xbf"))  # UTF-8 BOM
        csv_text = csv_bytes.decode("utf-8-sig")
        self.assertIn("臺中市", csv_text)
        self.assertIn("2026-12-07", csv_text)

        self.assertTrue(stats.reset_stats())
        summary_after = stats.get_stats_summary(now=day3)
        self.assertEqual(summary_after["total_users"], 0)
        self.assertEqual(summary_after["total_queries"], 0)
        self.assertEqual(summary_after["top_counties"], [])

    def test_make_trend_chart(self):
        try:
            from chart import make_trend_chart
        except ImportError:
            self.skipTest("matplotlib 未安裝於目前測試環境")

        day = datetime(2026, 12, 7, 12, 0, tzinfo=stats.TW_TZ)
        stats.record_query(801, county="高雄市", now=day)
        trend = stats.get_daily_trend(days=7, now=day)
        buf = make_trend_chart(trend, stats.get_stats_summary(now=day))
        data = buf.read()
        self.assertTrue(data.startswith(b"\x89PNG"))
        self.assertGreater(len(data), 5000)


if __name__ == "__main__":
    unittest.main()
