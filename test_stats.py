from datetime import datetime, timezone
import io
import json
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

        stats.record_query(102, counties=["臺北市", "高雄市"], now=day1)
        stats.record_query(103, now=day1)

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
        before_midnight = datetime(2026, 12, 7, 15, 59, tzinfo=timezone.utc)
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

        for raw in ["123456，789012", "123456、789012", "123456 789012", "123456;789012", '"123456, 789012"']:
            os.environ["ADMIN_USER_ID"] = raw
            self.assertTrue(stats.is_admin(123456), raw)
            self.assertTrue(stats.is_admin(789012), raw)
            self.assertFalse(stats.is_admin(111111), raw)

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

        buf_empty = make_stats_chart(stats.get_stats_summary())
        data_empty = buf_empty.read()
        self.assertTrue(data_empty.startswith(b"\x89PNG"))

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
        self.assertTrue(csv_bytes.startswith(b"\xef\xbb\xbf"))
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

    def test_weekly_scheduler(self):
        try:
            import scheduler
        except ImportError:
            self.skipTest("requests 未安裝於目前測試環境")

        scheduler.reset_cache()
        self.assertEqual(scheduler.parse_time_str("7:30"), "07:30")
        self.assertEqual(scheduler.parse_time_str("07：15"), "07:15")
        self.assertEqual(scheduler.parse_time_str("1830"), "18:30")
        self.assertIsNone(scheduler.parse_time_str("25:99"))

        self.assertEqual(scheduler.format_days_label([0, 1, 2, 3, 4]), "每週一～五（平日）")
        self.assertEqual(scheduler.format_days_label([0, 2, 4]), "每週一、三、五")

        ok, _, entry = scheduler.add_schedule(901, "臺中市", [0, 2, 4], "07:30")
        self.assertTrue(ok)
        self.assertIsNotNone(entry)

        mon_730 = datetime(2026, 12, 7, 7, 30, tzinfo=stats.TW_TZ)
        tue_730 = datetime(2026, 12, 8, 7, 30, tzinfo=stats.TW_TZ)

        self.assertEqual(scheduler.pop_due_schedules(now=tue_730), [])
        due1 = scheduler.pop_due_schedules(now=mon_730)
        self.assertEqual(len(due1), 1)
        self.assertEqual(due1[0][0], 901)
        self.assertEqual(due1[0][1]["county"], "臺中市")

        self.assertEqual(scheduler.pop_due_schedules(now=mon_730), [])

        toggled = scheduler.toggle_schedule(901, entry["id"])
        self.assertFalse(toggled["enabled"])
        self.assertTrue(scheduler.delete_schedule(901, entry["id"]))
        self.assertEqual(scheduler.get_user_schedules(901), [])
        scheduler.reset_cache()

    def test_cloud_sync_pull(self):
        try:
            import cloud_sync
        except ImportError:
            self.skipTest("requests 未安裝於目前測試環境")

        os.environ["GIST_ID"] = "fake_gist_id"
        os.environ["GIST_TOKEN"] = "fake_token"
        try:
            class _Resp:
                def raise_for_status(self):
                    return None
                def json(self):
                    return {
                        "files": {
                            "schedules.json": {"content": '{"123": [{"id": "abc", "county": "臺北市", "days": [0], "time": "08:00", "enabled": true}]}'}
                        }
                    }

            with patch.object(cloud_sync.requests, "get", return_value=_Resp()):
                restored = cloud_sync.pull_all_from_gist(Path(self._tmp.name))
            self.assertTrue(restored.get("schedules.json"))
            self.assertTrue((Path(self._tmp.name) / "schedules.json").exists())
        finally:
            os.environ.pop("GIST_ID", None)
            os.environ.pop("GIST_TOKEN", None)



class LLMAutoRepairTests(unittest.TestCase):
    def setUp(self):
        try:
            import ai_chat
            import monitor
        except ImportError as exc:
            self.skipTest(f"missing test dependency: {exc}")

        self.ai_chat = ai_chat
        self.monitor = monitor
        self._old_env = {
            k: os.environ.get(k)
            for k in ("LLM_API_KEY", "LLM_MODEL", "LLM_BASE_URL", "LLM_FALLBACK_MODELS")
        }
        os.environ["LLM_API_KEY"] = "test-api-key"
        os.environ["LLM_MODEL"] = "openai/gpt-oss-120b"
        os.environ["LLM_BASE_URL"] = "https://api.groq.com/openai/v1"
        os.environ.pop("LLM_FALLBACK_MODELS", None)
        ai_chat.reset_llm_runtime_state()

    def tearDown(self):
        if hasattr(self, "ai_chat"):
            self.ai_chat.reset_llm_runtime_state()
        for k, v in getattr(self, "_old_env", {}).items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    @staticmethod
    def _mock_resp(status_code: int, payload: dict | None = None, text: str = ""):
        class _Resp:
            def __init__(self):
                self.status_code = status_code
                self._payload = payload if payload is not None else {}
                self.text = text

            def json(self):
                return self._payload

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(f"HTTP {self.status_code}")

        return _Resp()

    def test_list_llm_models_and_health_compat(self):
        resp = self._mock_resp(
            200,
            {"data": [{"id": "openai/gpt-oss-120b"}, {"id": "llama-3.3-70b-versatile"}]},
        )
        with patch.object(self.monitor.requests, "get", return_value=resp):
            ok, detail, models = self.monitor.list_llm_models("https://api.groq.com/openai/v1", "k")
            ok_compat, detail_compat = self.monitor.check_llm_health("https://api.groq.com/openai/v1", "k")
        self.assertTrue(ok)
        self.assertEqual(detail, "OK")
        self.assertEqual(models, {"openai/gpt-oss-120b", "llama-3.3-70b-versatile"})
        self.assertTrue(ok_compat)
        self.assertEqual(detail_compat, "OK")

    def test_429_failover_and_sticky_circuit_breaker(self):
        called_models: list[str] = []

        def fake_post(url, headers=None, json=None, timeout=None):
            model = json["model"]
            called_models.append(model)
            if model == "openai/gpt-oss-120b":
                return self._mock_resp(429, {"error": {"message": "rate limit reached"}})
            return self._mock_resp(200, {"choices": [{"message": {"content": "hello from backup"}}]})

        with patch.object(self.ai_chat.requests, "post", side_effect=fake_post), \
             patch.object(self.ai_chat, "report_issue") as mock_report:
            reply1 = self.ai_chat.ask_llm(1001, "hi", keep_history=False)
            reply2 = self.ai_chat.ask_llm(1002, "hi again", keep_history=False)

        self.assertEqual(reply1, "hello from backup")
        self.assertEqual(reply2, "hello from backup")
        # Second request skips the cooled-down primary model directly.
        self.assertEqual(
            called_models,
            ["openai/gpt-oss-120b", "llama-3.3-70b-versatile", "llama-3.3-70b-versatile"],
        )
        self.assertEqual(self.ai_chat.get_active_llm_model(), "llama-3.3-70b-versatile")
        self.assertTrue(self.ai_chat.get_llm_status()["failover_active"])
        self.assertTrue(mock_report.called)
        self.assertEqual(mock_report.call_args.args[0], "llm_failover")

    def test_connection_error_retries_next_candidate(self):
        called_models: list[str] = []

        def fake_post(url, headers=None, json=None, timeout=None):
            model = json["model"]
            called_models.append(model)
            if model == "openai/gpt-oss-120b":
                raise self.ai_chat.requests.ConnectionError("connection reset by peer")
            return self._mock_resp(200, {"choices": [{"message": {"content": "recovered reply"}}]})

        with patch.object(self.ai_chat.requests, "post", side_effect=fake_post), \
             patch.object(self.ai_chat, "report_issue"):
            reply = self.ai_chat.ask_llm(1003, "test", keep_history=False)

        self.assertEqual(reply, "recovered reply")
        self.assertEqual(called_models, ["openai/gpt-oss-120b", "llama-3.3-70b-versatile"])

    def test_probe_detects_missing_model_and_auto_repairs(self):
        catalog = {"llama-3.3-70b-versatile", "llama-3.1-8b-instant"}
        probed: list[str] = []

        def fake_post(url, headers=None, json=None, timeout=None):
            probed.append(json["model"])
            return self._mock_resp(200, {"choices": [{"message": {"content": "ok"}}]})

        with patch.object(self.ai_chat, "list_llm_models", return_value=(True, "OK", catalog)), \
             patch.object(self.ai_chat.requests, "post", side_effect=fake_post):
            res = self.ai_chat.probe_and_repair_llm(force_probe=False)

        self.assertTrue(res["ok"])
        self.assertTrue(res["repaired"])
        self.assertEqual(res["active_model"], "llama-3.3-70b-versatile")
        self.assertEqual(self.ai_chat.get_active_llm_model(), "llama-3.3-70b-versatile")
        self.assertEqual(probed, ["llama-3.3-70b-versatile"])

    def test_probe_auto_restores_primary_after_cooldown_expires(self):
        # Put the runtime into failover with an already-expired cooldown on primary.
        self.ai_chat._promote_active_model("llama-3.3-70b-versatile")
        self.ai_chat._model_cooldown_until["openai/gpt-oss-120b"] = 0.0
        catalog = {"openai/gpt-oss-120b", "llama-3.3-70b-versatile"}

        def fake_post(url, headers=None, json=None, timeout=None):
            self.assertEqual(json["model"], "openai/gpt-oss-120b")
            return self._mock_resp(200, {"choices": [{"message": {"content": "ok"}}]})

        with patch.object(self.ai_chat, "list_llm_models", return_value=(True, "OK", catalog)), \
             patch.object(self.ai_chat.requests, "post", side_effect=fake_post):
            res = self.ai_chat.probe_and_repair_llm(force_probe=False)

        self.assertTrue(res["ok"])
        self.assertTrue(res["repaired"])
        self.assertTrue(res.get("restored_primary"))
        self.assertEqual(self.ai_chat.get_active_llm_model(), "openai/gpt-oss-120b")
        self.assertFalse(self.ai_chat.get_llm_status()["failover_active"])

    def test_auth_401_fails_fast_without_fallback(self):
        called_models: list[str] = []

        def fake_post(url, headers=None, json=None, timeout=None):
            called_models.append(json["model"])
            return self._mock_resp(401, {"error": {"message": "invalid api key"}})

        with patch.object(self.ai_chat.requests, "post", side_effect=fake_post), \
             patch.object(self.ai_chat, "report_issue") as mock_report:
            reply = self.ai_chat.ask_llm(1004, "test", keep_history=False)

        self.assertIn("401", reply)
        self.assertEqual(called_models, ["openai/gpt-oss-120b"])
        self.assertEqual(mock_report.call_args.args[0], "llm_auth")

        with patch.object(
            self.ai_chat,
            "list_llm_models",
            return_value=(False, "HTTP 401（LLM_API_KEY 無效或已失效）", set()),
        ):
            res = self.ai_chat.probe_and_repair_llm(force_probe=True)
        self.assertFalse(res["ok"])
        self.assertTrue(res["auth_error"])

    def test_all_candidates_down_triggers_llm_down_alert(self):
        def fake_post(url, headers=None, json=None, timeout=None):
            return self._mock_resp(503, {"error": {"message": "service unavailable"}})

        with patch.object(self.ai_chat.requests, "post", side_effect=fake_post), \
             patch.object(self.ai_chat, "report_issue") as mock_report:
            reply = self.ai_chat.ask_llm(1005, "test", keep_history=False)

        self.assertIn("現在連不到問答服務", reply)
        self.assertEqual(mock_report.call_args.args[0], "llm_down")

        with patch.object(self.ai_chat, "list_llm_models", return_value=(False, "HTTP 503", set())), \
             patch.object(self.ai_chat.requests, "post", side_effect=fake_post):
            res = self.ai_chat.probe_and_repair_llm(force_probe=True)
        self.assertFalse(res["ok"])
        self.assertFalse(res["repaired"])

    def test_generic_400_does_not_quarantine_model_but_deprecated_does(self):
        def fake_generic_400(url, headers=None, json=None, timeout=None):
            if json["model"] == "openai/gpt-oss-120b":
                return self._mock_resp(400, {"error": {"message": "context length exceeded"}})
            return self._mock_resp(200, {"choices": [{"message": {"content": "ok"}}]})

        with patch.object(self.ai_chat.requests, "post", side_effect=fake_generic_400), \
             patch.object(self.ai_chat, "report_issue"):
            reply = self.ai_chat.ask_llm(1010, "hi", keep_history=False)
        self.assertEqual(reply, "ok")
        self.assertNotIn("openai/gpt-oss-120b", self.ai_chat.get_llm_status()["cooled_down_models"])

        self.ai_chat.reset_llm_runtime_state()

        def fake_deprecated_400(url, headers=None, json=None, timeout=None):
            if json["model"] == "openai/gpt-oss-120b":
                return self._mock_resp(400, {"error": {"message": "model has been decommissioned"}})
            return self._mock_resp(200, {"choices": [{"message": {"content": "ok2"}}]})

        with patch.object(self.ai_chat.requests, "post", side_effect=fake_deprecated_400), \
             patch.object(self.ai_chat, "report_issue"):
            reply2 = self.ai_chat.ask_llm(1011, "hi", keep_history=False)
        self.assertEqual(reply2, "ok2")
        cooled = self.ai_chat.get_llm_status()["cooled_down_models"]
        self.assertIn("openai/gpt-oss-120b", cooled)
        self.assertGreater(cooled["openai/gpt-oss-120b"], 1000)

    def test_429_respects_retry_after_and_transient_streak(self):
        resp_429 = self._mock_resp(429, {"error": {"message": "rate limit"}})
        resp_429.headers = {"Retry-After": "45"}
        self.assertEqual(self.ai_chat._parse_retry_after(resp_429), 45.0)
        resp_bad = self._mock_resp(429, {})
        resp_bad.headers = {"Retry-After": "not-a-number"}
        self.assertIsNone(self.ai_chat._parse_retry_after(resp_bad))

        self.assertIsNone(self.ai_chat._record_model_failure("m1"))
        self.assertNotIn("m1", self.ai_chat.get_llm_status()["cooled_down_models"])
        cd = self.ai_chat._record_model_failure("m1")
        self.assertEqual(cd, self.ai_chat.MODEL_BACKOFF_STEPS[1])
        self.assertIn("m1", self.ai_chat.get_llm_status()["cooled_down_models"])

    def test_401_user_reply_hides_render_internals(self):
        with patch.object(
            self.ai_chat.requests,
            "post",
            return_value=self._mock_resp(401, {"error": {"message": "invalid api key"}}),
        ), patch.object(self.ai_chat, "report_issue"):
            reply = self.ai_chat.ask_llm(1012, "hi", keep_history=False)
        self.assertIn("401", reply)
        self.assertNotIn("Render", reply)
        self.assertNotIn("LLM_API_KEY", reply)


class FullStackSelfHealTests(unittest.TestCase):
    def setUp(self):
        try:
            import aqi_api
            import cloud_sync
            import scheduler
        except ImportError as exc:
            self.skipTest(f"missing test dependency: {exc}")

        self.aqi_api = aqi_api
        self.cloud_sync = cloud_sync
        self.scheduler = scheduler
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = {
            k: os.environ.get(k)
            for k in ("DATA_DIR", "MOENV_API_KEY", "GIST_ID", "GIST_TOKEN")
        }
        os.environ["DATA_DIR"] = self._tmp.name
        os.environ["MOENV_API_KEY"] = "test-moenv-key"
        os.environ.pop("GIST_ID", None)
        os.environ.pop("GIST_TOKEN", None)
        aqi_api.clear_cache()
        cloud_sync.reset_sync_runtime_state()
        scheduler.reset_cache()

    def tearDown(self):
        if hasattr(self, "aqi_api"):
            self.aqi_api.clear_cache()
        if hasattr(self, "cloud_sync"):
            self.cloud_sync.reset_sync_runtime_state()
        if hasattr(self, "scheduler"):
            self.scheduler.reset_cache()
        for k, v in getattr(self, "_old_env", {}).items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if hasattr(self, "_tmp"):
            self._tmp.cleanup()

    def test_moenv_disk_snapshot_recovery_on_cold_start_outage(self):
        class _OkResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "records": [
                        {
                            "sitename": "中山",
                            "county": "臺北市",
                            "aqi": "42",
                            "pm2.5": "11",
                            "status": "良好",
                            "publishtime": "2026-12-09 10:00",
                        }
                    ]
                }

        with patch.object(self.aqi_api.requests, "get", return_value=_OkResp()):
            live = self.aqi_api.fetch_all(force=True)
        self.assertEqual(len(live), 1)
        self.assertTrue((Path(self._tmp.name) / "aqi_cache_snapshot.json").exists())

        # Simulate container restart (empty in-memory cache) during MOENV outage.
        self.aqi_api.clear_cache()
        with patch.object(
            self.aqi_api.requests,
            "get",
            side_effect=self.aqi_api.requests.ConnectionError("moenv unreachable"),
        ), patch.object(self.aqi_api.time, "sleep", return_value=None):
            res = self.aqi_api.heal_moenv_api(force=True)

        self.assertTrue(res["ok"])
        self.assertTrue(res["repaired"])
        self.assertTrue(self.aqi_api.is_using_stale_cache())
        self.assertEqual(self.aqi_api.get_cache_info()["station_count"], 1)

    def test_moenv_heal_retries_after_transient_error(self):
        attempts = {"count": 0}

        class _OkResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "records": [
                        {"sitename": "板橋", "county": "新北市", "aqi": "55", "pm2.5": "16", "status": "普通"}
                    ]
                }

        def flaky_get(*args, **kwargs):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise self.aqi_api.requests.Timeout("transient timeout")
            return _OkResp()

        with patch.object(self.aqi_api.requests, "get", side_effect=flaky_get), \
             patch.object(self.aqi_api.time, "sleep", return_value=None):
            res = self.aqi_api.heal_moenv_api(force=True)

        self.assertTrue(res["ok"])
        self.assertEqual(attempts["count"], 2)
        self.assertFalse(self.aqi_api.is_using_stale_cache())

    def test_storage_heal_quarantines_corrupt_json_and_restores_from_gist(self):
        data_dir = Path(self._tmp.name)
        (data_dir / "favorites.json").write_text("{corrupt json", encoding="utf-8")
        (data_dir / "schedules.json").write_text('["not-a-dict"]', encoding="utf-8")
        os.environ["GIST_ID"] = "gist-123"
        os.environ["GIST_TOKEN"] = "token-abc"

        class _GistResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "files": {
                        "favorites.json": {"content": '{"101": ["臺北市"]}'},
                        "schedules.json": {"content": '{"101": []}'},
                    }
                }

        with patch.object(self.cloud_sync.requests, "get", return_value=_GistResp()):
            res = self.cloud_sync.heal_local_storage(data_dir)

        self.assertTrue(res["ok"])
        self.assertTrue(res["repaired"])
        self.assertEqual(json.loads((data_dir / "favorites.json").read_text(encoding="utf-8")), {"101": ["臺北市"]})
        self.assertEqual(json.loads((data_dir / "schedules.json").read_text(encoding="utf-8")), {"101": []})
        corrupt_backups = list(data_dir.glob("*.corrupt.*"))
        self.assertEqual(len(corrupt_backups), 2)

    def test_storage_heal_reinitializes_corrupt_json_without_gist(self):
        data_dir = Path(self._tmp.name)
        (data_dir / "usage_stats.json").write_text("{{{truncated", encoding="utf-8")
        (data_dir / "favorites.json").write_text("[]", encoding="utf-8")

        res = self.cloud_sync.heal_local_storage(data_dir)
        self.assertTrue(res["ok"])
        self.assertTrue(res["repaired"])
        self.assertEqual(json.loads((data_dir / "usage_stats.json").read_text(encoding="utf-8")), {})
        self.assertEqual(json.loads((data_dir / "favorites.json").read_text(encoding="utf-8")), {})

    def test_cloud_sync_requeues_failed_batch_and_heals(self):
        os.environ["GIST_ID"] = "gist-123"
        os.environ["GIST_TOKEN"] = "token-abc"
        data_dir = Path(self._tmp.name)

        self.cloud_sync.push_file_async("favorites.json", '{"1": ["臺中市"]}', delay=60.0)
        with patch.object(
            self.cloud_sync.requests,
            "patch",
            side_effect=self.cloud_sync.requests.ConnectionError("github 503"),
        ):
            ok = self.cloud_sync.flush_now()

        self.assertFalse(ok)
        st = self.cloud_sync.get_sync_status()
        self.assertEqual(st["pending_count"], 1)
        self.assertEqual(st["consecutive_failures"], 1)

        class _PatchOk:
            def raise_for_status(self):
                return None

        with patch.object(self.cloud_sync.requests, "patch", return_value=_PatchOk()):
            heal_res = self.cloud_sync.heal_cloud_sync(data_dir)

        self.assertTrue(heal_res["ok"])
        self.assertTrue(heal_res["repaired"])
        self.assertEqual(self.cloud_sync.get_sync_status()["pending_count"], 0)
        self.assertEqual(self.cloud_sync.get_sync_status()["consecutive_failures"], 0)

    def test_scheduler_disables_unreachable_user_schedules(self):
        ok1, _, _ = self.scheduler.add_schedule(999, "臺北市", [0, 1, 2], "08:00")
        ok2, _, _ = self.scheduler.add_schedule(999, "高雄市", [0, 1, 2], "18:00")
        self.assertTrue(ok1 and ok2)
        self.assertEqual(self.scheduler.get_total_schedule_count(), 2)

        disabled = self.scheduler.disable_user_schedules(999)
        self.assertEqual(disabled, 2)
        self.assertEqual(self.scheduler.get_total_schedule_count(), 0)
        mon_800 = datetime(2026, 12, 7, 8, 0, tzinfo=stats.TW_TZ)
        self.assertEqual(self.scheduler.pop_due_schedules(now=mon_800), [])

    def test_bot_module_compiles_with_full_self_heal_entrypoint(self):
        bot_file = Path(__file__).with_name("bot.py")
        admin_file = Path(__file__).with_name("admin.py")
        bot_src = bot_file.read_text(encoding="utf-8")
        admin_src = admin_file.read_text(encoding="utf-8")
        compile(bot_src, str(bot_file), "exec")
        compile(admin_src, str(admin_file), "exec")
        self.assertIn("async def _run_system_self_heal(", admin_src)
        self.assertIn('CommandHandler("heal", heal_cmd)', admin_src)
        self.assertIn("register_admin_handlers(app)", bot_src)


class HardeningAndMemoryTests(unittest.TestCase):
    def setUp(self):
        try:
            import ai_chat
            import aqi_api
            import cloud_sync
            import monitor
        except ImportError as exc:
            self.skipTest(f"missing test dependency: {exc}")
        self.monitor = monitor
        self.aqi_api = aqi_api
        self.ai_chat = ai_chat
        self.cloud_sync = cloud_sync

    def test_get_memory_rss_mb_parses_proc_status(self):
        fake_proc = "Name:\tpython3\nVmSize:\t204800 kB\nVmRSS:\t131072 kB\n"
        with patch("builtins.open", return_value=io.StringIO(fake_proc)):
            rss = self.monitor.get_memory_rss_mb()
        self.assertEqual(rss, 128.0)

    def test_heal_memory_usage_triggers_gc_above_threshold(self):
        with patch.object(self.monitor, "get_memory_rss_mb", side_effect=[405.0, 310.0]), \
             patch.object(self.monitor.gc, "collect") as mock_gc:
            res = self.monitor.heal_memory_usage(warn_mb=380.0, critical_mb=450.0)
        self.assertTrue(res["ok"])
        self.assertTrue(res["repaired"])
        self.assertEqual(res["rss_mb"], 310.0)
        self.assertTrue(mock_gc.called)

    def test_heal_memory_usage_reports_critical_when_still_high(self):
        with patch.object(self.monitor, "get_memory_rss_mb", side_effect=[470.0, 462.0]), \
             patch.object(self.monitor.gc, "collect"):
            res = self.monitor.heal_memory_usage(warn_mb=380.0, critical_mb=450.0)
        self.assertFalse(res["ok"])
        self.assertEqual(res["rss_mb"], 462.0)

    def test_pooled_http_session_used_in_production_modules(self):
        class _FakeSession:
            def __init__(self):
                self.calls = []

            def get(self, url, **kwargs):
                self.calls.append(("GET", url))
                return "ok-get"

            def post(self, url, **kwargs):
                self.calls.append(("POST", url))
                return "ok-post"

            def patch(self, url, **kwargs):
                self.calls.append(("PATCH", url))
                return "ok-patch"

        sess = _FakeSession()
        with patch.object(self.aqi_api, "_HTTP_SESSION", sess), \
             patch.object(self.ai_chat, "_HTTP_SESSION", sess), \
             patch.object(self.cloud_sync, "_HTTP_SESSION", sess), \
             patch.object(self.monitor, "_HTTP_SESSION", sess):
            self.assertEqual(self.aqi_api._http_get("https://example.com/aqi"), "ok-get")
            self.assertEqual(self.ai_chat._http_post("https://example.com/llm"), "ok-post")
            self.assertEqual(self.cloud_sync._http_patch("https://example.com/gist"), "ok-patch")
            self.assertEqual(self.monitor._http_get("https://example.com/models"), "ok-get")
        self.assertEqual(len(sess.calls), 4)

    def test_bot_hardening_checks_present(self):
        bot_file = Path(__file__).with_name("bot.py")
        admin_file = Path(__file__).with_name("admin.py")
        kb_file = Path(__file__).with_name("keyboards.py")
        bot_src = bot_file.read_text(encoding="utf-8")
        admin_src = admin_file.read_text(encoding="utf-8")
        kb_src = kb_file.read_text(encoding="utf-8")
        compile(bot_src, str(bot_file), "exec")
        compile(admin_src, str(admin_file), "exec")
        compile(kb_src, str(kb_file), "exec")
        self.assertIn("hmac.compare_digest", bot_src)
        self.assertNotIn("⭐", bot_src)
        self.assertNotIn("⭐", admin_src)
        self.assertNotIn("⭐", kb_src)
        self.assertIn("asyncio.to_thread(toggle_favorite", bot_src)
        self.assertIn("except RetryAfter", admin_src)
        self.assertIn("heal_memory_usage", admin_src)


class ThresholdAlertTests(unittest.TestCase):
    def setUp(self):
        try:
            import scheduler as sched_mod
        except ImportError as exc:
            self.skipTest(f"missing test dependency: {exc}")
        self.scheduler = sched_mod
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_data_dir = os.environ.get("DATA_DIR")
        os.environ["DATA_DIR"] = self.tmp.name
        self.scheduler.reset_cache()

    def tearDown(self):
        self.scheduler.reset_cache()
        if self.prev_data_dir is None:
            os.environ.pop("DATA_DIR", None)
        else:
            os.environ["DATA_DIR"] = self.prev_data_dir
        self.tmp.cleanup()

    def test_parse_threshold_int_variants_and_bounds(self):
        self.assertEqual(self.scheduler.parse_threshold_int("101"), 101)
        self.assertEqual(self.scheduler.parse_threshold_int("AQI 120"), 120)
        self.assertEqual(self.scheduler.parse_threshold_int(">= 85"), 85)
        self.assertEqual(self.scheduler.parse_threshold_int("超過150"), 150)
        self.assertIsNone(self.scheduler.parse_threshold_int("0"))
        self.assertIsNone(self.scheduler.parse_threshold_int("501"))
        self.assertIsNone(self.scheduler.parse_threshold_int("abc"))

    def test_add_update_toggle_delete_county_and_station_alerts(self):
        ok1, _, a1 = self.scheduler.add_alert(1001, "county", "臺中市", 101)
        ok2, _, a2 = self.scheduler.add_alert(1001, "station", "西屯", 120)
        self.assertTrue(ok1 and ok2)
        self.assertEqual(self.scheduler.get_total_alert_count(), 2)

        # Updating same target overrides threshold instead of duplicating
        ok_upd, _, a1_upd = self.scheduler.add_alert(1001, "county", "臺中市", 135)
        self.assertTrue(ok_upd)
        self.assertEqual(a1_upd["id"], a1["id"])
        self.assertEqual(a1_upd["threshold"], 135)
        self.assertEqual(len(self.scheduler.get_user_alerts(1001)), 2)

        toggled = self.scheduler.toggle_alert(1001, a2["id"])
        self.assertFalse(toggled["enabled"])
        self.assertEqual(self.scheduler.get_total_alert_count(), 1)

        self.assertTrue(self.scheduler.delete_alert(1001, a1["id"]))
        self.assertEqual(len(self.scheduler.get_user_alerts(1001)), 1)

    def test_county_peak_trigger_hysteresis_rearm_and_repeat_cooldown(self):
        self.scheduler.add_alert(2002, "county", "臺中市", 100)
        sites_high = [
            {"county": "臺中市", "sitename": "豐原", "aqi": 72, "pm25": 20.0},
            {"county": "臺中市", "sitename": "西屯", "aqi": 115, "pm25": 42.0},
        ]
        t0 = 1_700_000_000.0
        fired1 = self.scheduler.evaluate_threshold_alerts(sites_high, now_ts=t0)
        self.assertEqual(len(fired1), 1)
        self.assertEqual(fired1[0][0], 2002)
        self.assertEqual(fired1[0][2], 115)

        # Still high 30 min later -> suppressed by in_alert cooldown
        fired2 = self.scheduler.evaluate_threshold_alerts(sites_high, now_ts=t0 + 1800)
        self.assertEqual(fired2, [])

        # Slight dip to 95 (within 10-point hysteresis band) -> stays armed in_alert
        sites_dip = [{"county": "臺中市", "sitename": "西屯", "aqi": 95, "pm25": 30.0}]
        self.assertEqual(self.scheduler.evaluate_threshold_alerts(sites_dip, now_ts=t0 + 3600), [])
        self.assertEqual(self.scheduler.evaluate_threshold_alerts(sites_high, now_ts=t0 + 5400), [])

        # Drops to 88 (<= 100 - 10) -> re-arms, so next spike triggers immediately
        sites_cool = [{"county": "臺中市", "sitename": "西屯", "aqi": 88, "pm25": 24.0}]
        self.assertEqual(self.scheduler.evaluate_threshold_alerts(sites_cool, now_ts=t0 + 7200), [])
        fired3 = self.scheduler.evaluate_threshold_alerts(sites_high, now_ts=t0 + 9000)
        self.assertEqual(len(fired3), 1)

        # Continuously high beyond 6-hour repeat cooldown -> allows one reminder
        fired4 = self.scheduler.evaluate_threshold_alerts(
            sites_high,
            now_ts=t0 + 9000 + self.scheduler.ALERT_REPEAT_COOLDOWN_SEC + 10,
        )
        self.assertEqual(len(fired4), 1)

    def test_station_alert_matches_exact_station_only(self):
        self.scheduler.add_alert(3003, "station", "板橋", 90)
        sites = [
            {"county": "新北市", "sitename": "新莊", "aqi": 140, "pm25": 48.0},
            {"county": "新北市", "sitename": "板橋", "aqi": 82, "pm25": 22.0},
        ]
        self.assertEqual(self.scheduler.evaluate_threshold_alerts(sites, now_ts=1_700_000_000.0), [])
        sites[1]["aqi"] = 96
        fired = self.scheduler.evaluate_threshold_alerts(sites, now_ts=1_700_001_800.0)
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0][1]["target"], "板橋")
        self.assertEqual(fired[0][2], 96)

    def test_disable_user_alerts_for_blocked_user(self):
        self.scheduler.add_alert(4004, "county", "高雄市", 101)
        self.scheduler.add_alert(4004, "station", "左營", 120)
        disabled = self.scheduler.disable_user_alerts(4004)
        self.assertEqual(disabled, 2)
        self.assertEqual(self.scheduler.get_total_alert_count(), 0)

    def test_alerts_cloud_sync_and_bot_wiring(self):
        import cloud_sync
        self.assertIn("alerts.json", cloud_sync.MANAGED_FILES)
        bot_file = Path(__file__).with_name("bot.py")
        source = bot_file.read_text(encoding="utf-8")
        compile(source, str(bot_file), "exec")
        self.assertIn('CommandHandler("alert", alert_cmd)', source)
        self.assertIn("evaluate_threshold_alerts", source)
        self.assertIn("_check_and_dispatch_threshold_alerts", source)
        self.assertNotIn("⭐", source)



class ModularArchitectureTests(unittest.TestCase):
    def test_keyboards_and_admin_have_no_circular_bot_imports(self):
        kb_src = Path(__file__).with_name("keyboards.py").read_text(encoding="utf-8")
        admin_src = Path(__file__).with_name("admin.py").read_text(encoding="utf-8")
        self.assertNotIn("import bot", kb_src)
        self.assertNotIn("from bot ", kb_src)
        self.assertNotIn("import admin", kb_src)
        self.assertNotIn("from admin ", kb_src)
        self.assertNotIn("import bot", admin_src)
        self.assertNotIn("from bot ", admin_src)
        self.assertIn("def main_menu_inline_v2(", kb_src)
        self.assertIn("def admin_panel_inline(", kb_src)
        self.assertIn("def configure_admin_runtime(", admin_src)
        self.assertIn("async def handle_admin_callback(", admin_src)

    def test_dockerfile_copies_modular_files(self):
        df_src = Path(__file__).with_name("Dockerfile").read_text(encoding="utf-8")
        # A wildcard copy covers every module, so a new file can never be
        # silently left out of the image the way an explicit list can.
        self.assertIn("COPY *.py", df_src)



class ReliabilityAndAsyncTests(unittest.TestCase):
    def setUp(self):
        try:
            import ai_chat
        except ImportError as exc:
            self.skipTest(f"missing test dependency: {exc}")
        self.ai_chat = ai_chat
        self.ai_chat.reset_llm_runtime_state()

    def tearDown(self):
        self.ai_chat.reset_llm_runtime_state()

    def test_ai_memory_ttl_and_oldest_eviction_preserves_active_users(self):
        now = 10_000.0
        with self.ai_chat._lock:
            # Expired user (older than HISTORY_TTL_SEC)
            self.ai_chat._histories[1] = [{"role": "user", "content": "old"}]
            self.ai_chat._last_call[1] = now - self.ai_chat.HISTORY_TTL_SEC - 60.0
            # Active user
            self.ai_chat._histories[2] = [{"role": "user", "content": "recent"}]
            self.ai_chat._last_call[2] = now - 30.0
        removed = self.ai_chat.prune_ai_memory(now=now)
        self.assertEqual(removed, 1)
        self.assertNotIn(1, self.ai_chat._histories)
        self.assertNotIn(1, self.ai_chat._last_call)
        self.assertIn(2, self.ai_chat._histories)

        # Overflow cap evicts oldest entries without wiping newest active user
        with self.ai_chat._lock:
            for uid in range(100, 100 + self.ai_chat.MAX_USERS_IN_MEM + 10):
                self.ai_chat._histories[uid] = [{"role": "user", "content": "hi"}]
                self.ai_chat._last_call[uid] = now - 500.0 + (uid - 100)
        removed_cap = self.ai_chat.prune_ai_memory(now=now)
        self.assertGreaterEqual(removed_cap, 10)
        self.assertLessEqual(len(self.ai_chat._histories), self.ai_chat.MAX_USERS_IN_MEM)
        self.assertIn(2, self.ai_chat._histories)

    def test_bot_async_io_and_graceful_shutdown_hardening(self):
        bot_src = Path(__file__).with_name("bot.py").read_text(encoding="utf-8")
        admin_src = Path(__file__).with_name("admin.py").read_text(encoding="utf-8")
        self.assertIn("await asyncio.to_thread(\n        report_issue,", bot_src)
        self.assertIn("await asyncio.to_thread(get_favorites, user_id)", bot_src)
        self.assertIn("await asyncio.to_thread(set_ai_chat_mode, user_id, True)", bot_src)
        self.assertIn("await asyncio.to_thread(add_schedule,", bot_src)
        self.assertIn("asyncio.gather(*tasks_to_stop, return_exceptions=True)", bot_src)
        self.assertIn("prune_ai_memory()", admin_src)

    def test_github_actions_ci_workflow_present(self):
        ci_file = Path(__file__).parent / ".github" / "workflows" / "ci.yml"
        self.assertTrue(ci_file.exists())
        ci_text = ci_file.read_text(encoding="utf-8")
        self.assertIn("python -m py_compile *.py", ci_text)
        self.assertIn("python -m unittest test_stats.py -v", ci_text)



class TelegramInterfaceV2Tests(unittest.TestCase):
    """Interface (v2): menu sections, back/home rows, personalization,
    dashboard header, shared formatting, command list, expired buttons."""

    def setUp(self):
        try:
            import keyboards as kb
            import aqi_api as api
            import storage as store
        except ImportError as exc:
            self.skipTest(f"missing test dependency: {exc}")
        self.kb = kb
        self.api = api
        self.store = store
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_data_dir = os.environ.get("DATA_DIR")
        os.environ["DATA_DIR"] = self.tmp.name

    def tearDown(self):
        if self.prev_data_dir is None:
            os.environ.pop("DATA_DIR", None)
        else:
            os.environ["DATA_DIR"] = self.prev_data_dir
        self.tmp.cleanup()

    @staticmethod
    def _callbacks(markup):
        return [b.callback_data for row in markup.inline_keyboard for b in row]

    @staticmethod
    def _labels(markup):
        return [b.text for row in markup.inline_keyboard for b in row]

    def test_main_menu_v2_sections_and_callbacks(self):
        menu = self.kb.main_menu_inline_v2()
        cbs = self._callbacks(menu)
        for cb in ("overview", "rank", "favs", "pk_pick1", "pol_menu",
                   "guide:aqi", "ntf:list", "alt:list", "ai:open",
                   "region:north", "region:central", "region:south",
                   "region:east_island"):
            self.assertIn(cb, cbs)
        # Personal quick chips come first when personalization is known.
        menu2 = self.kb.main_menu_inline_v2(
            favorites=["高雄市", "臺南市"], home_county="臺中市", last_county="新竹市")
        first_row = [b.text for b in menu2.inline_keyboard[0]]
        self.assertTrue(any("臺中市" in t for t in first_row))
        labels = self._labels(menu2)
        self.assertTrue(any("高雄市" in t for t in labels))
        self.assertTrue(any("新竹市" in t for t in labels))

    def test_every_v2_screen_has_home_button(self):
        # Main menu itself is home, so it carries no home button.
        screens = [
            self.kb.notify_list_inline_v2(1),
            self.kb.notify_region_inline_v2(),
            self.kb.notify_counties_inline_v2("north"),
            self.kb.notify_days_inline_v2({0, 1}),
            self.kb.notify_time_inline_v2(),
            self.kb.alert_list_inline_v2(1),
            self.kb.alert_region_inline_v2("county"),
            self.kb.alert_region_inline_v2("station"),
            self.kb.alert_counties_inline_v2("south", "county"),
            self.kb.alert_stations_inline_v2("臺中市", [{"sitename": "西屯"}]),
            self.kb.alert_threshold_inline_v2(),
            self.kb.guide_tabs_inline_v2("aqi"),
            self.kb.pollutant_menu_inline_v2(),
            self.kb.pollutant_menu_inline_v2(county="臺中市", active_key="pm25"),
            self.kb.pollutant_region_inline_v2("pm25"),
            self.kb.pollutant_counties_inline_v2("pm25", "north"),
            self.kb.pollutant_stations_inline_v2("pm25", "臺中市", ["西屯", "豐原"]),
            self.kb.pk_step1_inline_v2(),
            self.kb.pk_region1_inline_v2("north"),
            self.kb.pk_step2_inline_v2("臺北市"),
            self.kb.pk_region2_inline_v2("臺北市", "central"),
            self.kb.county_action_buttons_v2("臺中市", 1),
            self.kb.ai_chat_inline_v2(),
            self.kb.home_region_inline(),
            self.kb.home_counties_inline("north"),
        ]
        for markup in screens:
            self.assertIn("menu", self._callbacks(markup))

    def test_v2_region_callbacks_unchanged(self):
        # Region pickers must keep the exact callback_data the handlers expect.
        self.assertIn("ntf:r:north", self._callbacks(self.kb.notify_region_inline_v2()))
        self.assertIn("alt:r:south", self._callbacks(self.kb.alert_region_inline_v2("county")))
        self.assertIn("alt:sr:east_island", self._callbacks(self.kb.alert_region_inline_v2("station")))
        self.assertIn("pol_r:pm25|north", self._callbacks(self.kb.pollutant_region_inline_v2("pm25")))
        self.assertIn("pk_r2:臺北市|central", self._callbacks(self.kb.pk_step2_inline_v2("臺北市")))
        self.assertIn("home:r:north", self._callbacks(self.kb.home_region_inline()))
        self.assertIn("home:c:臺中市", self._callbacks(self.kb.home_counties_inline("central")))

    def test_quick_reply_v2_personalized_no_hardcoded_cities(self):
        kb = self.kb.quick_reply_keyboard_v2(
            favorites=["高雄市"], home_county="花蓮縣", last_county="新竹市")
        texts = [c.text if hasattr(c, "text") else str(c)
                 for row in kb.keyboard for c in row]
        joined = " ".join(texts)
        for city in ("花蓮縣", "高雄市", "新竹市"):
            self.assertIn(city, joined)
        self.assertNotIn("臺北市", joined)
        self.assertNotIn("臺中市", joined)
        self.assertTrue(any("傳送定位" in t for t in texts))
        plain = self.kb.quick_reply_keyboard_v2()
        plain_texts = [c.text if hasattr(c, "text") else str(c)
                       for row in plain.keyboard for c in row]
        self.assertTrue(any("傳送定位" in t for t in plain_texts))

    def test_home_and_last_county_storage_roundtrip(self):
        self.assertIsNone(self.store.get_home_county(42))
        self.store.set_home_county(42, "臺中市")
        self.assertEqual(self.store.get_home_county(42), "臺中市")
        self.store.set_last_county(42, "高雄市")
        self.assertEqual(self.store.get_last_county(42), "高雄市")
        self.store.set_home_county(42, None)
        self.assertIsNone(self.store.get_home_county(42))
        self.assertEqual(self.store.get_last_county(42), "高雄市")

    def test_dashboard_v2_header_leads_with_aqi_and_updated_time(self):
        sites = [
            {"county": "臺中市", "sitename": "西屯", "aqi": 120.0, "pm25": 45.0,
             "pm10": 60.0, "o3": 30.0, "o3_8hr": 40.0, "no2": 20.0, "so2": 5.0,
             "co": 0.5, "pollutant": "細懸浮微粒", "status": "普通",
             "wind_speed": 2.0, "wind_direc": 90.0, "lat": 24.1, "lon": 120.6,
             "publishtime": "2026-12-11 11:00"},
            {"county": "臺中市", "sitename": "豐原", "aqi": 80.0, "pm25": 25.0,
             "pm10": 40.0, "o3": 25.0, "o3_8hr": 30.0, "no2": 15.0, "so2": 4.0,
             "co": 0.4, "pollutant": "", "status": "良好",
             "wind_speed": 1.5, "wind_direc": 45.0, "lat": 24.2, "lon": 120.7,
             "publishtime": "2026-12-11 11:00"},
        ]
        text = self.api.format_county_html_v2(sites, sites)
        lines = text.splitlines()
        self.assertIn("臺中市", lines[0])
        self.assertIn("對敏感族群不健康", lines[1])  # worst station AQI 120
        self.assertIn("100", lines[1])  # mean AQI
        self.assertIn("更新時間", text)
        self.assertNotIn("🕐", text)
        self.assertIn("2026-12-11 11:00", text)
        self.assertIn("AQI 分級", text)
        # Empty data uses the shared empty-state wording.
        empty = self.api.format_rank_html_v2([])
        self.assertIn("現在查不到資料", empty)

    def test_formatters_v2_share_updated_line(self):
        sites = [
            {"county": "臺中市", "sitename": "西屯", "aqi": 60.0, "pm25": 20.0,
             "pm10": 30.0, "o3": 20.0, "o3_8hr": 25.0, "no2": 10.0, "so2": 3.0,
             "co": 0.3, "pollutant": "", "status": "良好",
             "wind_speed": 2.0, "wind_direc": 90.0, "lat": 24.1, "lon": 120.6,
             "publishtime": "2026-12-11 11:00"},
        ]
        for text in (
            self.api.format_rank_html_v2(sites),
            self.api.format_overview_html_v2(sites),
            self.api.format_compare_html_v2(sites, sites),
            self.api.format_favorites_html_v2(["臺中市"], sites),
            self.api.format_pollutant_html_v2("pm25", sites),
            self.api.format_nearest_html_v2(
                [dict(sites[0], distance_km=1.2)]),
            self.api.format_detail_html_v2(sites),
        ):
            self.assertIn("更新時間", text)
            self.assertNotIn("🕐", text)
            self.assertIn("2026-12-11 11:00", text)

    def test_command_list_complete_including_myid(self):
        bot_src = Path(__file__).with_name("bot.py").read_text(encoding="utf-8")
        for cmd in ("start", "help", "guide", "notify", "alert", "ask", "chat",
                    "privacy", "rank", "overview", "fav", "compare",
                    "pollutant", "myid"):
            self.assertIn(f'BotCommand("{cmd}"', bot_src)

    def test_expired_button_handling_present(self):
        bot_src = Path(__file__).with_name("bot.py").read_text(encoding="utf-8")
        self.assertIn("query is too old", bot_src)
        self.assertIn("過期了", bot_src)
        self.assertIn("正在幫你查", bot_src)
        self.assertNotIn("正在取得最新空品", bot_src)
        self.assertNotIn("⏰ 這個按鈕已過期", bot_src)
        self.assertIn("def _crumb(", bot_src)
        self.assertIn("USE_NEW_UI", bot_src)

    def test_no_banned_star_emoji_in_ui_files(self):
        for name in ("bot.py", "keyboards.py"):
            src = Path(__file__).with_name(name).read_text(encoding="utf-8")
            self.assertNotIn("⭐", src)


class ColloquialWordingTests(unittest.TestCase):
    """No decorative emoji in the v2 interface, and everyday wording.

    AQI colour dots (green/yellow/orange/red/purple/brown) are kept on
    purpose: they are the official AQI level colours, shown next to the
    level word in data displays and in the legend. Everything else
    decorative (house, pin, clock, trophy, star, scales, test tube,
    bell, warning, chat, broom, wave, pause, play, trash, plus,
    keyboard, check-box emoji, refresh, chart, etc.) must be gone
    from v2 button labels, headers, the updated-time line, and the
    loading / expired-button messages. Selected states use a plain
    check mark (U+2713), not a check-box emoji.
    """

    DECORATIVE = (
        "🏠", "📍", "📊", "🏆", "★", "⭐", "⚖️", "🧪", "📖", "🔔",
        "⚠️", "💬", "🧹", "👋", "⏭️", "⏸️", "▶️", "🗑️", "➕",
        "⌨️", "✅", "🕐", "⏰", "🔄", "📈", "💚", "⏱️", "📥",
        "📧", "🩺", "🔁", "🆔",
    )

    def setUp(self):
        try:
            import keyboards as kb
            import aqi_api as api
        except ImportError as exc:
            self.skipTest(f"missing test dependency: {exc}")
        self.kb = kb
        self.api = api

    @staticmethod
    def _labels(markup):
        return [b.text for row in markup.inline_keyboard for b in row]

    def _all_v2_labels(self):
        kb = self.kb
        screens = [
            kb.main_menu_inline_v2(favorites=["高雄市"], home_county="臺中市", last_county="新竹市"),
            kb.notify_list_inline_v2(1), kb.notify_region_inline_v2(),
            kb.notify_counties_inline_v2("north"), kb.notify_days_inline_v2({0, 1}),
            kb.notify_time_inline_v2(), kb.alert_list_inline_v2(1),
            kb.alert_region_inline_v2("county"), kb.alert_region_inline_v2("station"),
            kb.alert_counties_inline_v2("south", "county"),
            kb.alert_stations_inline_v2("臺中市", [{"sitename": "西屯"}]),
            kb.alert_threshold_inline_v2(), kb.guide_tabs_inline_v2("aqi"),
            kb.pollutant_menu_inline_v2(), kb.pollutant_menu_inline_v2(county="臺中市", active_key="pm25"),
            kb.pollutant_region_inline_v2("pm25"), kb.pollutant_counties_inline_v2("pm25", "north"),
            kb.pollutant_stations_inline_v2("pm25", "臺中市", ["西屯", "豐原"]),
            kb.pk_step1_inline_v2(), kb.pk_region1_inline_v2("north"),
            kb.pk_step2_inline_v2("臺北市"), kb.pk_region2_inline_v2("臺北市", "central"),
            kb.county_action_buttons_v2("臺中市", 1), kb.ai_chat_inline_v2(),
            kb.home_region_inline(), kb.home_counties_inline("north"),
            kb.admin_panel_inline_v2(),
        ]
        labels = []
        for markup in screens:
            labels.extend(self._labels(markup))
        reply = kb.quick_reply_keyboard_v2(favorites=["高雄市"], home_county="花蓮縣", last_county="新竹市")
        labels.extend(c.text if hasattr(c, "text") else str(c) for row in reply.keyboard for c in row)
        return labels

    def test_v2_labels_have_no_decorative_emoji(self):
        for label in self._all_v2_labels():
            for emoji in self.DECORATIVE:
                self.assertNotIn(emoji, label, f"decorative emoji in v2 label: {label!r}")

    def test_v2_selection_mark_is_plain_check_not_emoji(self):
        days = self._labels(self.kb.notify_days_inline_v2({0}))
        self.assertTrue(any("✓" in t for t in days))
        self.assertFalse(any("✅" in t for t in days))
        pol = self._labels(self.kb.pollutant_menu_inline_v2(active_key="pm25"))
        self.assertTrue(any("✓" in t for t in pol))
        self.assertFalse(any("✅" in t for t in pol))

    def test_v2_dashboard_text_has_no_decorative_emoji(self):
        sites = [
            {"county": "臺中市", "sitename": "西屯", "aqi": 120.0, "pm25": 45.0,
             "pm10": 60.0, "o3": 30.0, "o3_8hr": 40.0, "no2": 20.0, "so2": 5.0,
             "co": 0.5, "pollutant": "細懸浮微粒", "status": "普通",
             "wind_speed": 2.0, "wind_direc": 90.0, "lat": 24.1, "lon": 120.6,
             "publishtime": "2026-12-11 11:00"},
        ]
        texts = [
            self.api.format_county_html_v2(sites, sites),
            self.api.format_rank_html_v2(sites),
            self.api.format_overview_html_v2(sites),
            self.api.format_compare_html_v2(sites, sites),
            self.api.format_favorites_html_v2(["臺中市"], sites),
            self.api.format_pollutant_html_v2("pm25", sites),
            self.api.format_nearest_html_v2([dict(sites[0], distance_km=1.2)]),
            self.api.format_detail_html_v2(sites),
            self.api.format_scenario_html_v2(sites),
        ]
        for text in texts:
            for emoji in ("🕐", "🏆", "📍", "🧪", "★", "🏠", "⚖️", "📊"):
                self.assertNotIn(emoji, text, f"decorative emoji in v2 formatter output: {text[:80]!r}")

    def test_v2_colloquial_wording_present(self):
        bot_src = Path(__file__).with_name("bot.py").read_text(encoding="utf-8")
        for phrase in (
            "查一下現在空氣怎麼樣",
            "等一下，正在幫你查",
            "這個按鈕過期了，再按一次就好",
            "想查什麼，點下面",
            "歡迎回來！你常用的縣市是",
        ):
            self.assertIn(phrase, bot_src)
        kb_src = Path(__file__).with_name("keyboards.py").read_text(encoding="utf-8")
        for phrase in ("雙城比一比", "問問題", "馬上更新", "今天適合做什麼"):
            self.assertIn(phrase, kb_src)
        api_src = Path(__file__).with_name("aqi_api.py").read_text(encoding="utf-8")
        self.assertIn("現在查不到資料", api_src)
        self.assertIn("現在空氣怎麼樣", api_src)

    def test_old_v2_emoji_wording_is_gone(self):
        for name in ("bot.py", "keyboards.py", "aqi_api.py"):
            src = Path(__file__).with_name(name).read_text(encoding="utf-8")
            for phrase in ("🏠 主選單", "🕐 更新時間", "正在取得最新空品",
                           "⏰ 這個按鈕已過期", "📍 北部", "🔔 每週定時通知"):
                self.assertNotIn(phrase, src, f"old wording still in {name}: {phrase}")


class CachePerfTests(unittest.TestCase):
    """Tests for the fetch / chart / storage caching added in this change."""

    def setUp(self):
        try:
            import aqi_api
            import chart
            import scheduler
        except ImportError as exc:
            self.skipTest(f"missing test dependency: {exc}")
        self.aqi_api = aqi_api
        self.chart = chart
        self.scheduler = scheduler
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = {
            k: os.environ.get(k) for k in ("DATA_DIR", "MOENV_API_KEY", "GIST_ID", "GIST_TOKEN")
        }
        os.environ["DATA_DIR"] = self._tmp.name
        os.environ["MOENV_API_KEY"] = "test-moenv-key"
        os.environ.pop("GIST_ID", None)
        os.environ.pop("GIST_TOKEN", None)
        aqi_api.clear_cache()
        chart.clear_chart_cache()
        scheduler.reset_cache()
        storage.reset_cache()

    def tearDown(self):
        self.aqi_api.clear_cache()
        self.chart.clear_chart_cache()
        self.scheduler.reset_cache()
        storage.reset_cache()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _ok_resp(self, publishtime="2026-12-09 10:00"):
        class _OkResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "records": [
                        {
                            "sitename": "中山",
                            "county": "臺北市",
                            "aqi": "42",
                            "pm25": "11",
                            "status": "良好",
                            "publishtime": publishtime,
                        },
                        {
                            "sitename": "西屯",
                            "county": "臺中市",
                            "aqi": "55",
                            "pm25": "16",
                            "status": "普通",
                            "publishtime": publishtime,
                        },
                    ]
                }

        return _OkResp()

    def test_fetch_all_single_flight_under_concurrency(self):
        import threading
        import time

        calls = {"n": 0}

        def slow_get(*args, **kwargs):
            calls["n"] += 1
            time.sleep(0.3)
            return self._ok_resp()

        results = []
        with patch.object(self.aqi_api.requests, "get", side_effect=slow_get):
            threads = [
                threading.Thread(target=lambda: results.append(self.aqi_api.fetch_all()))
                for _ in range(5)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
        self.assertEqual(len(results), 5)
        self.assertEqual(calls["n"], 1)
        for res in results:
            self.assertEqual(len(res), 2)

    def test_fetch_ttl_and_snapshot_only_on_publishtime_change(self):
        self.assertEqual(self.aqi_api.CACHE_TTL, 600)
        snap = Path(self._tmp.name) / "aqi_cache_snapshot.json"
        with patch.object(self.aqi_api.requests, "get", return_value=self._ok_resp("2026-12-09 10:00")):
            self.aqi_api.fetch_all(force=True)
        self.assertTrue(snap.exists())
        first_mtime = snap.stat().st_mtime_ns

        # Same publish time: the snapshot must not be rewritten.
        with patch.object(self.aqi_api.requests, "get", return_value=self._ok_resp("2026-12-09 10:00")):
            self.aqi_api.fetch_all(force=True)
        self.assertEqual(snap.stat().st_mtime_ns, first_mtime)

        # New publish time: the snapshot is rewritten with the new data.
        with patch.object(self.aqi_api.requests, "get", return_value=self._ok_resp("2026-12-09 11:00")):
            self.aqi_api.fetch_all(force=True)
        self.assertIn("2026-12-09 11:00", snap.read_text(encoding="utf-8"))

    def test_chart_cache_hit_and_invalidation(self):
        sites = [
            {"county": "臺北市", "sitename": "中山", "aqi": 42, "pm25": 11.0, "publishtime": "2026-12-09 10:00"},
            {"county": "臺中市", "sitename": "西屯", "aqi": 55, "pm25": 16.0, "publishtime": "2026-12-09 10:00"},
        ]
        buf1 = self.chart.make_overview_chart(sites)
        buf2 = self.chart.make_overview_chart(sites)
        self.assertEqual(buf1.getvalue(), buf2.getvalue())
        info = self.chart.get_chart_cache_info()
        self.assertEqual(info["entries"], 1)
        self.assertGreaterEqual(info["hits"], 1)

        changed = [dict(s, aqi=90) for s in sites]
        buf3 = self.chart.make_overview_chart(changed)
        self.assertNotEqual(buf3.getvalue(), buf1.getvalue())
        self.assertEqual(self.chart.get_chart_cache_info()["entries"], 2)

    def test_storage_cache_serves_reads_and_picks_up_external_writes(self):
        storage.toggle_favorite(501, "臺中市")
        # With the cache primed, reads must not touch the disk at all.
        with patch.object(Path, "read_text", side_effect=AssertionError("disk read")):
            self.assertEqual(storage.get_favorites(501), ["臺中市"])
            self.assertEqual(storage.get_ai_chat_users(), set())
        # A file replaced on disk (cloud restore / self-heal) is picked up.
        (Path(self._tmp.name) / "favorites.json").write_text(
            '{"999": ["高雄市"]}', encoding="utf-8"
        )
        self.assertEqual(storage.get_favorites(999), ["高雄市"])
        self.assertEqual(storage.get_favorites(501), [])

    def test_scheduler_cache_picks_up_external_writes(self):
        ok, _, _ = self.scheduler.add_schedule(111, "臺北市", [0], "08:00")
        self.assertTrue(ok)
        (Path(self._tmp.name) / "schedules.json").write_text(
            '{"777": [{"id": "abc123", "county": "高雄市", "days": [1], "time": "09:00", "enabled": true, "last_sent": ""}]}',
            encoding="utf-8",
        )
        self.assertEqual(len(self.scheduler.get_user_schedules(777)), 1)
        self.assertEqual(self.scheduler.get_user_schedules(777)[0]["county"], "高雄市")
        self.assertEqual(self.scheduler.get_user_schedules(111), [])



if __name__ == "__main__":
    unittest.main()
