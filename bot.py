import asyncio
from datetime import datetime
import hashlib
import hmac
import html
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import logging
import os
import platform
import re
import signal
import threading
import time

import requests
from dotenv import load_dotenv
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, Conflict, Forbidden, NetworkError, RetryAfter, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from aqi_api import (
    POLLUTANTS,
    REGIONS,
    aqi_level_info,
    clear_cache,
    fetch_all,
    find_nearest_stations,
    format_compare_html,
    format_county_html,
    format_detail_html,
    format_favorites_html,
    format_nearest_html,
    format_overview_html,
    format_pollutant_html,
    format_rank_html,
    format_scenario_html,
    get_cache_info,
    heal_moenv_api,
    is_using_stale_cache,
    normalize_county,
    normalize_pollutant,
    query_with_all,
)
from chart import (
    make_compare_chart,
    make_comparison_chart,
    make_overview_chart,
    make_pollutant_chart,
    make_ranking_chart,
    make_stats_chart,
    make_trend_chart,
)
from ai_chat import (
    ask_llm,
    clear_history,
    get_active_llm_model,
    get_llm_base_url,
    get_llm_model,
    get_llm_status,
    is_llm_enabled,
    probe_and_repair_llm,
)
from cloud_sync import (
    flush_now,
    get_sync_status,
    heal_cloud_sync,
    heal_local_storage,
    is_cloud_sync_enabled,
    pull_all_from_gist,
)
from monitor import (
    get_digest_interval_hours,
    get_email_backend,
    get_memory_rss_mb,
    heal_memory_usage,
    install_log_buffer,
    is_email_alert_enabled,
    report_issue,
    send_log_digest,
)
from scheduler import (
    DAY_NAMES,
    MAX_ALERT_THRESHOLD,
    MIN_ALERT_THRESHOLD,
    add_alert,
    add_schedule,
    delete_alert,
    delete_schedule,
    disable_user_alerts,
    disable_user_schedules,
    evaluate_threshold_alerts,
    format_days_label,
    get_total_alert_count,
    get_total_schedule_count,
    get_user_alerts,
    get_user_schedules,
    parse_threshold_int,
    parse_time_str,
    pop_due_schedules,
    reset_cache as reset_scheduler_cache,
    toggle_alert,
    toggle_schedule,
)
from stats import (
    TW_TZ,
    export_stats_csv,
    format_stats_html,
    get_admin_ids,
    get_all_user_ids,
    get_daily_trend,
    get_data_dir,
    get_stats_summary,
    is_admin,
    record_query,
    reset_cache as reset_stats_cache,
    reset_stats,
)
from storage import get_ai_chat_users, get_favorites, set_ai_chat_mode, toggle_favorite

load_dotenv()
TOKEN = os.getenv("TELEGRAM_TOKEN_V2") or os.getenv("TELEGRAM_TOKEN")

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
install_log_buffer()
logger = logging.getLogger(__name__)

BOT_START_MONOTONIC = time.monotonic()
BOT_START_TW = datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")
_maintenance_enabled = False
_maintenance_msg = "系統例行維護中，請稍後再試。"
_TEMP_STATE_TTL_SEC = 1800.0
_TEMP_STATE_MAX_ITEMS = 500
_pending_broadcasts: dict[int, str] = {}
_pending_pollutant_gps: dict[int, str] = {}
_notify_drafts: dict[int, dict] = {}
_alert_drafts: dict[int, dict] = {}
_temp_state_ts: dict[tuple[str, int], float] = {}
_ai_chat_users: set[int] = get_ai_chat_users()
_bg_tasks: set[asyncio.Task] = set()
_scheduler_task: asyncio.Task | None = None
_monitor_task: asyncio.Task | None = None
_digest_task: asyncio.Task | None = None
_bot_app: Application | None = None
_bot_ready = False
_conflict_streak = 0
_network_error_streak = 0
_last_heal_summary: dict[str, object] = {"checked_at": "", "ok": True, "repaired": 0, "failed": 0}


def _touch_temp_state(bucket: str, uid: int) -> None:
    _temp_state_ts[(bucket, uid)] = time.monotonic()
    if len(_temp_state_ts) > _TEMP_STATE_MAX_ITEMS:
        _prune_temp_states()


def _prune_temp_states(now: float | None = None) -> int:
    cur = time.monotonic() if now is None else now
    removed = 0
    stores = {
        "bc": _pending_broadcasts,
        "gps": _pending_pollutant_gps,
        "ntf": _notify_drafts,
        "alt": _alert_drafts,
    }
    for key, ts in list(_temp_state_ts.items()):
        bucket, uid = key
        if cur - ts > _TEMP_STATE_TTL_SEC:
            _temp_state_ts.pop(key, None)
            if stores[bucket].pop(uid, None) is not None:
                removed += 1
    for bucket, store in stores.items():
        while len(store) > _TEMP_STATE_MAX_ITEMS:
            oldest_uid = next(iter(store))
            store.pop(oldest_uid, None)
            _temp_state_ts.pop((bucket, oldest_uid), None)
            removed += 1
    return removed


def _spawn_bg(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task


def _format_uptime(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days} 天")
    if hours or days:
        parts.append(f"{hours} 時")
    if mins or hours or days:
        parts.append(f"{mins} 分")
    parts.append(f"{secs} 秒")
    return " ".join(parts)


async def _check_maintenance(target_msg, user_id: int | None) -> bool:
    if _maintenance_enabled and not is_admin(user_id):
        await target_msg.reply_text(_maintenance_msg)
        return True
    return False


def _track_query(user_id: int | None, county: str | None = None, counties: list[str] | None = None) -> None:
    if user_id is None:
        return
    try:
        _spawn_bg(asyncio.to_thread(record_query, user_id, county, counties))
    except RuntimeError:
        record_query(user_id, county=county, counties=counties)


def _stale_banner() -> str:
    return "\n<i>[快取模式] 環境部即時連線逾時，目前顯示最近暫存資料</i>" if is_using_stale_cache() else ""


def main_menu_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("北部", callback_data="region:north"),
            InlineKeyboardButton("中部", callback_data="region:central"),
        ],
        [
            InlineKeyboardButton("南部", callback_data="region:south"),
            InlineKeyboardButton("東部與離島", callback_data="region:east_island"),
        ],
        [
            InlineKeyboardButton("全臺總覽", callback_data="overview"),
            InlineKeyboardButton("紅黑榜", callback_data="rank"),
        ],
        [
            InlineKeyboardButton("我的關注", callback_data="favs"),
            InlineKeyboardButton("雙城對比", callback_data="pk_pick1"),
        ],
        [
            InlineKeyboardButton("依污染物查詢", callback_data="pol_menu"),
            InlineKeyboardButton("空品小百科", callback_data="guide:aqi"),
        ],
        [
            InlineKeyboardButton("每週定時通知", callback_data="ntf:list"),
            InlineKeyboardButton("空品惡化預警", callback_data="alt:list"),
        ],
        [
            InlineKeyboardButton("問答對話", callback_data="ai:open"),
        ],
    ])


def ai_chat_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("清除對話紀錄", callback_data="ai:clear"),
            InlineKeyboardButton("結束對話", callback_data="ai:exit"),
        ],
    ])


def _format_notify_list_html(user_id: int) -> str:
    items = get_user_schedules(user_id)
    if not items:
        return (
            "<b>每週定時空品通知</b>\n"
            "<blockquote>目前尚未設定任何排程。\n"
            "點選下方「新增定時通知」，即可設定縣市、每週通知日與時間（臺灣時間 UTC+8），屆時系統將自動推播即時空品資訊。</blockquote>"
        )
    lines = []
    for i, s in enumerate(items, start=1):
        icon = "[啟用]" if s.get("enabled", True) else "[暫停]"
        days_txt = format_days_label(s.get("days", []))
        lines.append(f"{i}. {icon} <b>{html.escape(s['county'])}</b>｜{days_txt} <code>{s['time']}</code>")
    return (
        "<b>我的每週定時空品通知（臺灣時間 UTC+8）</b>\n"
        "<blockquote>" + "\n".join(lines) + "</blockquote>\n"
        "點選下方按鈕管理或新增排程："
    )


def notify_list_inline(user_id: int) -> InlineKeyboardMarkup:
    items = get_user_schedules(user_id)
    rows = []
    for s in items:
        sid = s["id"]
        tog_txt = f"暫停 {s['county']} {s['time']}" if s.get("enabled", True) else f"啟用 {s['county']} {s['time']}"
        rows.append([
            InlineKeyboardButton(tog_txt, callback_data=f"ntf:tog:{sid}"),
            InlineKeyboardButton("刪除", callback_data=f"ntf:del:{sid}"),
        ])
    rows.append([
        InlineKeyboardButton("新增定時通知", callback_data="ntf:new"),
        InlineKeyboardButton("空品惡化預警", callback_data="alt:list"),
    ])
    rows.append([InlineKeyboardButton("主選單", callback_data="menu")])
    return InlineKeyboardMarkup(rows)


def notify_region_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("北部地區", callback_data="ntf:r:north"),
            InlineKeyboardButton("中部地區", callback_data="ntf:r:central"),
        ],
        [
            InlineKeyboardButton("南部地區", callback_data="ntf:r:south"),
            InlineKeyboardButton("東部與離島", callback_data="ntf:r:east_island"),
        ],
        [InlineKeyboardButton("返回排程清單", callback_data="ntf:list")],
    ])


def notify_counties_inline(rkey: str) -> InlineKeyboardMarkup:
    _, counties = REGIONS[rkey]
    rows = [
        [InlineKeyboardButton(c, callback_data=f"ntf:c:{c}") for c in counties[i:i + 3]]
        for i in range(0, len(counties), 3)
    ]
    rows.append([InlineKeyboardButton("返回區域選單", callback_data="ntf:new")])
    return InlineKeyboardMarkup(rows)


def notify_days_inline(selected_days: set[int]) -> InlineKeyboardMarkup:
    row1 = [
        InlineKeyboardButton(f"✓ 週{DAY_NAMES[d]}" if d in selected_days else f"週{DAY_NAMES[d]}", callback_data=f"ntf:d:{d}")
        for d in range(4)
    ]
    row2 = [
        InlineKeyboardButton(f"✓ 週{DAY_NAMES[d]}" if d in selected_days else f"週{DAY_NAMES[d]}", callback_data=f"ntf:d:{d}")
        for d in range(4, 7)
    ]
    return InlineKeyboardMarkup([
        row1,
        row2,
        [
            InlineKeyboardButton("平日 (一~五)", callback_data="ntf:preset:wd"),
            InlineKeyboardButton("每天", callback_data="ntf:preset:all"),
            InlineKeyboardButton("週末 (六日)", callback_data="ntf:preset:we"),
        ],
        [
            InlineKeyboardButton("重選縣市", callback_data="ntf:new"),
            InlineKeyboardButton("下一步：選擇時間", callback_data="ntf:next_time"),
        ],
    ])


def notify_time_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("07:00", callback_data="ntf:t:07:00"),
            InlineKeyboardButton("07:30", callback_data="ntf:t:07:30"),
            InlineKeyboardButton("08:00", callback_data="ntf:t:08:00"),
        ],
        [
            InlineKeyboardButton("12:00", callback_data="ntf:t:12:00"),
            InlineKeyboardButton("17:30", callback_data="ntf:t:17:30"),
            InlineKeyboardButton("21:00", callback_data="ntf:t:21:00"),
        ],
        [InlineKeyboardButton("自行輸入時間（例：07:15）", callback_data="ntf:custom_time")],
        [InlineKeyboardButton("返回排程清單", callback_data="ntf:list")],
    ])

def _format_alert_list_html(user_id: int) -> str:
    items = get_user_alerts(user_id)
    if not items:
        return (
            "<b>空品惡化主動預警（自訂 AQI 閾值）</b>\n"
            "<blockquote>目前尚未設定任何預警規則。\n"
            "可自由選擇「縣市」或「單一測站」，並自訂觸發門檻（例：AQI >= 101 橘警或任意 1~500 數值）。\n"
            "系統將隨背景巡檢自動偵測，超標即主動推播通知（內建防洗版冷卻機制）。</blockquote>"
        )
    lines = []
    for i, a in enumerate(items, start=1):
        icon = "[啟用]" if a.get("enabled", True) else "[暫停]"
        kind = "測站" if a.get("target_type") == "station" else "縣市"
        lines.append(
            f"{i}. {icon} {kind}：<b>{html.escape(str(a['target']))}</b>｜AQI &gt;= <code>{int(a['threshold'])}</code>"
        )
    return (
        "<b>我的空品惡化預警規則</b>\n"
        "<blockquote>" + "\n".join(lines) + "</blockquote>\n"
        "亦可使用快速指令：<code>/alert 臺中 101</code> 或 <code>/alert 西屯 120</code>"
    )


def alert_list_inline(user_id: int) -> InlineKeyboardMarkup:
    items = get_user_alerts(user_id)
    rows = []
    for a in items:
        aid = a["id"]
        label = f"{a['target']} >={int(a['threshold'])}"
        tog_txt = f"暫停 {label}" if a.get("enabled", True) else f"啟用 {label}"
        rows.append([
            InlineKeyboardButton(tog_txt, callback_data=f"alt:tog:{aid}"),
            InlineKeyboardButton("刪除", callback_data=f"alt:del:{aid}"),
        ])
    rows.append([
        InlineKeyboardButton("新增縣市預警", callback_data="alt:new_c"),
        InlineKeyboardButton("新增測站預警", callback_data="alt:new_s"),
    ])
    rows.append([
        InlineKeyboardButton("每週定時通知", callback_data="ntf:list"),
        InlineKeyboardButton("主選單", callback_data="menu"),
    ])
    return InlineKeyboardMarkup(rows)


def alert_region_inline(mode: str = "county") -> InlineKeyboardMarkup:
    prefix = "alt:sr" if mode == "station" else "alt:r"
    rows = [
        [
            InlineKeyboardButton("北部地區", callback_data=f"{prefix}:north"),
            InlineKeyboardButton("中部地區", callback_data=f"{prefix}:central"),
        ],
        [
            InlineKeyboardButton("南部地區", callback_data=f"{prefix}:south"),
            InlineKeyboardButton("東部與離島", callback_data=f"{prefix}:east_island"),
        ],
    ]
    if mode == "station":
        rows.append([InlineKeyboardButton("直接輸入測站名稱（例：西屯、板橋）", callback_data="alt:type_s")])
    rows.append([InlineKeyboardButton("返回預警清單", callback_data="alt:list")])
    return InlineKeyboardMarkup(rows)


def alert_counties_inline(rkey: str, mode: str = "county") -> InlineKeyboardMarkup:
    _, counties = REGIONS[rkey]
    prefix = "alt:sc" if mode == "station" else "alt:c"
    back_cb = "alt:new_s" if mode == "station" else "alt:new_c"
    rows = [
        [InlineKeyboardButton(c, callback_data=f"{prefix}:{c}") for c in counties[i:i + 3]]
        for i in range(0, len(counties), 3)
    ]
    rows.append([InlineKeyboardButton("返回區域選單", callback_data=back_cb)])
    return InlineKeyboardMarkup(rows)


def alert_stations_inline(county: str, sites: list[dict]) -> InlineKeyboardMarkup:
    names = sorted({str(s["sitename"]) for s in sites if s.get("sitename")})
    rows = [
        [InlineKeyboardButton(name, callback_data=f"alt:s:{name}") for name in names[i:i + 3]]
        for i in range(0, len(names), 3)
    ]
    rows.append([InlineKeyboardButton("直接輸入測站名稱", callback_data="alt:type_s")])
    rows.append([InlineKeyboardButton("返回區域選單", callback_data="alt:new_s")])
    return InlineKeyboardMarkup(rows)


def alert_threshold_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("51 普通", callback_data="alt:th:51"),
            InlineKeyboardButton("101 橘警", callback_data="alt:th:101"),
        ],
        [
            InlineKeyboardButton("151 紅害", callback_data="alt:th:151"),
            InlineKeyboardButton("201 紫爆", callback_data="alt:th:201"),
        ],
        [InlineKeyboardButton("自行輸入數值（1~500）", callback_data="alt:custom_th")],
        [InlineKeyboardButton("返回預警清單", callback_data="alt:list")],
    ])


def _resolve_alert_target(raw_name: str, all_sites: list[dict]) -> tuple[str | None, str | None, list[str]]:
    cleaned = raw_name.strip()
    if not cleaned:
        return None, None, []
    all_counties = {c for _, cs in REGIONS.values() for c in cs}
    norm = normalize_county(cleaned)
    if norm in all_counties:
        return "county", norm, []
    for c in all_counties:
        if c.startswith(norm) and len(norm) >= 2:
            return "county", c, []
    exact_sites = sorted({s["sitename"] for s in all_sites if s.get("sitename") == cleaned})
    if exact_sites:
        return "station", exact_sites[0], []
    partial_sites = sorted({
        s["sitename"] for s in all_sites
        if s.get("sitename") and cleaned in s["sitename"]
    })
    if len(partial_sites) == 1:
        return "station", partial_sites[0], []
    return None, None, partial_sites[:12]


def _format_threshold_alert_push_html(alert: dict, cur_aqi: int, matched_sites: list[dict]) -> str:
    dot, level_txt, _ = aqi_level_info(cur_aqi)
    kind = "測站" if alert.get("target_type") == "station" else "縣市"
    target = str(alert.get("target", ""))
    threshold = int(alert.get("threshold", 101))
    peak_site = max(matched_sites, key=lambda s: float(s.get("aqi") or 0.0))
    pm25 = peak_site.get("pm25")
    pm25_txt = f"{pm25:.1f} μg/m³" if pm25 is not None else "—"
    pub = peak_site.get("publishtime") or "最新"
    if alert.get("target_type") == "county":
        valid_aqis = [float(s["aqi"]) for s in matched_sites if s.get("aqi") is not None]
        avg_aqi = round(sum(valid_aqis) / len(valid_aqis), 1) if valid_aqis else cur_aqi
        detail_line = (
            f"• 最高測站：<b>{html.escape(str(peak_site.get('sitename', '')))}</b>"
            f"（AQI <b>{cur_aqi}</b>｜PM2.5 {pm25_txt}）\n"
            f"• 縣市平均 AQI：<b>{avg_aqi}</b>（共 {len(valid_aqis)} 站）"
        )
    else:
        county_lbl = str(peak_site.get("county", ""))
        detail_line = (
            f"• 所屬縣市：{html.escape(county_lbl)}\n"
            f"• 測站 PM2.5：<b>{pm25_txt}</b>"
        )
    return (
        f"<b>空品惡化預警通知（{kind}：{html.escape(target)}）</b>\n"
        "<blockquote>"
        f"• 目前狀態：{dot} AQI <b>{cur_aqi}</b>（{level_txt}）\n"
        f"• 觸發條件：AQI &gt;= <code>{threshold}</code>\n"
        f"{detail_line}\n"
        f"• 發布時間：<code>{html.escape(str(pub))}</code>"
        "</blockquote>\n"
        "外出建議配戴口罩並減少戶外劇烈活動。"
    )



def guide_tabs_inline(active: str = "aqi") -> InlineKeyboardMarkup:
    tabs = [
        ("aqi", "AQI 6 級標準"),
        ("pollutants", "6 大污染物"),
        ("tips", "防護與口罩"),
    ]
    tab_row = [
        InlineKeyboardButton(f"✓ {label}" if key == active else label, callback_data=f"guide:{key}")
        for key, label in tabs
    ]
    return InlineKeyboardMarkup([
        tab_row,
        [
            InlineKeyboardButton("查詢污染物", callback_data="pol_menu"),
            InlineKeyboardButton("主選單", callback_data="menu"),
        ],
    ])


def _format_guide_html(tab: str) -> str:
    if tab == "pollutants":
        lines = [
            f"• <b>{m['name']}</b>（<code>{m['unit']}</code>）\n  {m['desc']}"
            for m in POLLUTANTS.values()
        ]
        return (
            "<b>6 大空氣污染物說明</b>\n"
            "<blockquote>" + "\n".join(lines) + "</blockquote>"
        )
    if tab == "tips":
        return (
            "<b>空品防護與生活建議</b>\n"
            "<blockquote>"
            "• <b>何時戴口罩</b>：AQI 超過 100 或 PM2.5 超過 35 μg/m³ 時，建議外出配戴貼合臉部的醫療口罩或 N95 口罩。\n"
            "• <b>臭氧（O₃）特別提醒</b>：晴朗高溫的下午 13:00–17:00 臭氧最容易升高，且一般口罩無法過濾氣態臭氧，建議避開午後劇烈戶外運動。\n"
            "• <b>開窗與清淨機</b>：AQI ≤ 50 且有微風時適合開窗換氣；AQI > 100 建議關閉迎風面門窗並開啟空氣清淨機。\n"
            "• <b>陽台曬衣</b>：PM10 揚塵或 PM2.5 偏高時，室外衣物容易沾附微粒，建議改放室內除濕晾乾。"
            "</blockquote>"
        )
    return (
        "<b>環境部官方 AQI 6 級標準</b>\n"
        "<blockquote>"
        "🟢 <b>0–50 良好</b>：空氣品質令人滿意，幾乎無污染風險，適合所有戶外活動。\n"
        "🟡 <b>51–100 普通</b>：一般民眾可正常活動；極敏感族群建議留意身體狀況。\n"
        "🟠 <b>101–150 對敏感族群不健康</b>：兒童、長輩、過敏或心肺患者應減少長時間劇烈戶外活動，外出建議戴口罩。\n"
        "🔴 <b>151–200 對所有族群不健康</b>：一般大眾也可能感到不適，建議減少外出、配戴密合口罩並關窗。\n"
        "🟣 <b>201–300 非常不健康</b>：健康警報，建議停止戶外運動並待在室內開清淨機。\n"
        "🟤 <b>301–500 危害</b>：緊急狀況，全體民眾應避免外出。"
        "</blockquote>"
    )


def pollutant_menu_inline(
    county: str | None = None,
    station_name: str | None = None,
    active_key: str | None = None,
) -> InlineKeyboardMarkup:
    keys = ["pm25", "pm10", "o3", "no2", "so2", "co"]
    rows = []
    for i in range(0, len(keys), 2):
        row = []
        for k in keys[i:i + 2]:
            label = f"✓ {POLLUTANTS[k]['name']}" if k == active_key else POLLUTANTS[k]["name"]
            if station_name:
                cb = f"pol_s:{k}|{station_name}"
            elif county:
                cb = f"pol_c:{k}|{county}"
            elif active_key is not None:
                cb = f"pol_all:{k}"
            else:
                cb = f"pol_loc:{k}"
            row.append(InlineKeyboardButton(label, callback_data=cb))
        rows.append(row)

    if station_name and county:
        rows.append([
            InlineKeyboardButton("換其他測站", callback_data=f"pol_cmenu:{active_key or 'pm25'}|{county}"),
            InlineKeyboardButton(f"{county} 全部測站", callback_data=f"pol_c:{active_key or 'pm25'}|{county}"),
        ])
    elif county:
        rows.append([
            InlineKeyboardButton("選擇單一測站", callback_data=f"pol_cmenu:{active_key or 'pm25'}|{county}"),
            InlineKeyboardButton(f"返回 {county} 儀表板", callback_data=f"county:{county}"),
        ])
    elif active_key is not None:
        rows.append([
            InlineKeyboardButton("改選縣市／測站", callback_data=f"pol_loc:{active_key}"),
            InlineKeyboardButton("主選單", callback_data="menu"),
        ])
    else:
        rows.append([InlineKeyboardButton("主選單", callback_data="menu")])
    return InlineKeyboardMarkup(rows)


def pollutant_region_inline(pol_key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("傳送定位找最近測站", callback_data=f"pol_gps:{pol_key}")],
        [
            InlineKeyboardButton("北部地區", callback_data=f"pol_r:{pol_key}|north"),
            InlineKeyboardButton("中部地區", callback_data=f"pol_r:{pol_key}|central"),
        ],
        [
            InlineKeyboardButton("南部地區", callback_data=f"pol_r:{pol_key}|south"),
            InlineKeyboardButton("東部與離島", callback_data=f"pol_r:{pol_key}|east_island"),
        ],
        [InlineKeyboardButton("查看全臺 Top 10 排行", callback_data=f"pol_all:{pol_key}")],
        [InlineKeyboardButton("重選污染物", callback_data="pol_menu")],
    ])


def pollutant_counties_inline(pol_key: str, rkey: str) -> InlineKeyboardMarkup:
    _, counties = REGIONS[rkey]
    rows = [
        [InlineKeyboardButton(c, callback_data=f"pol_cmenu:{pol_key}|{c}") for c in counties[i:i + 3]]
        for i in range(0, len(counties), 3)
    ]
    rows.append([InlineKeyboardButton("返回區域選單", callback_data=f"pol_loc:{pol_key}")])
    return InlineKeyboardMarkup(rows)


def pollutant_stations_inline(pol_key: str, county: str, station_names: list[str]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(f"查看 {county} 全部測站（{len(station_names)} 站）", callback_data=f"pol_c:{pol_key}|{county}")]
    ]
    for i in range(0, len(station_names), 3):
        rows.append([
            InlineKeyboardButton(s, callback_data=f"pol_s:{pol_key}|{s}")
            for s in station_names[i:i + 3]
        ])
    rows.append([InlineKeyboardButton("重選縣市", callback_data=f"pol_loc:{pol_key}")])
    return InlineKeyboardMarkup(rows)


def pk_step1_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("北部地區", callback_data="pk_r1:north"),
            InlineKeyboardButton("中部地區", callback_data="pk_r1:central"),
        ],
        [
            InlineKeyboardButton("南部地區", callback_data="pk_r1:south"),
            InlineKeyboardButton("東部與離島", callback_data="pk_r1:east_island"),
        ],
        [
            InlineKeyboardButton("臺北 vs 高雄", callback_data="pk:臺北市|高雄市"),
            InlineKeyboardButton("臺北 vs 臺中", callback_data="pk:臺北市|臺中市"),
        ],
        [InlineKeyboardButton("返回主選單", callback_data="menu")],
    ])


def pk_region1_inline(rkey: str) -> InlineKeyboardMarkup:
    _, counties = REGIONS[rkey]
    rows = [
        [InlineKeyboardButton(c, callback_data=f"pk_pick2:{c}") for c in counties[i:i + 3]]
        for i in range(0, len(counties), 3)
    ]
    rows.append([InlineKeyboardButton("重新選擇區域", callback_data="pk_pick1")])
    return InlineKeyboardMarkup(rows)


def pk_step2_inline(city1: str) -> InlineKeyboardMarkup:
    hot_opponents = [c for c in ["臺北市", "臺中市", "高雄市", "臺南市", "新北市", "花蓮縣"] if c != city1][:3]
    rows = [
        [InlineKeyboardButton(f"對比 {opp}", callback_data=f"pk:{city1}|{opp}") for opp in hot_opponents],
        [
            InlineKeyboardButton("北部地區", callback_data=f"pk_r2:{city1}|north"),
            InlineKeyboardButton("中部地區", callback_data=f"pk_r2:{city1}|central"),
        ],
        [
            InlineKeyboardButton("南部地區", callback_data=f"pk_r2:{city1}|south"),
            InlineKeyboardButton("東部與離島", callback_data=f"pk_r2:{city1}|east_island"),
        ],
        [InlineKeyboardButton("重選第 1 個縣市", callback_data="pk_pick1")],
    ]
    return InlineKeyboardMarkup(rows)


def pk_region2_inline(city1: str, rkey: str) -> InlineKeyboardMarkup:
    _, counties = REGIONS[rkey]
    candidates = [c for c in counties if c != city1]
    rows = [
        [InlineKeyboardButton(c, callback_data=f"pk:{city1}|{c}") for c in candidates[i:i + 3]]
        for i in range(0, len(candidates), 3)
    ]
    rows.append([InlineKeyboardButton("返回區域選單", callback_data=f"pk_pick2:{city1}")])
    return InlineKeyboardMarkup(rows)


async def _edit_or_reply(msg, text: str, reply_markup: InlineKeyboardMarkup):
    try:
        if msg.text:
            await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
            return
    except Exception:
        pass
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)


def quick_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("傳送定位找最近測站", request_location=True), "污染物查詢"],
            ["臺中市", "臺北市", "我的關注", "紅黑榜"],
        ],
        resize_keyboard=True,
    )


def county_action_buttons(county_name: str, user_id: int) -> InlineKeyboardMarkup:
    is_fav = county_name in get_favorites(user_id)
    fav_label = "取消關注" if is_fav else "加入關注"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("生活情境指數", callback_data=f"scene:{county_name}"),
            InlineKeyboardButton("細部污染物與風場", callback_data=f"detail:{county_name}"),
        ],
        [
            InlineKeyboardButton(fav_label, callback_data=f"fav:{county_name}"),
            InlineKeyboardButton("雙城對比", callback_data=f"pk_pick2:{county_name}"),
        ],
        [
            InlineKeyboardButton("設定此縣市預警", callback_data=f"alt:c:{county_name}"),
            InlineKeyboardButton("立即更新", callback_data=f"refresh:{county_name}"),
        ],
        [
            InlineKeyboardButton("主選單", callback_data="menu"),
        ],
    ])


async def _reply_photo_safe(target_msg, buf, caption: str, reply_markup=None):
    full_caption = caption + _stale_banner()
    try:
        if len(full_caption) <= 1020:
            await target_msg.reply_photo(
                photo=buf,
                caption=full_caption,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        else:
            await target_msg.reply_photo(photo=buf)
            await target_msg.reply_text(full_caption, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
    except (TimedOut, NetworkError):
        logger.warning("圖片上傳逾時，降級為純文字回覆")
        await target_msg.reply_text(
            full_caption + "\n\n<i>圖片上傳逾時，已改以文字報告呈現</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )


async def send_county_dashboard(target_msg, user_id: int, query_text: str, force: bool = False):
    await target_msg.chat.send_action(ChatAction.UPLOAD_PHOTO)
    try:
        sites, all_sites = await asyncio.to_thread(query_with_all, query_text, force)
    except requests.RequestException:
        await target_msg.reply_text("環境部 API 連線逾時且無暫存資料，請稍後再試。")
        return
    if not sites:
        await target_msg.reply_text(
            "查無此縣市或測站。\n"
            "• 查單區：輸入 <code>臺中</code>、<code>士林</code>\n"
            "• 雙城 PK：輸入 <code>台北 vs 台中</code>\n"
            "或直接點下方選單：",
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_inline(),
        )
        return

    county_name = sites[0]["county"]
    _track_query(user_id, county=county_name)
    caption = format_county_html(sites, all_sites)
    buf = await asyncio.to_thread(make_comparison_chart, sites, all_sites)
    buttons = county_action_buttons(county_name, user_id)
    await _reply_photo_safe(target_msg, buf, caption, reply_markup=buttons)


async def send_compare(target_msg, user_id: int | None, name_a: str, name_b: str):
    await target_msg.chat.send_action(ChatAction.UPLOAD_PHOTO)
    try:
        sites_a, _ = await asyncio.to_thread(query_with_all, name_a)
        sites_b, _ = await asyncio.to_thread(query_with_all, name_b)
    except requests.RequestException:
        await target_msg.reply_text("環境部 API 連線逾時，請稍後再試。")
        return
    if not sites_a or not sites_b:
        await target_msg.reply_text(
            "找不到其中一個縣市，請確認名稱（範例：<code>台北 vs 高雄</code> 或 <code>/compare 臺中 臺北</code>）。",
            parse_mode=ParseMode.HTML,
        )
        return
    ca, cb = sites_a[0]["county"], sites_b[0]["county"]
    _track_query(user_id, counties=[ca, cb])
    buf = await asyncio.to_thread(make_compare_chart, sites_a, sites_b)
    caption = format_compare_html(sites_a, sites_b)
    await _reply_photo_safe(
        target_msg,
        buf,
        caption,
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton(f"查看 {ca}", callback_data=f"county:{ca}"),
                InlineKeyboardButton(f"查看 {cb}", callback_data=f"county:{cb}"),
            ],
            [
                InlineKeyboardButton("再比一組縣市", callback_data="pk_pick1"),
                InlineKeyboardButton("主選單", callback_data="menu"),
            ],
        ]),
    )


async def send_rank(target_msg, user_id: int | None = None):
    await target_msg.chat.send_action(ChatAction.UPLOAD_PHOTO)
    try:
        all_sites = await asyncio.to_thread(fetch_all)
    except requests.RequestException:
        await target_msg.reply_text("環境部 API 連線逾時，請稍後再試。")
        return
    _track_query(user_id)
    buf = await asyncio.to_thread(make_ranking_chart, all_sites)
    await _reply_photo_safe(
        target_msg,
        buf,
        format_rank_html(all_sites),
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton("全臺 22 縣市總覽", callback_data="overview"),
                InlineKeyboardButton("重新整理", callback_data="rank"),
            ],
            [InlineKeyboardButton("主選單", callback_data="menu")],
        ]),
    )


async def send_overview(target_msg, user_id: int | None = None):
    await target_msg.chat.send_action(ChatAction.UPLOAD_PHOTO)
    try:
        all_sites = await asyncio.to_thread(fetch_all)
    except requests.RequestException:
        await target_msg.reply_text("環境部 API 連線逾時，請稍後再試。")
        return
    _track_query(user_id)
    buf = await asyncio.to_thread(make_overview_chart, all_sites)
    await _reply_photo_safe(
        target_msg,
        buf,
        format_overview_html(all_sites),
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton("紅黑榜 Top 5", callback_data="rank"),
                InlineKeyboardButton("重新整理", callback_data="overview"),
            ],
            [InlineKeyboardButton("主選單", callback_data="menu")],
        ]),
    )


async def send_pollutant(
    target_msg,
    user_id: int | None,
    pol_key: str,
    county_query: str | None = None,
    station_name: str | None = None,
):
    await target_msg.chat.send_action(ChatAction.UPLOAD_PHOTO)
    try:
        if station_name:
            all_sites = await asyncio.to_thread(fetch_all)
            station = next((s for s in all_sites if s["sitename"] == station_name), None)
            if not station:
                await target_msg.reply_text("找不到該測站，請重新選擇。", reply_markup=pollutant_region_inline(pol_key))
                return
            county_sites = None
            county_name = station["county"]
            _track_query(user_id, county=county_name)
        elif county_query:
            county_sites, all_sites = await asyncio.to_thread(query_with_all, county_query)
            if not county_sites:
                await target_msg.reply_text("找不到該縣市，請重新選擇。", reply_markup=pollutant_region_inline(pol_key))
                return
            if len(county_sites) == 1:
                station = county_sites[0]
                station_name = station["sitename"]
                county_sites = None
                county_name = station["county"]
            else:
                station = None
                county_name = county_sites[0]["county"]
            _track_query(user_id, county=county_name)
        else:
            all_sites = await asyncio.to_thread(fetch_all)
            county_sites = None
            station = None
            county_name = None
            _track_query(user_id)
    except requests.RequestException:
        await target_msg.reply_text("環境部 API 連線逾時，請稍後再試。")
        return

    buf = await asyncio.to_thread(make_pollutant_chart, pol_key, all_sites, county_sites, station)
    caption = format_pollutant_html(pol_key, all_sites, county_sites, station)
    await _reply_photo_safe(
        target_msg,
        buf,
        caption,
        reply_markup=pollutant_menu_inline(county=county_name, station_name=station_name, active_key=pol_key),
    )


async def send_favorites(target_msg, user_id: int):
    favs = get_favorites(user_id)
    if not favs:
        await target_msg.reply_text(
            "<b>尚未加入任何關注縣市</b>\n"
            "先查詢一個縣市，再點選卡片下方的「加入關注」，之後就能一鍵總覽。",
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_inline(),
        )
        return
    try:
        all_sites = await asyncio.to_thread(fetch_all)
    except requests.RequestException:
        await target_msg.reply_text("環境部 API 連線逾時，請稍後再試。")
        return
    _track_query(user_id)
    rows = [
        [InlineKeyboardButton(f"{c}", callback_data=f"county:{c}") for c in favs[i:i + 3]]
        for i in range(0, len(favs), 3)
    ]
    if len(favs) >= 2:
        rows.append([InlineKeyboardButton(f"對比：{favs[0]} vs {favs[1]}", callback_data=f"pk:{favs[0]}|{favs[1]}")])
    rows.append([InlineKeyboardButton("主選單", callback_data="menu")])
    await target_msg.reply_text(
        format_favorites_html(favs, all_sites) + _stale_banner(),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )


def admin_panel_inline() -> InlineKeyboardMarkup:
    maint_label = "關閉維護模式" if _maintenance_enabled else "開啟維護模式"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("使用統計", callback_data="admin:stats"),
            InlineKeyboardButton("近 7 日趨勢", callback_data="admin:trend"),
        ],
        [
            InlineKeyboardButton("系統健康狀態", callback_data="admin:health"),
            InlineKeyboardButton("API 延遲測速", callback_data="admin:ping_api"),
        ],
        [
            InlineKeyboardButton("刷新 API 快取", callback_data="admin:refresh_cache"),
            InlineKeyboardButton("匯出統計 CSV", callback_data="admin:export_stats"),
        ],
        [
            InlineKeyboardButton("測試告警通道", callback_data="admin:test_alert"),
            InlineKeyboardButton("寄送日誌匯總", callback_data="admin:send_logs"),
        ],
        [
            InlineKeyboardButton(maint_label, callback_data="admin:maint_toggle"),
            InlineKeyboardButton("重置統計", callback_data="admin:reset_confirm"),
        ],
        [
            InlineKeyboardButton("全系統自癒檢測", callback_data="admin:heal"),
            InlineKeyboardButton("重啟機器人", callback_data="admin:restart_confirm"),
        ],
    ])


async def send_admin_panel(target_msg):
    maint_status = "[維護中]" if _maintenance_enabled else "[正常服務]"
    text = (
        "<b>管理員總控面板</b>\n"
        f"狀態：{maint_status}　｜　運行時間：<code>{_format_uptime(time.monotonic() - BOT_START_MONOTONIC)}</code>\n"
        "<blockquote>"
        "• /admin — 開啟此管理員總控面板\n"
        "• /stats — 使用統計儀表板＋熱門縣市 Top 5 圖\n"
        "• /trend — 近 7 日查詢量與活躍人數趨勢圖\n"
        "• /health — 系統健康、快取、巡檢與告警診斷\n"
        "• /refresh_cache — 強制清空並刷新環境部 API 快取\n"
        "• /ping_api — 實測環境部 API 延遲與可用性\n"
        "• /export_stats — 匯出完整統計報表 CSV 檔\n"
        "• /test_alert — 測試 Telegram 與 Email 告警通道\n"
        "• /send_logs — 立即寄送本期系統日誌匯總信\n"
        "• /heal — 全系統 6 大模組主動檢測與自我修復\n"
        "• /repair_llm — 單獨檢測 AI 模型並切換健康備援\n"
        "• /broadcast <code>公告內容</code> — 全體用戶推播（含預覽確認）\n"
        "• /maintenance <code>on|off [公告]</code> — 切換維護模式\n"
        "• /reset_stats — 清空全部統計資料（含二次確認）\n"
        "• /restart — 從 Telegram 遠端重啟機器人（含確認）\n"
        "• /myid — 查詢 Telegram user_id"
        "</blockquote>"
        "直接點下方按鈕可快速執行："
    )
    await target_msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=admin_panel_inline())


async def send_stats(target_msg):
    await target_msg.chat.send_action(ChatAction.UPLOAD_PHOTO)
    summary = await asyncio.to_thread(get_stats_summary)
    buf = await asyncio.to_thread(make_stats_chart, summary)
    await _reply_photo_safe(
        target_msg,
        buf,
        format_stats_html(summary),
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton("重新整理", callback_data="admin:stats"),
                InlineKeyboardButton("近 7 日趨勢", callback_data="admin:trend"),
            ],
            [
                InlineKeyboardButton("匯出 CSV", callback_data="admin:export_stats"),
                InlineKeyboardButton("管理員面板", callback_data="admin:panel"),
            ],
        ]),
    )


async def send_trend(target_msg):
    await target_msg.chat.send_action(ChatAction.UPLOAD_PHOTO)
    summary = await asyncio.to_thread(get_stats_summary)
    trend = await asyncio.to_thread(get_daily_trend, 7)
    buf = await asyncio.to_thread(make_trend_chart, trend, summary)
    lines = "\n".join(
        f"• <code>{r['full_date']}</code>：<b>{r['queries']:,}</b> 次查詢 / <b>{r['users']:,}</b> 人活躍"
        for r in trend
    )
    caption = (
        "<b>近 7 日使用趨勢（臺灣時間 UTC+8）</b>\n"
        f"<blockquote>{lines}</blockquote>"
    )
    await _reply_photo_safe(
        target_msg,
        buf,
        caption,
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton("回到總覽統計", callback_data="admin:stats"),
                InlineKeyboardButton("匯出 CSV", callback_data="admin:export_stats"),
            ],
            [InlineKeyboardButton("管理員面板", callback_data="admin:panel")],
        ]),
    )


async def send_health(target_msg):
    cache = get_cache_info()
    data_dir = get_data_dir()
    writable = os.access(data_dir if data_dir.exists() else data_dir.parent, os.W_OK)
    uptime = _format_uptime(time.monotonic() - BOT_START_MONOTONIC)
    age_txt = f"{cache['age_sec']} 秒前" if cache["age_sec"] is not None else "尚未載入"
    stale_txt = "[降級] 過期快取中" if cache["stale"] else "[正常]"
    maint_txt = f"[維護中] {html.escape(_maintenance_msg)}" if _maintenance_enabled else "[正常服務]"
    env_moenv = "[已設定]" if os.getenv("MOENV_API_KEY") else "[未設定]"
    env_tg = "[已設定]" if TOKEN else "[未設定]"
    admin_count = len(get_admin_ids())
    env_admin = f"[已設定] {admin_count} 人" if admin_count else "[未設定]"
    env_data_dir = f"<code>{html.escape(str(data_dir))}</code>"
    if is_cloud_sync_enabled():
        sync_st = get_sync_status()
        pending_n = int(sync_st["pending_count"])
        gist_txt = f"[已啟用] 待補送 {pending_n} 筆" if pending_n else "[已啟用] 同步正常"
    else:
        gist_txt = "[未設定]"
    if is_llm_enabled():
        llm_st = get_llm_status()
        active_m = str(llm_st["active_model"])
        primary_m = str(llm_st["primary_model"])
        cooled = llm_st["cooled_down_models"]
        if llm_st["failover_active"]:
            llm_txt = f"[備援運行中] <code>{html.escape(active_m)}</code>（主模型 <code>{html.escape(primary_m)}</code> 冷卻中）"
        else:
            llm_txt = f"[已啟用] <code>{html.escape(active_m)}</code>"
        if cooled:
            llm_txt += f"｜熔斷中 {len(cooled)} 個"
    else:
        llm_txt = "[未設定]"
    sched_cnt = get_total_schedule_count()
    alert_cnt = get_total_alert_count()
    sched_engine = "[運行中]" if (_scheduler_task is not None and not _scheduler_task.done()) else "[未啟動]"
    mon_engine = "[運行中]" if (_monitor_task is not None and not _monitor_task.done()) else "[未啟動]"
    email_txt = f"[已啟用] {get_email_backend()}" if is_email_alert_enabled() else "[未設定]"
    mode_txt = "Webhook（自動喚醒／零衝突）" if _get_webhook_url() else "Polling"

    text = (
        "<b>系統健康狀態診斷</b>\n"
        "<blockquote>"
        f"• 服務狀態：{maint_txt}\n"
        f"• 運行模式：{mode_txt}\n"
        f"• 啟動時間（UTC+8）：<code>{BOT_START_TW}</code>\n"
        f"• 持續運行：<b>{uptime}</b>\n"
        f"• Python 版本：<code>{platform.python_version()}</code>\n"
        f"• 容器記憶體：{f'{rss_mb:.1f} MB / 512 MB' if (rss_mb := get_memory_rss_mb()) is not None else 'N/A'}"
        "</blockquote>\n"
        "<b>環境部 API 快取狀態</b>\n"
        "<blockquote>"
        f"• 快取狀態：{stale_txt}\n"
        f"• 測站數量：<b>{cache['station_count']}</b> 站\n"
        f"• 上次拉取：{age_txt}（TTL {cache['ttl_sec']} 秒）\n"
        f"• 資料發布時間：<code>{html.escape(cache['publishtime'] or '無')}</code>"
        "</blockquote>\n"
        "<b>環境、雲端備份與模組檢查</b>\n"
        "<blockquote>"
        f"• 環境變數：MOENV {env_moenv} ｜ TG {env_tg} ｜ ADMIN {env_admin}\n"
        f"• 雲端同步（Gist）：{gist_txt}\n"
        f"• 開源大模型（AI）：{llm_txt}\n"
        f"• 定時排程引擎：{sched_engine}（排程 <b>{sched_cnt}</b> 組｜預警 <b>{alert_cnt}</b> 組）\n"
        f"• 自動巡檢告警：{mon_engine} ｜ Email：{email_txt}（可用 /test_alert 測試）\n"
        f"• 資料目錄：{env_data_dir}（{'可寫入' if writable else '不可寫入'}）\n"
        f"• 上次全系統自癒：{html.escape(str(_last_heal_summary.get('checked_at') or '尚未執行'))}"
        "</blockquote>"
    )
    await target_msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=admin_panel_inline())


async def send_refresh_cache(target_msg):
    await target_msg.chat.send_action(ChatAction.TYPING)
    t0 = time.monotonic()
    clear_cache()
    try:
        sites = await asyncio.to_thread(fetch_all, True)
    except Exception as exc:
        await target_msg.reply_text(
            f"<b>[失敗] 刷新環境部 API 快取失敗</b>\n<code>{html.escape(str(exc))}</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    ms = int((time.monotonic() - t0) * 1000)
    pub = sites[0].get("publishtime", "") if sites else ""
    await target_msg.reply_text(
        f"<b>環境部 API 快取已強制刷新</b>\n"
        f"<blockquote>"
        f"• 抓取筆數：<b>{len(sites)}</b> 座測站\n"
        f"• 耗時：<b>{ms} ms</b>\n"
        f"• 最新發布時間：<code>{html.escape(pub or '未知')}</code>"
        f"</blockquote>",
        parse_mode=ParseMode.HTML,
        reply_markup=admin_panel_inline(),
    )


async def send_ping_api(target_msg):
    await target_msg.chat.send_action(ChatAction.TYPING)
    t0 = time.monotonic()
    try:
        sites = await asyncio.to_thread(fetch_all, True)
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        await target_msg.reply_text(
            f"<b>[失敗] 環境部 API 測速失敗（{ms} ms）</b>\n<code>{html.escape(str(exc))}</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    ms = int((time.monotonic() - t0) * 1000)
    valid_cnt = sum(1 for s in sites if s.get("aqi") is not None)
    grade = "極快" if ms < 800 else ("正常" if ms < 2500 else "偏慢")
    await target_msg.reply_text(
        f"<b>環境部 API 即時測速報告</b>\n"
        f"<blockquote>"
        f"• 回應延遲：<b>{ms} ms</b>（{grade}）\n"
        f"• 總測站數：<b>{len(sites)}</b> 站（有效 AQI：<b>{valid_cnt}</b> 站）\n"
        f"• 最新發布時間：<code>{html.escape((sites[0].get('publishtime') or '') if sites else '無')}</code>"
        f"</blockquote>",
        parse_mode=ParseMode.HTML,
        reply_markup=admin_panel_inline(),
    )


async def send_export_stats(target_msg):
    await target_msg.chat.send_action(ChatAction.UPLOAD_DOCUMENT)
    filename, csv_bytes = await asyncio.to_thread(export_stats_csv)
    doc = io.BytesIO(csv_bytes)
    doc.name = filename
    await target_msg.reply_document(
        document=doc,
        filename=filename,
        caption="<b>匿名使用統計 CSV 報表</b>（UTF-8 BOM，Excel 開啟不亂碼）",
        parse_mode=ParseMode.HTML,
    )


async def send_reset_stats_confirm(target_msg):
    await target_msg.reply_text(
        "<b>確定要清空全部使用統計資料嗎？</b>\n"
        "此操作會將累積人數、查詢次數、每日趨勢與縣市排行歸零，且無法復原。",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton("確認清空", callback_data="admin:reset_do"),
                InlineKeyboardButton("取消", callback_data="admin:reset_cancel"),
            ]
        ]),
    )


async def send_restart_confirm(target_msg):
    await target_msg.reply_text(
        "<b>確定要重新啟動機器人嗎？</b>\n"
        "確認後 Render 會在約 <b>15～30 秒</b>內自動拉起全新容器，期間短暫無法回應。",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton("確認重啟", callback_data="admin:restart_do"),
                InlineKeyboardButton("取消", callback_data="admin:restart_cancel"),
            ]
        ]),
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    welcome = (
        "<b>臺灣即時空氣品質查詢</b>\n"
        "直接輸入縣市或測站名稱（如 <code>台中</code>、<code>埔里</code>），"
        "或傳送定位找附近測站，也能從下方選單操作。\n\n"
        "<i>不紀錄姓名、帳號與對話內容，定位僅即時計算距離（詳見 /privacy）。</i>"
    )
    await update.message.reply_text(welcome, parse_mode=ParseMode.HTML, reply_markup=quick_reply_keyboard())
    await update.message.reply_text("請選擇功能或區域：", reply_markup=main_menu_inline())


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "<b>可用指令與查詢方式</b>\n"
        "<blockquote>"
        "• 輸入縣市或測站：<code>台北</code>、<code>臺中</code>、<code>埔里</code>\n"
        "• 雙城對比：<code>台北 vs 高雄</code> 或 /compare\n"
        "• /pollutant — 依單一污染物查詢（PM2.5、PM10、O3、NO2、SO2、CO）\n"
        "• /overview — 全臺 22 縣市平均 AQI 總覽\n"
        "• /rank — 全臺最佳／最差 Top 5 紅黑榜\n"
        "• /fav — 我的關注縣市\n"
        "• /notify — 設定每週定時推播通知\n"
        "• /alert — 設定縣市或測站 AQI 超標主動預警（可自訂數值）\n"
        "• /ask 問題 — 單次問答\n"
        "• /chat — 開啟或關閉連續對話模式\n"
        "• /guide — 空品分級標準與污染物說明\n"
        "• /privacy — 隱私與資料說明\n"
        "• 傳送定位 — 查詢距離最近的 3 座測站"
        "</blockquote>"
        "資料來源：環境部開放資料 <code>aqx_p_432</code>（每小時更新）。"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=main_menu_inline())


async def guide_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _check_maintenance(update.message, update.effective_user.id):
        return
    await update.message.reply_text(
        _format_guide_html("aqi"),
        parse_mode=ParseMode.HTML,
        reply_markup=guide_tabs_inline("aqi"),
    )


async def notify_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if await _check_maintenance(update.message, user_id):
        return
    _notify_drafts.pop(user_id, None)
    await update.message.reply_text(
        _format_notify_list_html(user_id),
        parse_mode=ParseMode.HTML,
        reply_markup=notify_list_inline(user_id),
    )


async def alert_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if await _check_maintenance(update.message, user_id):
        return
    _alert_drafts.pop(user_id, None)
    raw = (update.message.text or "").strip()
    parts = raw.split()
    if len(parts) >= 3:
        raw_target = parts[1]
        threshold = parse_threshold_int(" ".join(parts[2:]))
        if threshold is None:
            await update.message.reply_text(
                f"AQI 閾值格式不正確，請輸入 {MIN_ALERT_THRESHOLD}~{MAX_ALERT_THRESHOLD} 的整數，例如：<code>/alert 臺中 101</code> 或 <code>/alert 西屯 120</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=alert_list_inline(user_id),
            )
            return
        all_sites = await asyncio.to_thread(fetch_all)
        t_type, resolved, candidates = _resolve_alert_target(raw_target, all_sites)
        if t_type and resolved:
            _, msg_txt, _ = await asyncio.to_thread(add_alert, user_id, t_type, resolved, threshold)
            await update.message.reply_text(
                f"{msg_txt}\n\n" + _format_alert_list_html(user_id),
                parse_mode=ParseMode.HTML,
                reply_markup=alert_list_inline(user_id),
            )
            return
        if candidates:
            _alert_drafts[user_id] = {
                "target_type": "station",
                "target": None,
                "preset_threshold": threshold,
                "awaiting_station": False,
                "awaiting_threshold": False,
            }
            _touch_temp_state("alt", user_id)
            rows = [
                [InlineKeyboardButton(name, callback_data=f"alt:s:{name}") for name in candidates[i:i + 3]]
                for i in range(0, len(candidates), 3)
            ]
            rows.append([InlineKeyboardButton("返回預警清單", callback_data="alt:list")])
            await update.message.reply_text(
                f"找到多個符合「<b>{html.escape(raw_target)}</b>」的測站，請點選要設定 AQI &gt;= <code>{threshold}</code> 的測站：",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(rows),
            )
            return
        await update.message.reply_text(
            f"找不到縣市或測站「<b>{html.escape(raw_target)}</b>」，請改用下方互動選單選擇：",
            parse_mode=ParseMode.HTML,
            reply_markup=alert_list_inline(user_id),
        )
        return
    await update.message.reply_text(
        _format_alert_list_html(user_id),
        parse_mode=ParseMode.HTML,
        reply_markup=alert_list_inline(user_id),
    )


async def ask_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if await _check_maintenance(update.message, user_id):
        return
    raw_text = update.message.text or ""
    parts = raw_text.split(None, 1)
    if len(parts) < 2 or not parts[1].strip():
        await update.message.reply_text(
            "<b>問答對話</b>\n"
            "• 單次提問：<code>/ask 今天台中適合戶外慢跑嗎？</code>\n"
            "• 連續對話：輸入 /chat 或點下方按鈕開啟",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("進入連續對話", callback_data="ai:open")],
                [InlineKeyboardButton("回主選單", callback_data="menu")],
            ]),
        )
        return
    question = parts[1].strip()
    markup = ai_chat_inline() if user_id in _ai_chat_users else InlineKeyboardMarkup(
        [[InlineKeyboardButton("進入連續對話", callback_data="ai:open")]]
    )
    await _reply_ai(update.message, user_id, question, markup)


def _format_ai_html(raw: str) -> str:
    text = raw[:3500] + ("…" if len(raw) > 3500 else "")
    slots: list[str] = []

    def _hold(snippet: str) -> str:
        idx = len(slots)
        slots.append(snippet)
        return f"\x00SLOT{idx}\x00"

    text = re.sub(
        r"```(?:\w+)?\n?(.*?)```",
        lambda m: _hold(f"<pre>{html.escape(m.group(1).strip())}</pre>"),
        text,
        flags=re.S,
    )
    text = re.sub(
        r"`([^`\n]+)`",
        lambda m: _hold(f"<code>{html.escape(m.group(1))}</code>"),
        text,
    )
    text = html.escape(text)
    text = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", text)
    text = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?m)^\s*[-*]\s+", "• ", text)
    for i, val in enumerate(slots):
        text = text.replace(f"\x00SLOT{i}\x00", val)
    return text


async def _reply_ai(message, user_id: int, question: str, markup: InlineKeyboardMarkup):
    placeholder = await message.reply_text("思考中…")
    try:
        reply = await asyncio.to_thread(ask_llm, user_id, question, True)
    except Exception as exc:
        logger.error("AI 回覆例外：%s", exc, exc_info=exc)
        reply = f"處理時發生錯誤（{type(exc).__name__}），請稍後再試。"
    _track_query(user_id)
    final_html = _format_ai_html(reply)
    try:
        await placeholder.edit_text(final_html, parse_mode=ParseMode.HTML, reply_markup=markup)
    except Exception:
        fallback = reply[:3500]
        try:
            await placeholder.edit_text(fallback, reply_markup=markup)
        except Exception:
            await message.reply_text(fallback, reply_markup=markup)


async def chat_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if await _check_maintenance(update.message, user_id):
        return
    if user_id in _ai_chat_users:
        _ai_chat_users.discard(user_id)
        set_ai_chat_mode(user_id, False)
        await update.message.reply_text(
            "已結束連續對話，現在直接輸入縣市或測站名稱即可查詢空品。",
            reply_markup=main_menu_inline(),
        )
        return
    if not is_llm_enabled():
        await update.message.reply_text("目前尚未設定模型金鑰，暫時無法使用對話功能。")
        return
    _ai_chat_users.add(user_id)
    set_ai_chat_mode(user_id, True)
    await update.message.reply_text(
        "已進入連續對話模式，直接打字即可提問（隨時可點下方按鈕結束）：",
        reply_markup=ai_chat_inline(),
    )


async def privacy_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "<b>隱私權與資料安全說明</b>\n"
        "<blockquote>"
        "• <b>不儲存個資與對話</b>：不紀錄您的姓名、Telegram 帳號、電話或任何對話文字。\n"
        "• <b>GPS 定位不留存</b>：您傳送的位置座標僅在記憶體中即時計算最近測站距離，算完即釋放，不寫入硬碟或資料庫。\n"
        "• <b>匿名統計原則</b>：僅紀錄匿名數字 ID 與縣市查詢次數作為系統統計與關注清單，無法對應個人身分。\n"
        "• <b>傳輸與驗證保護</b>：全程 HTTPS 加密傳輸，Webhook 端點強制驗證官方密鑰，並完全開源供公開檢視。"
        "</blockquote>"
        "原始碼儲存庫：https://github.com/Vito0809/tw-aqi-bot"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=main_menu_inline())


async def rank_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _check_maintenance(update.message, update.effective_user.id):
        return
    await send_rank(update.message, update.effective_user.id)


async def overview_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _check_maintenance(update.message, update.effective_user.id):
        return
    await send_overview(update.message, update.effective_user.id)


async def fav_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _check_maintenance(update.message, update.effective_user.id):
        return
    await send_favorites(update.message, update.effective_user.id)


async def compare_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _check_maintenance(update.message, update.effective_user.id):
        return
    if not context.args:
        await update.message.reply_text(
            "<b>雙城空品對比（步驟 1/2）</b>\n請選擇第 1 個縣市所在區域，或點選常用組合：",
            parse_mode=ParseMode.HTML,
            reply_markup=pk_step1_inline(),
        )
        return
    if len(context.args) == 1:
        try:
            sites, _ = await asyncio.to_thread(query_with_all, context.args[0])
        except requests.RequestException:
            await update.message.reply_text("環境部 API 連線逾時，請稍後再試。")
            return
        if not sites:
            await update.message.reply_text(
                "找不到這個縣市，請從下方選單選擇第 1 個縣市：",
                reply_markup=pk_step1_inline(),
            )
            return
        city1 = sites[0]["county"]
        await update.message.reply_text(
            f"<b>雙城空品對比（步驟 2/2）</b>\n已選第 1 個縣市：<b>{city1}</b>\n請選擇要對比的第 2 個縣市：",
            parse_mode=ParseMode.HTML,
            reply_markup=pk_step2_inline(city1),
        )
        return
    await send_compare(update.message, update.effective_user.id, context.args[0], context.args[1])


async def pollutant_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _check_maintenance(update.message, update.effective_user.id):
        return
    if not context.args:
        await update.message.reply_text(
            "<b>依污染物即時監測（步驟 1/3）</b>\n請選擇要查看的污染物：",
            parse_mode=ParseMode.HTML,
            reply_markup=pollutant_menu_inline(),
        )
        return
    pol_key = normalize_pollutant(context.args[0])
    if not pol_key:
        await update.message.reply_text(
            "找不到該污染物，請從下方選擇：",
            reply_markup=pollutant_menu_inline(),
        )
        return
    if len(context.args) >= 2:
        await send_pollutant(update.message, update.effective_user.id, pol_key, county_query=context.args[1])
        return
    meta = POLLUTANTS[pol_key]
    await update.message.reply_text(
        f"<b>依污染物即時監測（步驟 2/3）</b>\n已選污染物：<b>{meta['name']}</b>\n請選擇查詢區域或縣市：",
        parse_mode=ParseMode.HTML,
        reply_markup=pollutant_region_inline(pol_key),
    )


async def myid_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    await update.message.reply_text(
        f"🆔 你的 Telegram <code>user_id</code>：<code>{user_id}</code>\n"
        f"若要啟用管理員功能，請將此數字填入雲端平台的環境變數 <code>ADMIN_USER_ID</code>。",
        parse_mode=ParseMode.HTML,
    )


async def _require_admin(update: Update) -> bool:
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("此指令僅限管理員使用。")
        return False
    return True


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    await send_admin_panel(update.message)


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    await send_stats(update.message)


async def trend_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    await send_trend(update.message)


async def health_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    await send_health(update.message)


async def refresh_cache_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    await send_refresh_cache(update.message)


async def ping_api_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    await send_ping_api(update.message)


async def export_stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    await send_export_stats(update.message)


async def reset_stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    await send_reset_stats_confirm(update.message)


async def restart_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    await send_restart_confirm(update.message)


async def send_test_alert(target_msg):
    await target_msg.chat.send_action(ChatAction.TYPING)
    res = await asyncio.to_thread(
        report_issue,
        "test",
        "管理員手動告警測試",
        "這是一則手動觸發的測試訊息，代表監控與告警通道運作正常。",
        "無需處理",
        True,
    )
    tg_ok, tg_msg = res["telegram"]
    em_ok, em_msg = res["email"]
    await target_msg.reply_text(
        "<b>告警通道測試結果</b>\n"
        f"• Telegram 管理員私訊：{'[成功]' if tg_ok else '[失敗]'} {html.escape(tg_msg)}\n"
        f"• Email 告警（{html.escape(get_email_backend())}）：{'[成功]' if em_ok else '[未啟用/略過]'} {html.escape(em_msg)}",
        parse_mode=ParseMode.HTML,
        reply_markup=admin_panel_inline(),
    )


async def test_alert_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    await send_test_alert(update.message)


def _build_digest_status() -> str:
    cache = get_cache_info()
    uptime = _format_uptime(time.monotonic() - BOT_START_MONOTONIC)
    mode = "Webhook" if _get_webhook_url() else "Polling"
    if is_llm_enabled():
        llm_st = get_llm_status()
        llm = f"{llm_st['active_model']}（備援中）" if llm_st["failover_active"] else str(llm_st["active_model"])
    else:
        llm = "未啟用"
    return (
        f"運行模式：{mode}｜持續運行：{uptime}\n"
        f"環境部快取：{cache['station_count']} 站（{'降級快取' if cache['stale'] else '正常'}）\n"
        f"AI 模型：{llm}｜排程：{get_total_schedule_count()} 組｜預警：{get_total_alert_count()} 組"
        + (f"｜記憶體：{rss:.1f} MB" if (rss := get_memory_rss_mb()) is not None else "")
    )


async def send_logs_digest(target_msg):
    await target_msg.chat.send_action(ChatAction.TYPING)
    ok, detail, counts = await asyncio.to_thread(send_log_digest, _build_digest_status())
    hours = get_digest_interval_hours()
    sched_hint = f"每 {hours:g} 小時自動寄送" if hours > 0 else "已停用定時寄送"
    await target_msg.reply_text(
        "<b>日誌匯總寄送結果</b>\n"
        f"• 狀態：{'[成功]' if ok else '[失敗]'} {html.escape(detail)}\n"
        f"• 本期日誌：ERROR {counts['error']} ｜ WARNING {counts['warning']} ｜ INFO {counts['info']}\n"
        f"• 排程設定：{sched_hint}",
        parse_mode=ParseMode.HTML,
        reply_markup=admin_panel_inline(),
    )


async def send_logs_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    await send_logs_digest(update.message)


async def send_repair_llm(target_msg):
    await target_msg.chat.send_action(ChatAction.TYPING)
    if not is_llm_enabled():
        await target_msg.reply_text(
            "<b>AI 模型檢測與自動修復</b>\n• 狀態：[未啟用] 尚未設定 <code>LLM_API_KEY</code>。",
            parse_mode=ParseMode.HTML,
            reply_markup=admin_panel_inline(),
        )
        return
    res = await asyncio.to_thread(probe_and_repair_llm, True)
    st = get_llm_status()
    if res.get("repaired"):
        badge = "[已自動修復]"
    elif res.get("ok"):
        badge = "[健康正常]"
    else:
        badge = "[檢測異常]"
    cooled = st["cooled_down_models"]
    cooled_txt = "、".join(f"{m} ({sec}s)" for m, sec in cooled.items()) if cooled else "無"
    action_line = f"\n• 自動處理：{html.escape(str(res['action']))}" if res.get("action") else ""
    text = (
        "<b>AI 模型主動檢測與自我修復結果</b>\n"
        "<blockquote>"
        f"• 檢測結果：{badge}\n"
        f"• 目前啟用模型：<code>{html.escape(str(st['active_model']))}</code>\n"
        f"• 設定主模型：<code>{html.escape(str(st['primary_model']))}</code>\n"
        f"• 熔斷冷卻中：<code>{html.escape(cooled_txt)}</code>\n"
        f"• 檢測詳情：{html.escape(str(res.get('detail') or '無'))}"
        f"{action_line}"
        "</blockquote>"
    )
    await target_msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=admin_panel_inline())


async def repair_llm_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    await send_repair_llm(update.message)


async def _heal_webhook_if_needed(app: Application | None, force: bool = False) -> dict[str, object]:
    base_url = _get_webhook_url()
    if not base_url:
        return {"ok": True, "repaired": False, "detail": "Polling 模式（免 Webhook）", "action": ""}
    if app is None:
        return {"ok": True, "repaired": False, "detail": "略過（尚未初始化）", "action": ""}
    expected = f"{base_url}/webhook"
    secret = hashlib.sha256(TOKEN.encode("utf-8")).hexdigest()[:32]
    try:
        info = await app.bot.get_webhook_info()
        has_err = bool(getattr(info, "last_error_message", ""))
        mismatch = (info.url or "").rstrip("/") != expected
        if mismatch or has_err or force:
            if mismatch or has_err:
                await app.bot.set_webhook(
                    url=expected,
                    secret_token=secret,
                    drop_pending_updates=False,
                    allowed_updates=Update.ALL_TYPES,
                )
                reason = "網址不一致" if mismatch else f"上次錯誤：{info.last_error_message}"
                return {
                    "ok": True,
                    "repaired": True,
                    "detail": f"Webhook 異常（{reason}）",
                    "action": f"已自動重新註冊 Webhook：{expected}",
                }
        return {"ok": True, "repaired": False, "detail": f"Webhook 連線正常（待處理 {info.pending_update_count}）", "action": ""}
    except Exception as exc:
        return {
            "ok": False,
            "repaired": False,
            "detail": f"Webhook 檢測／修復失敗：{exc}",
            "action": "請確認 Render 對外 HTTPS 網址與 Telegram API 連線",
        }


def _heal_background_tasks(app: Application | None) -> dict[str, object]:
    global _scheduler_task, _digest_task
    if app is None:
        return {"ok": True, "repaired": False, "detail": "背景任務略過", "action": ""}
    restarted: list[str] = []
    if _scheduler_task is None or _scheduler_task.done():
        _scheduler_task = asyncio.create_task(_schedule_loop(app))
        restarted.append("定時推播排程")
    if _digest_task is None or _digest_task.done():
        _digest_task = asyncio.create_task(_log_digest_loop())
        restarted.append("定期日誌匯總")
    if restarted:
        names = "、".join(restarted)
        return {
            "ok": True,
            "repaired": True,
            "detail": f"偵測到背景協程中止（{names}）",
            "action": f"已自動重新啟動 {names}",
        }
    return {"ok": True, "repaired": False, "detail": "背景排程與日誌協程運行正常", "action": ""}


async def _run_system_self_heal(app: Application | None = None, force: bool = False) -> dict[str, object]:
    global _last_heal_summary
    target_app = app or _bot_app
    data_dir = get_data_dir()
    checks: list[tuple[str, dict[str, object]]] = []

    # 1. Background worker task watchdog
    checks.append(("背景任務", _heal_background_tasks(target_app)))

    # 2. Local JSON storage integrity and Gist restore
    storage_res = await asyncio.to_thread(heal_local_storage, data_dir)
    if storage_res.get("repaired"):
        reset_stats_cache()
        reset_scheduler_cache()
        _ai_chat_users.clear()
        _ai_chat_users.update(get_ai_chat_users())
    checks.append(("本機儲存", storage_res))

    # 3. GitHub Gist pending sync queue flush
    sync_res = await asyncio.to_thread(heal_cloud_sync, data_dir)
    checks.append(("雲端同步", sync_res))

    # 4. MOENV Open Data API & disk snapshot fallback
    moenv_res = await asyncio.to_thread(heal_moenv_api, force)
    checks.append(("環境部 API", moenv_res))

    # 5. AI LLM active probe, failover & primary recovery
    llm_res = await asyncio.to_thread(probe_and_repair_llm, force)
    checks.append(("AI 模型", llm_res))

    # 6. Telegram Webhook self-verification & re-registration
    webhook_res = await _heal_webhook_if_needed(target_app, force=force)
    checks.append(("Telegram 連線", webhook_res))

    # 7. Container RSS memory guard and stale temporary state pruning
    _prune_temp_states()
    mem_res = await asyncio.to_thread(heal_memory_usage)
    checks.append(("容器記憶體", mem_res))

    repaired_cnt = sum(1 for _, r in checks if r.get("repaired"))
    failed_cnt = sum(1 for _, r in checks if not r.get("ok"))
    checked_at = datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")
    _last_heal_summary = {
        "checked_at": checked_at,
        "ok": failed_cnt == 0,
        "repaired": repaired_cnt,
        "failed": failed_cnt,
    }
    return {
        "ok": failed_cnt == 0,
        "repaired": repaired_cnt,
        "failed": failed_cnt,
        "checked_at": checked_at,
        "checks": checks,
    }


async def send_system_heal(target_msg):
    await target_msg.chat.send_action(ChatAction.TYPING)
    report = await _run_system_self_heal(_bot_app, force=True)
    lines: list[str] = []
    for label, res in report["checks"]:
        if not res.get("ok"):
            tag = "[異常]"
        elif res.get("repaired"):
            tag = "[已自癒]"
        else:
            tag = "[正常]"
        detail = html.escape(str(res.get("detail") or ""))
        action = html.escape(str(res.get("action") or ""))
        row = f"• <b>{label}</b>：{tag} {detail}"
        if action:
            row += f"（{action}）"
        lines.append(row)
    summary_badge = (
        f"[存在 {report['failed']} 項異常]"
        if report["failed"]
        else (f"[完成 {report['repaired']} 項自動修復]" if report["repaired"] else "[全系統健康]")
    )
    text = (
        f"<b>全系統自癒檢測報告</b> {summary_badge}\n"
        f"檢測時間（UTC+8）：<code>{report['checked_at']}</code>\n"
        "<blockquote>" + "\n".join(lines) + "</blockquote>"
    )
    await target_msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=admin_panel_inline())


async def heal_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    await send_system_heal(update.message)


async def maintenance_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _maintenance_enabled, _maintenance_msg
    if not await _require_admin(update):
        return
    if not context.args:
        status = "[維護中]" if _maintenance_enabled else "[正常服務]"
        await update.message.reply_text(
            f"目前狀態：{status}\n"
            f"公告內容：{html.escape(_maintenance_msg)}\n\n"
            f"用法：\n"
            f"• <code>/maintenance on</code>（或 <code>/maintenance on 自訂公告文字</code>）\n"
            f"• <code>/maintenance off</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    action = context.args[0].lower()
    if action in ("on", "1", "true", "開", "開啟"):
        _maintenance_enabled = True
        if len(context.args) > 1:
            _maintenance_msg = " ".join(context.args[1:])
        await update.message.reply_text(
            f"<b>已開啟維護模式</b>（管理員本人不受影響）\n"
            f"一般使用者將看到：{html.escape(_maintenance_msg)}",
            parse_mode=ParseMode.HTML,
        )
    elif action in ("off", "0", "false", "關", "關閉"):
        _maintenance_enabled = False
        await update.message.reply_text("<b>已關閉維護模式</b>，已恢復正常服務。", parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(
            "請輸入 <code>/maintenance on [公告]</code> 或 <code>/maintenance off</code>",
            parse_mode=ParseMode.HTML,
        )


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return
    raw_text = update.message.text or ""
    parts = raw_text.split(None, 1)
    if len(parts) < 2 or not parts[1].strip():
        await update.message.reply_text(
            "用法：<code>/broadcast 公告內容</code>\n"
            "系統會先顯示預覽與目標人數，確認後才會正式發送。",
            parse_mode=ParseMode.HTML,
        )
        return
    msg_body = parts[1].strip()
    user_ids = await asyncio.to_thread(get_all_user_ids)
    _pending_broadcasts[update.effective_user.id] = msg_body
    _touch_temp_state("bc", update.effective_user.id)
    await update.message.reply_text(
        f"<b>公告推播預覽</b>\n"
        f"目標人數：<b>{len(user_ids):,}</b> 人\n"
        f"<blockquote><b>系統公告</b>\n\n{html.escape(msg_body)}</blockquote>\n"
        f"請確認是否立即發送：",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton("確認發送", callback_data="admin:bc_confirm"),
                InlineKeyboardButton("取消", callback_data="admin:bc_cancel"),
            ]
        ]),
    )


async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if await _check_maintenance(update.message, user_id):
        return
    await update.message.chat.send_action(ChatAction.UPLOAD_PHOTO)
    loc = update.message.location
    try:
        nearest, all_sites = await asyncio.to_thread(find_nearest_stations, loc.latitude, loc.longitude, 3)
    except requests.RequestException:
        await update.message.reply_text("環境部 API 連線逾時，請稍後再試。")
        return

    pending_pol = _pending_pollutant_gps.pop(user_id, None)
    if pending_pol and pending_pol in POLLUTANTS and nearest:
        top_station = nearest[0]
        _track_query(user_id, county=top_station["county"])
        buf = await asyncio.to_thread(make_pollutant_chart, pending_pol, all_sites, None, top_station)
        dist_note = f"\n距離最近：<b>{top_station['sitename']}</b>（約 {top_station['distance_km']} km）"
        caption = format_pollutant_html(pending_pol, all_sites, None, top_station) + dist_note
        near_row = [
            InlineKeyboardButton(
                f"{s['sitename']} ({s['distance_km']}km)",
                callback_data=f"pol_s:{pending_pol}|{s['sitename']}",
            )
            for s in nearest
        ]
        base_kb = pollutant_menu_inline(
            county=top_station["county"],
            station_name=top_station["sitename"],
            active_key=pending_pol,
        )
        merged_kb = InlineKeyboardMarkup([near_row, *base_kb.inline_keyboard])
        await _reply_photo_safe(update.message, buf, caption, reply_markup=merged_kb)
        return

    _track_query(user_id, county=nearest[0]["county"] if nearest else None)
    buf = await asyncio.to_thread(make_comparison_chart, nearest, all_sites, "離你最近的 3 座環境部測站空品對比")
    await _reply_photo_safe(
        update.message,
        buf,
        format_nearest_html(nearest),
        reply_markup=county_action_buttons(nearest[0]["county"], user_id),
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _maintenance_enabled
    q = update.callback_query
    user_id = q.from_user.id
    data = q.data

    if data.startswith("admin:"):
        if not is_admin(user_id):
            await q.answer("僅限管理員使用", show_alert=True)
            return
        await q.answer()
        action = data.split(":", 1)[1]
        if action == "panel":
            await send_admin_panel(q.message)
        elif action == "stats":
            await send_stats(q.message)
        elif action == "trend":
            await send_trend(q.message)
        elif action == "health":
            await send_health(q.message)
        elif action == "refresh_cache":
            await send_refresh_cache(q.message)
        elif action == "ping_api":
            await send_ping_api(q.message)
        elif action == "export_stats":
            await send_export_stats(q.message)
        elif action == "test_alert":
            await send_test_alert(q.message)
        elif action == "send_logs":
            await send_logs_digest(q.message)
        elif action == "heal":
            await send_system_heal(q.message)
        elif action == "repair_llm":
            await send_repair_llm(q.message)
        elif action == "maint_toggle":
            _maintenance_enabled = not _maintenance_enabled
            state_txt = "已開啟維護模式（管理員不受限）" if _maintenance_enabled else "已關閉維護模式"
            await q.message.reply_text(f"<b>{state_txt}</b>", parse_mode=ParseMode.HTML, reply_markup=admin_panel_inline())
        elif action == "reset_confirm":
            await send_reset_stats_confirm(q.message)
        elif action == "reset_do":
            ok = await asyncio.to_thread(reset_stats)
            msg = "已清空全部使用統計資料。" if ok else "已清空記憶體統計（磁碟寫入失敗）。"
            await q.message.reply_text(msg, reply_markup=admin_panel_inline())
        elif action == "reset_cancel":
            await q.message.reply_text("已取消重置統計。")
        elif action == "restart_confirm":
            await send_restart_confirm(q.message)
        elif action == "restart_cancel":
            await q.message.reply_text("已取消重啟。")
        elif action == "restart_do":
            await q.message.reply_text(
                "<b>正在重啟機器人…</b>\n請稍候約 <b>15～30 秒</b>後傳送 <code>/health</code> 確認恢復上線。",
                parse_mode=ParseMode.HTML,
            )
            async def _delayed_exit():
                await asyncio.to_thread(flush_now)
                await asyncio.sleep(1.0)
                logger.warning("管理員透過 Telegram 觸發遠端重啟，即將結束行程讓雲端平台自動重啟。")
                os._exit(1)
            asyncio.create_task(_delayed_exit())
        elif action == "bc_cancel":
            _pending_broadcasts.pop(user_id, None)
            await q.message.reply_text("已取消公告推播。")
        elif action == "bc_confirm":
            msg_body = _pending_broadcasts.pop(user_id, None)
            if not msg_body:
                await q.message.reply_text("找不到待發送的公告，請重新輸入 <code>/broadcast 內容</code>。", parse_mode=ParseMode.HTML)
                return
            user_ids = await asyncio.to_thread(get_all_user_ids)
            sent, failed = 0, 0
            payload = f"<b>系統公告</b>\n\n{html.escape(msg_body)}"
            for uid in user_ids:
                try:
                    await context.bot.send_message(chat_id=uid, text=payload, parse_mode=ParseMode.HTML)
                    sent += 1
                except RetryAfter as exc:
                    wait_s = min(float(getattr(exc, "retry_after", 1.0)) + 0.5, 30.0)
                    await asyncio.sleep(wait_s)
                    try:
                        await context.bot.send_message(chat_id=uid, text=payload, parse_mode=ParseMode.HTML)
                        sent += 1
                    except Exception:
                        failed += 1
                except Forbidden:
                    failed += 1
                    await asyncio.to_thread(disable_user_schedules, uid)
                    await asyncio.to_thread(disable_user_alerts, uid)
                except Exception:
                    failed += 1
                await asyncio.sleep(0.05)
            await q.message.reply_text(
                f"<b>公告推播完成</b>\n成功：<b>{sent:,}</b> 人　｜　失敗／封鎖：<b>{failed:,}</b> 人",
                parse_mode=ParseMode.HTML,
            )
        return

    if _maintenance_enabled and not is_admin(user_id):
        await q.answer(_maintenance_msg, show_alert=True)
        return

    if data.startswith("fav:"):
        county = data.split(":", 1)[1]
        added, _ = await asyncio.to_thread(toggle_favorite, user_id, county)
        await q.answer(f"已加入關注：{county}" if added else f"已取消關注：{county}", show_alert=False)
        try:
            await q.edit_message_reply_markup(reply_markup=county_action_buttons(county, user_id))
        except Exception:
            pass
        return

    await q.answer()

    if data == "menu":
        await q.message.reply_text("請選擇功能或區域：", reply_markup=main_menu_inline())
    elif data == "rank":
        await send_rank(q.message, user_id)
    elif data == "overview":
        await send_overview(q.message, user_id)
    elif data.startswith("guide:"):
        tab = data.split(":", 1)[1]
        if tab not in ("aqi", "pollutants", "tips"):
            tab = "aqi"
        await _edit_or_reply(q.message, _format_guide_html(tab), guide_tabs_inline(tab))
    elif data.startswith("ai:"):
        act = data.split(":", 1)[1]
        if act == "open":
            if not is_llm_enabled():
                await q.message.reply_text("目前尚未設定模型金鑰，暫時無法使用對話功能。")
                return
            _ai_chat_users.add(user_id)
            set_ai_chat_mode(user_id, True)
            await q.message.reply_text(
                "已進入連續對話模式，直接打字即可提問（隨時可點下方按鈕結束）：",
                reply_markup=ai_chat_inline(),
            )
        elif act == "clear":
            clear_history(user_id)
            await q.message.reply_text("已清除這次的對話紀錄。", reply_markup=ai_chat_inline())
        elif act == "exit":
            _ai_chat_users.discard(user_id)
            set_ai_chat_mode(user_id, False)
            await q.message.reply_text("已結束連續對話，回到空品查詢。", reply_markup=main_menu_inline())
    elif data.startswith("ntf:"):
        parts = data.split(":", 2)
        act = parts[1]
        arg = parts[2] if len(parts) > 2 else ""
        if act == "list":
            _notify_drafts.pop(user_id, None)
            await _edit_or_reply(q.message, _format_notify_list_html(user_id), notify_list_inline(user_id))
        elif act == "new":
            _notify_drafts[user_id] = {"county": None, "days": {0, 1, 2, 3, 4}, "awaiting_time": False}
            _touch_temp_state("ntf", user_id)
            await _edit_or_reply(
                q.message,
                "<b>新增定時通知（步驟 1/3）</b>\n請選擇要追蹤的區域或縣市：",
                notify_region_inline(),
            )
        elif act == "r" and arg in REGIONS:
            rname, _ = REGIONS[arg]
            await _edit_or_reply(
                q.message,
                f"<b>新增定時通知（步驟 1/3）</b>\n{rname} — 請選擇縣市：",
                notify_counties_inline(arg),
            )
        elif act == "c":
            draft = _notify_drafts.setdefault(user_id, {"county": arg, "days": {0, 1, 2, 3, 4}, "awaiting_time": False})
            draft["county"] = arg
            draft["awaiting_time"] = False
            await _edit_or_reply(
                q.message,
                f"<b>新增定時通知（步驟 2/3）</b>\n已選縣市：<b>{html.escape(arg)}</b>\n請勾選每週通知日（目前：{format_days_label(list(draft['days']))}）：",
                notify_days_inline(draft["days"]),
            )
        elif act == "d" and arg.isdigit():
            draft = _notify_drafts.get(user_id)
            if not draft or not draft.get("county"):
                await _edit_or_reply(q.message, _format_notify_list_html(user_id), notify_list_inline(user_id))
                return
            d_idx = int(arg)
            if d_idx in draft["days"]:
                draft["days"].remove(d_idx)
            else:
                draft["days"].add(d_idx)
            await _edit_or_reply(
                q.message,
                f"<b>新增定時通知（步驟 2/3）</b>\n已選縣市：<b>{html.escape(draft['county'])}</b>\n請勾選每週通知日（目前：{format_days_label(list(draft['days']))}）：",
                notify_days_inline(draft["days"]),
            )
        elif act == "preset":
            draft = _notify_drafts.get(user_id)
            if not draft or not draft.get("county"):
                await _edit_or_reply(q.message, _format_notify_list_html(user_id), notify_list_inline(user_id))
                return
            if arg == "wd":
                draft["days"] = {0, 1, 2, 3, 4}
            elif arg == "all":
                draft["days"] = {0, 1, 2, 3, 4, 5, 6}
            elif arg == "we":
                draft["days"] = {5, 6}
            await _edit_or_reply(
                q.message,
                f"<b>新增定時通知（步驟 2/3）</b>\n已選縣市：<b>{html.escape(draft['county'])}</b>\n請勾選每週通知日（目前：{format_days_label(list(draft['days']))}）：",
                notify_days_inline(draft["days"]),
            )
        elif act == "next_time":
            draft = _notify_drafts.get(user_id)
            if not draft or not draft.get("county") or not draft.get("days"):
                await q.message.reply_text("請至少勾選一天再繼續。")
                return
            await _edit_or_reply(
                q.message,
                f"<b>新增定時通知（步驟 3/3）</b>\n縣市：<b>{html.escape(draft['county'])}</b>｜{format_days_label(list(draft['days']))}\n請選擇通知時間（臺灣時間 UTC+8）：",
                notify_time_inline(),
            )
        elif act == "custom_time":
            draft = _notify_drafts.get(user_id)
            if not draft or not draft.get("county"):
                await _edit_or_reply(q.message, _format_notify_list_html(user_id), notify_list_inline(user_id))
                return
            draft["awaiting_time"] = True
            await q.message.reply_text(
                f"請直接輸入 24 小時制時間（臺灣時間），例如 <code>07:15</code> 或 <code>18:30</code>：",
                parse_mode=ParseMode.HTML,
            )
        elif act == "t":
            draft = _notify_drafts.pop(user_id, None)
            if not draft or not draft.get("county"):
                await _edit_or_reply(q.message, _format_notify_list_html(user_id), notify_list_inline(user_id))
                return
            ok, msg_txt, _ = add_schedule(user_id, draft["county"], list(draft["days"]), arg)
            prefix = f"{msg_txt}\n\n"
            await _edit_or_reply(q.message, prefix + _format_notify_list_html(user_id), notify_list_inline(user_id))
        elif act == "tog":
            toggle_schedule(user_id, arg)
            await _edit_or_reply(q.message, _format_notify_list_html(user_id), notify_list_inline(user_id))
        elif act == "del":
            delete_schedule(user_id, arg)
            await _edit_or_reply(q.message, _format_notify_list_html(user_id), notify_list_inline(user_id))
    elif data.startswith("alt:"):
        parts = data.split(":", 2)
        act = parts[1]
        arg = parts[2] if len(parts) > 2 else ""
        if act == "list":
            _alert_drafts.pop(user_id, None)
            await _edit_or_reply(q.message, _format_alert_list_html(user_id), alert_list_inline(user_id))
        elif act == "new_c":
            _alert_drafts[user_id] = {
                "target_type": "county",
                "target": None,
                "awaiting_station": False,
                "awaiting_threshold": False,
            }
            _touch_temp_state("alt", user_id)
            await _edit_or_reply(
                q.message,
                "<b>新增縣市空品預警（步驟 1/2）</b>\n請選擇要監控的區域或縣市：",
                alert_region_inline("county"),
            )
        elif act == "new_s":
            _alert_drafts[user_id] = {
                "target_type": "station",
                "target": None,
                "awaiting_station": False,
                "awaiting_threshold": False,
            }
            _touch_temp_state("alt", user_id)
            await _edit_or_reply(
                q.message,
                "<b>新增測站空品預警（步驟 1/2）</b>\n請選擇區域以挑選測站，或直接輸入測站名稱：",
                alert_region_inline("station"),
            )
        elif act == "type_s":
            _alert_drafts[user_id] = {
                "target_type": "station",
                "target": None,
                "awaiting_station": True,
                "awaiting_threshold": False,
            }
            _touch_temp_state("alt", user_id)
            await q.message.reply_text(
                "請直接輸入測站名稱（例如 <code>西屯</code>、<code>板橋</code>、<code>左營</code>、<code>埔里</code>）：",
                parse_mode=ParseMode.HTML,
            )
        elif act == "r" and arg in REGIONS:
            rname, _ = REGIONS[arg]
            await _edit_or_reply(
                q.message,
                f"<b>新增縣市空品預警（步驟 1/2）</b>\n{rname} — 請選擇縣市：",
                alert_counties_inline(arg, "county"),
            )
        elif act == "sr" and arg in REGIONS:
            rname, _ = REGIONS[arg]
            await _edit_or_reply(
                q.message,
                f"<b>新增測站空品預警（步驟 1/2）</b>\n{rname} — 請先選擇縣市以列出測站：",
                alert_counties_inline(arg, "station"),
            )
        elif act == "sc":
            all_sites = await asyncio.to_thread(fetch_all)
            county_sites = [s for s in all_sites if s.get("county") == arg]
            if not county_sites:
                await _edit_or_reply(
                    q.message,
                    f"暫時無法取得 <b>{html.escape(arg)}</b> 測站清單，請稍後再試或改用輸入測站名稱。",
                    alert_region_inline("station"),
                )
                return
            await _edit_or_reply(
                q.message,
                f"<b>新增測站空品預警（步驟 1/2）</b>\n已選縣市：<b>{html.escape(arg)}</b>，請選擇測站：",
                alert_stations_inline(arg, county_sites),
            )
        elif act == "c":
            _alert_drafts[user_id] = {
                "target_type": "county",
                "target": arg,
                "awaiting_station": False,
                "awaiting_threshold": False,
            }
            _touch_temp_state("alt", user_id)
            await _edit_or_reply(
                q.message,
                f"<b>新增縣市空品預警（步驟 2/2）</b>\n"
                f"監控縣市：<b>{html.escape(arg)}</b>（以縣市內最高測站 AQI 判斷）\n"
                f"請選擇觸發通知的 AQI 門檻，或點選自行輸入任意數值（{MIN_ALERT_THRESHOLD}~{MAX_ALERT_THRESHOLD}）：",
                alert_threshold_inline(),
            )
        elif act == "s":
            prev = _alert_drafts.get(user_id) or {}
            preset_th = prev.get("preset_threshold")
            if isinstance(preset_th, int):
                _alert_drafts.pop(user_id, None)
                _, msg_txt, _ = await asyncio.to_thread(add_alert, user_id, "station", arg, preset_th)
                await _edit_or_reply(
                    q.message,
                    f"{msg_txt}\n\n" + _format_alert_list_html(user_id),
                    alert_list_inline(user_id),
                )
                return
            _alert_drafts[user_id] = {
                "target_type": "station",
                "target": arg,
                "awaiting_station": False,
                "awaiting_threshold": False,
            }
            _touch_temp_state("alt", user_id)
            await _edit_or_reply(
                q.message,
                f"<b>新增測站空品預警（步驟 2/2）</b>\n"
                f"監控測站：<b>{html.escape(arg)}</b>\n"
                f"請選擇觸發通知的 AQI 門檻，或點選自行輸入任意數值（{MIN_ALERT_THRESHOLD}~{MAX_ALERT_THRESHOLD}）：",
                alert_threshold_inline(),
            )
        elif act == "custom_th":
            draft = _alert_drafts.get(user_id)
            if not draft or not draft.get("target"):
                await _edit_or_reply(q.message, _format_alert_list_html(user_id), alert_list_inline(user_id))
                return
            draft["awaiting_threshold"] = True
            _touch_temp_state("alt", user_id)
            kind = "測站" if draft.get("target_type") == "station" else "縣市"
            await q.message.reply_text(
                f"請直接輸入 {kind}「<b>{html.escape(str(draft['target']))}</b>」要觸發通知的 AQI 數值"
                f"（{MIN_ALERT_THRESHOLD}~{MAX_ALERT_THRESHOLD} 整數，例如 <code>80</code>、<code>101</code>、<code>135</code>）：",
                parse_mode=ParseMode.HTML,
            )
        elif act == "th":
            draft = _alert_drafts.pop(user_id, None)
            if not draft or not draft.get("target"):
                await _edit_or_reply(q.message, _format_alert_list_html(user_id), alert_list_inline(user_id))
                return
            val = parse_threshold_int(arg)
            if val is None:
                await _edit_or_reply(q.message, _format_alert_list_html(user_id), alert_list_inline(user_id))
                return
            _, msg_txt, _ = await asyncio.to_thread(
                add_alert, user_id, str(draft.get("target_type", "county")), str(draft["target"]), val
            )
            await _edit_or_reply(
                q.message,
                f"{msg_txt}\n\n" + _format_alert_list_html(user_id),
                alert_list_inline(user_id),
            )
        elif act == "tog":
            await asyncio.to_thread(toggle_alert, user_id, arg)
            await _edit_or_reply(q.message, _format_alert_list_html(user_id), alert_list_inline(user_id))
        elif act == "del":
            await asyncio.to_thread(delete_alert, user_id, arg)
            await _edit_or_reply(q.message, _format_alert_list_html(user_id), alert_list_inline(user_id))
    elif data == "pol_menu":
        await _edit_or_reply(
            q.message,
            "<b>依污染物即時監測（步驟 1/3）</b>\n請選擇要查看的污染物：",
            pollutant_menu_inline(),
        )
    elif data.startswith("pol_loc:"):
        pol_key = data.split(":", 1)[1]
        if pol_key in POLLUTANTS:
            meta = POLLUTANTS[pol_key]
            await _edit_or_reply(
                q.message,
                f"<b>依污染物即時監測（步驟 2/3）</b>\n已選污染物：<b>{meta['name']}</b>\n請選擇區域／縣市，或傳送定位查詢最近測站：",
                pollutant_region_inline(pol_key),
            )
    elif data.startswith("pol_gps:"):
        pol_key = data.split(":", 1)[1]
        if pol_key in POLLUTANTS:
            _pending_pollutant_gps[user_id] = pol_key
            _touch_temp_state("gps", user_id)
            meta = POLLUTANTS[pol_key]
            await q.message.reply_text(
                f"<b>已鎖定污染物：{meta['name']}</b>\n請點選下方「傳送定位找最近測站」按鈕（或透過附件傳送位置），系統將自動找出最近的 3 座測站並顯示該污染物數據。",
                parse_mode=ParseMode.HTML,
                reply_markup=quick_reply_keyboard(),
            )
    elif data.startswith("pol_r:"):
        pol_key, rkey = data.split(":", 1)[1].split("|", 1)
        if pol_key in POLLUTANTS and rkey in REGIONS:
            meta = POLLUTANTS[pol_key]
            rname, _ = REGIONS[rkey]
            await _edit_or_reply(
                q.message,
                f"<b>依污染物即時監測（步驟 2/3）</b>\n已選污染物：<b>{meta['name']}</b>\n{rname} — 請選擇縣市：",
                pollutant_counties_inline(pol_key, rkey),
            )
    elif data.startswith("pol_cmenu:"):
        pol_key, county = data.split(":", 1)[1].split("|", 1)
        if pol_key in POLLUTANTS:
            try:
                county_sites, _ = await asyncio.to_thread(query_with_all, county)
            except requests.RequestException:
                await q.message.reply_text("環境部 API 連線逾時，請稍後再試。")
                return
            if not county_sites:
                await q.message.reply_text("找不到該縣市測站資料。")
                return
            if len(county_sites) == 1:
                await send_pollutant(q.message, user_id, pol_key, station_name=county_sites[0]["sitename"])
                return
            meta = POLLUTANTS[pol_key]
            station_names = [s["sitename"] for s in county_sites]
            await _edit_or_reply(
                q.message,
                f"<b>依污染物即時監測（步驟 3/3）</b>\n已選：<b>{county}</b>｜<b>{meta['name']}</b>\n請選擇單一測站，或查看全縣市測站對比：",
                pollutant_stations_inline(pol_key, county, station_names),
            )
    elif data.startswith("pol_s:"):
        pol_key, station_name = data.split(":", 1)[1].split("|", 1)
        if pol_key in POLLUTANTS:
            await send_pollutant(q.message, user_id, pol_key, station_name=station_name)
    elif data.startswith("pol_c:"):
        pol_key, county = data.split(":", 1)[1].split("|", 1)
        if pol_key in POLLUTANTS:
            await send_pollutant(q.message, user_id, pol_key, county_query=county)
    elif data.startswith("pol_all:") or data.startswith("pol:"):
        pol_key = data.split(":", 1)[1]
        if pol_key in POLLUTANTS:
            await send_pollutant(q.message, user_id, pol_key)
    elif data == "favs":
        await send_favorites(q.message, user_id)
    elif data == "pk_pick1":
        await _edit_or_reply(
            q.message,
            "<b>雙城空品對比（步驟 1/2）</b>\n請選擇第 1 個縣市所在區域，或點選常用組合：",
            pk_step1_inline(),
        )
    elif data.startswith("pk_r1:"):
        rkey = data.split(":", 1)[1]
        rname, _ = REGIONS[rkey]
        await _edit_or_reply(
            q.message,
            f"<b>雙城空品對比（步驟 1/2）</b>\n{rname} — 請選擇第 1 個縣市：",
            pk_region1_inline(rkey),
        )
    elif data.startswith("pk_pick2:"):
        city1 = data.split(":", 1)[1]
        await _edit_or_reply(
            q.message,
            f"<b>雙城空品對比（步驟 2/2）</b>\n已選第 1 個縣市：<b>{city1}</b>\n請選擇要對比的第 2 個縣市：",
            pk_step2_inline(city1),
        )
    elif data.startswith("pk_r2:"):
        city1, rkey = data.split(":", 1)[1].split("|", 1)
        rname, _ = REGIONS[rkey]
        await _edit_or_reply(
            q.message,
            f"<b>雙城空品對比（步驟 2/2）</b>\n已選第 1 個縣市：<b>{city1}</b>\n{rname} — 請選擇第 2 個縣市：",
            pk_region2_inline(city1, rkey),
        )
    elif data.startswith("pk:"):
        a, b = data.split(":", 1)[1].split("|", 1)
        await send_compare(q.message, user_id, a, b)
    elif data.startswith("region:"):
        rkey = data.split(":", 1)[1]
        rname, counties = REGIONS[rkey]
        rows = [
            [InlineKeyboardButton(c, callback_data=f"county:{c}") for c in counties[i:i + 3]]
            for i in range(0, len(counties), 3)
        ]
        rows.append([InlineKeyboardButton("返回主選單", callback_data="menu")])
        await q.message.reply_text(
            f"<b>{rname}</b> — 請選擇縣市：",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )
    elif data.startswith("county:"):
        await send_county_dashboard(q.message, user_id, data.split(":", 1)[1], force=False)
    elif data.startswith("refresh:"):
        await send_county_dashboard(q.message, user_id, data.split(":", 1)[1], force=True)
    elif data.startswith("scene:"):
        county = data.split(":", 1)[1]
        try:
            sites, _ = await asyncio.to_thread(query_with_all, county)
        except requests.RequestException:
            await q.message.reply_text("環境部 API 連線逾時，請稍後再試。")
            return
        if sites:
            _track_query(user_id, county=sites[0]["county"])
            await q.message.reply_text(format_scenario_html(sites) + _stale_banner(), parse_mode=ParseMode.HTML)
    elif data.startswith("detail:"):
        county = data.split(":", 1)[1]
        try:
            sites, _ = await asyncio.to_thread(query_with_all, county)
        except requests.RequestException:
            await q.message.reply_text("環境部 API 連線逾時，請稍後再試。")
            return
        if sites:
            cname = sites[0]["county"]
            _track_query(user_id, county=cname)
            await q.message.reply_text(
                format_detail_html(sites) + _stale_banner() + "\n\n<b>點選下方按鈕查看本縣市各污染物專項圖表：</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=pollutant_menu_inline(county=cname),
            )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    user_id = update.effective_user.id
    if await _check_maintenance(update.message, user_id):
        return

    draft = _notify_drafts.get(user_id)
    if draft and draft.get("awaiting_time") and draft.get("county"):
        parsed = parse_time_str(text)
        if not parsed:
            await update.message.reply_text(
                "時間格式不正確，請輸入 24 小時制（例：<code>07:15</code> 或 <code>18:30</code>），或點選下方按鈕：",
                parse_mode=ParseMode.HTML,
                reply_markup=notify_time_inline(),
            )
            return
        _notify_drafts.pop(user_id, None)
        ok, msg_txt, _ = add_schedule(user_id, draft["county"], list(draft["days"]), parsed)
        prefix = f"{msg_txt}\n\n"
        await update.message.reply_text(
            prefix + _format_notify_list_html(user_id),
            parse_mode=ParseMode.HTML,
            reply_markup=notify_list_inline(user_id),
        )
        return

    alert_draft = _alert_drafts.get(user_id)
    if alert_draft and alert_draft.get("awaiting_station"):
        all_sites = await asyncio.to_thread(fetch_all)
        exact = sorted({s["sitename"] for s in all_sites if s.get("sitename") == text})
        matches = exact or sorted({s["sitename"] for s in all_sites if s.get("sitename") and text in s["sitename"]})
        if not matches:
            await update.message.reply_text(
                f"找不到名稱包含「<b>{html.escape(text)}</b>」的測站，請重新輸入測站名（例：<code>西屯</code>、<code>板橋</code>）或改用選單：",
                parse_mode=ParseMode.HTML,
                reply_markup=alert_region_inline("station"),
            )
            return
        if len(matches) == 1:
            sname = matches[0]
            alert_draft["target_type"] = "station"
            alert_draft["target"] = sname
            alert_draft["awaiting_station"] = False
            _touch_temp_state("alt", user_id)
            await update.message.reply_text(
                f"<b>新增測站空品預警（步驟 2/2）</b>\n"
                f"監控測站：<b>{html.escape(sname)}</b>\n"
                f"請選擇觸發通知的 AQI 門檻，或點選自行輸入任意數值（{MIN_ALERT_THRESHOLD}~{MAX_ALERT_THRESHOLD}）：",
                parse_mode=ParseMode.HTML,
                reply_markup=alert_threshold_inline(),
            )
            return
        alert_draft["awaiting_station"] = False
        rows = [
            [InlineKeyboardButton(name, callback_data=f"alt:s:{name}") for name in matches[i:i + 3]]
            for i in range(0, min(len(matches), 12), 3)
        ]
        rows.append([InlineKeyboardButton("重新輸入測站名稱", callback_data="alt:type_s")])
        await update.message.reply_text(
            f"找到多個符合「<b>{html.escape(text)}</b>」的測站，請點選其中一座：",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return

    if alert_draft and alert_draft.get("awaiting_threshold") and alert_draft.get("target"):
        parsed_th = parse_threshold_int(text)
        if parsed_th is None:
            await update.message.reply_text(
                f"數值格式不正確，請輸入 {MIN_ALERT_THRESHOLD}~{MAX_ALERT_THRESHOLD} 的整數（例：<code>85</code>、<code>101</code>），或點選下方預設按鈕：",
                parse_mode=ParseMode.HTML,
                reply_markup=alert_threshold_inline(),
            )
            return
        _alert_drafts.pop(user_id, None)
        _, msg_txt, _ = await asyncio.to_thread(
            add_alert,
            user_id,
            str(alert_draft.get("target_type", "county")),
            str(alert_draft["target"]),
            parsed_th,
        )
        await update.message.reply_text(
            f"{msg_txt}\n\n" + _format_alert_list_html(user_id),
            parse_mode=ParseMode.HTML,
            reply_markup=alert_list_inline(user_id),
        )
        return

    if user_id in _ai_chat_users:
        await _reply_ai(update.message, user_id, text, ai_chat_inline())
        return

    if "紅黑榜" in text:
        await send_rank(update.message, user_id)
        return
    if "我的關注" in text:
        await send_favorites(update.message, user_id)
        return
    if "總覽" in text:
        await send_overview(update.message, user_id)
        return
    if "污染物" in text:
        await update.message.reply_text(
            "<b>依污染物即時監測（步驟 1/3）</b>\n請選擇要查看的污染物：",
            parse_mode=ParseMode.HTML,
            reply_markup=pollutant_menu_inline(),
        )
        return

    pol_key = normalize_pollutant(text)
    if pol_key:
        meta = POLLUTANTS[pol_key]
        await update.message.reply_text(
            f"<b>依污染物即時監測（步驟 2/3）</b>\n已選污染物：<b>{meta['name']}</b>\n請選擇查詢區域或縣市：",
            parse_mode=ParseMode.HTML,
            reply_markup=pollutant_region_inline(pol_key),
        )
        return

    m = re.match(r"^(\S+)\s*(?:vs\.?|VS\.?|比|對比)\s*(\S+)$", text)
    if m:
        await send_compare(update.message, user_id, m.group(1), m.group(2))
        return

    await send_county_dashboard(update.message, user_id, text)


async def _schedule_loop(app: Application):
    while True:
        try:
            due = await asyncio.to_thread(pop_due_schedules)
            if due:
                all_sites = await asyncio.to_thread(fetch_all)
                for uid, sched in due:
                    county = sched["county"]
                    sites = [s for s in all_sites if s["county"] == county]
                    if not sites:
                        continue
                    header = f"<b>定時空品提醒（{format_days_label(sched['days'])} {sched['time']}）</b>\n\n"
                    body = format_county_html(sites, all_sites)
                    try:
                        await app.bot.send_message(
                            chat_id=uid,
                            text=header + body,
                            parse_mode=ParseMode.HTML,
                            reply_markup=InlineKeyboardMarkup([
                                [
                                    InlineKeyboardButton(f"查看 {county} 完整圖表", callback_data=f"county:{county}"),
                                    InlineKeyboardButton("管理通知", callback_data="ntf:list"),
                                ]
                            ]),
                        )
                    except Forbidden:
                        disabled_n = await asyncio.to_thread(disable_user_schedules, uid)
                        disabled_a = await asyncio.to_thread(disable_user_alerts, uid)
                        logger.info("使用者 %s 已封鎖機器人，已自動停用 %d 組排程與 %d 組預警。", uid, disabled_n, disabled_a)
                    except Exception as exc:
                        logger.warning("推播定時通知給 %s 失敗：%s", uid, exc)
                    await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("定時通知排程檢查例外：%s", exc)
        await asyncio.sleep(20)


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _check_maintenance(update.message, update.effective_user.id):
        return
    raw_cmd = (update.message.text or "").strip().split()[0]
    await update.message.reply_text(
        f"<b>無法辨識的指令：</b><code>{html.escape(raw_cmd)}</code>\n"
        f"請輸入 /help 查看可用指令，或直接點下方選單查詢空氣品質：",
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu_inline(),
    )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    global _conflict_streak, _network_error_streak
    err = context.error
    if isinstance(err, Conflict):
        _conflict_streak += 1
        logger.warning("偵測到 Telegram Polling 衝突（連續第 %d 次）：%s", _conflict_streak, err)
        if _conflict_streak >= 6:
            logger.error("連續 Polling 衝突達上限，主動結束行程讓雲端平台自動重啟恢復。")
            os._exit(1)
        return

    _conflict_streak = 0

    if isinstance(err, Forbidden):
        logger.info("使用者已封鎖機器人或無發送權限：%s", err)
        return

    if isinstance(err, BadRequest):
        low = str(err).lower()
        if any(k in low for k in ("query is too old", "message is not modified", "message to edit not found")):
            logger.debug("略過可忽略的 Telegram 介面狀態錯誤：%s", err)
            return

    if isinstance(err, RetryAfter):
        logger.warning("觸發 Telegram 頻率限制，建議等待 %s 秒後重試", getattr(err, "retry_after", "?"))
        return

    if isinstance(err, (TimedOut, NetworkError)):
        _network_error_streak += 1
        logger.warning("Telegram 網路逾時／連線波動（連續第 %d 次）：%s", _network_error_streak, err)
        if _network_error_streak >= 5 and _get_webhook_url():
            _network_error_streak = 0
            _spawn_bg(_heal_webhook_if_needed(_bot_app, force=True))
        if isinstance(update, Update) and update.effective_message:
            try:
                await update.effective_message.reply_text("網路連線不穩或回應逾時，請稍後再試一次。")
            except Exception:
                pass
        return

    _network_error_streak = 0
    logger.error("處理訊息時發生例外：%s", err, exc_info=err)
    heal_note = "已攔截例外並回覆使用者重試提示"
    if isinstance(err, (json.JSONDecodeError, OSError)):
        storage_res = await asyncio.to_thread(heal_local_storage, get_data_dir())
        if storage_res.get("repaired"):
            reset_stats_cache()
            reset_scheduler_cache()
            heal_note = f"已觸發本機資料自癒：{storage_res.get('action')}"
    report_issue(
        f"err:{type(err).__name__}",
        f"未預期例外：{type(err).__name__}",
        str(err) or repr(err),
        heal_note,
    )
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text("系統暫時忙碌或發生異常，已自動觸發診斷，請稍後再試一次。")
        except Exception:
            pass


async def _check_and_dispatch_threshold_alerts(app: Application | None = None) -> int:
    target_app = app or _bot_app
    if target_app is None or get_total_alert_count() <= 0:
        return 0
    all_sites = await asyncio.to_thread(fetch_all)
    if not all_sites:
        return 0
    triggered = await asyncio.to_thread(evaluate_threshold_alerts, all_sites)
    sent = 0
    for uid, alert, cur_aqi, matched_sites in triggered:
        msg_html = _format_threshold_alert_push_html(alert, cur_aqi, matched_sites)
        county_for_btn = (
            str(alert["target"])
            if alert.get("target_type") == "county"
            else str(matched_sites[0].get("county", ""))
        )
        btn_row = []
        if county_for_btn:
            btn_row.append(InlineKeyboardButton(f"查看 {county_for_btn} 圖表", callback_data=f"county:{county_for_btn}"))
        btn_row.append(InlineKeyboardButton("管理預警", callback_data="alt:list"))
        markup = InlineKeyboardMarkup([btn_row])
        try:
            await target_app.bot.send_message(
                chat_id=uid,
                text=msg_html,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
            sent += 1
        except RetryAfter as exc:
            wait_s = min(float(getattr(exc, "retry_after", 1.0)) + 0.5, 30.0)
            await asyncio.sleep(wait_s)
            try:
                await target_app.bot.send_message(
                    chat_id=uid,
                    text=msg_html,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
                sent += 1
            except Exception as exc2:
                logger.warning("重試推播空品預警給 %s 失敗：%s", uid, exc2)
        except Forbidden:
            await asyncio.to_thread(disable_user_alerts, uid)
            await asyncio.to_thread(disable_user_schedules, uid)
            logger.info("使用者 %s 已封鎖機器人，已自動停用其空品預警與定時排程。", uid)
        except Exception as exc:
            logger.warning("推播空品預警給 %s 失敗：%s", uid, exc)
        await asyncio.sleep(0.05)
    return sent


async def _health_monitor_loop(app: Application | None = None):
    await asyncio.sleep(120)
    while True:
        try:
            report = await _run_system_self_heal(app or _bot_app, force=False)
            failed_items = [(name, r) for name, r in report["checks"] if not r.get("ok")]
            repaired_items = [(name, r) for name, r in report["checks"] if r.get("ok") and r.get("repaired")]
            if failed_items:
                summary = "；".join(f"{name}: {r.get('detail')}" for name, r in failed_items)
                actions = "；".join(str(r.get("action") or "") for _, r in failed_items if r.get("action"))
                cat = "llm_auth" if any(r.get("auth_error") for _, r in failed_items) else "system_health"
                report_issue(
                    cat,
                    f"全系統巡檢發現 {len(failed_items)} 項異常",
                    summary,
                    actions or "請使用 /heal 或 /health 查看詳情",
                )
            elif repaired_items:
                summary = "；".join(f"{name}: {r.get('detail')}" for name, r in repaired_items)
                actions = "；".join(str(r.get("action") or "") for _, r in repaired_items if r.get("action"))
                report_issue(
                    "system_repaired",
                    f"全系統已自動完成 {len(repaired_items)} 項自我修復",
                    summary,
                    actions,
                )
            await _check_and_dispatch_threshold_alerts(app or _bot_app)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("背景巡檢例外：%s", exc)
        await asyncio.sleep(1800)


async def _log_digest_loop():
    while True:
        hours = get_digest_interval_hours()
        if hours <= 0:
            await asyncio.sleep(3600)
            continue
        await asyncio.sleep(hours * 3600)
        try:
            if is_email_alert_enabled():
                ok, detail, _ = await asyncio.to_thread(send_log_digest, _build_digest_status())
                if not ok:
                    logger.warning("定期日誌匯總寄送失敗：%s", detail)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("定期日誌匯總例外：%s", exc)


async def post_init(app: Application):
    global _bot_ready, _conflict_streak, _scheduler_task, _monitor_task, _digest_task
    _bot_ready = True
    _conflict_streak = 0
    _ai_chat_users.update(get_ai_chat_users())
    if _scheduler_task is None or _scheduler_task.done():
        _scheduler_task = asyncio.create_task(_schedule_loop(app))
    if _monitor_task is None or _monitor_task.done():
        _monitor_task = asyncio.create_task(_health_monitor_loop(app))
    if _digest_task is None or _digest_task.done():
        _digest_task = asyncio.create_task(_log_digest_loop())
    await app.bot.set_my_commands([
        BotCommand("start", "開啟互動主選單與功能介紹"),
        BotCommand("pollutant", "依指定污染物查詢（PM2.5/PM10/O3/NO2/SO2/CO）"),
        BotCommand("notify", "設定每週固定時間自動推播空品通知"),
        BotCommand("alert", "設定縣市或測站 AQI 超標主動預警（可自訂數值）"),
        BotCommand("ask", "向開源 AI 大模型提問（結合即時空品）"),
        BotCommand("chat", "開啟或退出 AI 連續對話模式"),
        BotCommand("overview", "全臺 22 縣市平均 AQI 總覽圖"),
        BotCommand("rank", "全臺即時空氣品質紅黑榜 Top 5"),
        BotCommand("compare", "雙城空品 PK（支援互動選單）"),
        BotCommand("fav", "我的關注縣市即時總覽"),
        BotCommand("guide", "空品 6 級標準與污染物小百科"),
        BotCommand("privacy", "隱私權與資料安全說明"),
        BotCommand("help", "查看指令與進階玩法"),
    ])


def _is_polling_healthy() -> bool:
    if not _bot_ready:
        return True
    if _bot_app is None or _bot_app.updater is None:
        return False
    return bool(_bot_app.updater.running)


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if _is_polling_healthy():
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"OK - tw-aqi-bot is running")
        else:
            self.send_response(503)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"UNHEALTHY - polling stopped")

    def do_HEAD(self):
        self.send_response(200 if _is_polling_healthy() else 503)
        self.end_headers()

    def log_message(self, format, *args):
        return


def _start_health_server():
    port_str = os.getenv("PORT")
    if not port_str:
        return
    port = int(port_str)
    server = HTTPServer(("0.0.0.0", port), _HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(f"Health check server listening on 0.0.0.0:{port}")


def _get_webhook_url() -> str | None:
    raw = (os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if raw.startswith("https://"):
        return raw
    return None


def _build_application(use_webhook: bool) -> Application:
    builder = (
        Application.builder()
        .token(TOKEN)
        .concurrent_updates(True)
        .connect_timeout(15)
        .read_timeout(20)
        .write_timeout(20)
        .post_init(post_init)
    )
    if use_webhook:
        builder = builder.updater(None)
    app = builder.build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("guide", guide_cmd))
    app.add_handler(CommandHandler("notify", notify_cmd))
    app.add_handler(CommandHandler("alert", alert_cmd))
    app.add_handler(CommandHandler("ask", ask_cmd))
    app.add_handler(CommandHandler("chat", chat_cmd))
    app.add_handler(CommandHandler("privacy", privacy_cmd))
    app.add_handler(CommandHandler("rank", rank_cmd))
    app.add_handler(CommandHandler("overview", overview_cmd))
    app.add_handler(CommandHandler("fav", fav_cmd))
    app.add_handler(CommandHandler("compare", compare_cmd))
    app.add_handler(CommandHandler("pollutant", pollutant_cmd))
    app.add_handler(CommandHandler("myid", myid_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("trend", trend_cmd))
    app.add_handler(CommandHandler("health", health_cmd))
    app.add_handler(CommandHandler("refresh_cache", refresh_cache_cmd))
    app.add_handler(CommandHandler("ping_api", ping_api_cmd))
    app.add_handler(CommandHandler("export_stats", export_stats_cmd))
    app.add_handler(CommandHandler("broadcast", broadcast_cmd))
    app.add_handler(CommandHandler("maintenance", maintenance_cmd))
    app.add_handler(CommandHandler("reset_stats", reset_stats_cmd))
    app.add_handler(CommandHandler("test_alert", test_alert_cmd))
    app.add_handler(CommandHandler("send_logs", send_logs_cmd))
    app.add_handler(CommandHandler("heal", heal_cmd))
    app.add_handler(CommandHandler("repair_llm", repair_llm_cmd))
    app.add_handler(CommandHandler("restart", restart_cmd))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.LOCATION, handle_location))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.COMMAND, unknown_command))
    app.add_error_handler(error_handler)
    return app


async def _run_webhook(app: Application, base_url: str, port: int) -> None:
    global _scheduler_task
    import tornado.web

    secret = hashlib.sha256(TOKEN.encode("utf-8")).hexdigest()[:32]
    webhook_endpoint = f"{base_url}/webhook"

    class _HealthCheckHandler(tornado.web.RequestHandler):
        def get(self):
            self.set_header("Content-Type", "text/plain; charset=utf-8")
            self.write("OK - tw-aqi-bot is running (webhook)")

        def head(self):
            self.set_status(200)
            self.finish()

    class _TelegramWebhookHandler(tornado.web.RequestHandler):
        async def post(self):
            provided_secret = self.request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if not hmac.compare_digest(provided_secret, secret):
                self.set_status(403)
                self.finish("Forbidden")
                return
            try:
                payload = json.loads(self.request.body.decode("utf-8"))
                update = Update.de_json(payload, app.bot)
                if update is not None:
                    await app.update_queue.put(update)
            except Exception as exc:
                logger.error("解析 Telegram Webhook 更新失敗：%s", exc)
            self.set_status(200)
            self.finish("OK")

    web_app = tornado.web.Application([
        (r"/", _HealthCheckHandler),
        (r"/health", _HealthCheckHandler),
        (r"/webhook", _TelegramWebhookHandler),
    ])
    http_server = web_app.listen(port, address="0.0.0.0")
    print(f"Webhook server listening on 0.0.0.0:{port} -> {webhook_endpoint}")

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    async with app:
        await app.start()
        try:
            await post_init(app)
            print("定時通知排程引擎與指令選單已啟動。")
        except Exception as exc:
            logger.warning("執行 post_init 發生例外：%s", exc)
            if _scheduler_task is None or _scheduler_task.done():
                _scheduler_task = asyncio.create_task(_schedule_loop(app))
        for attempt in range(1, 6):
            try:
                await app.bot.set_webhook(
                    url=webhook_endpoint,
                    secret_token=secret,
                    drop_pending_updates=False,
                    allowed_updates=Update.ALL_TYPES,
                )
                print(f"Telegram Webhook 註冊成功：{webhook_endpoint}")
                break
            except Exception as exc:
                logger.warning("註冊 Webhook 第 %d 次失敗：%s", attempt, exc)
                if attempt == 5:
                    raise
                await asyncio.sleep(3)

        await stop_event.wait()
        if _scheduler_task is not None and not _scheduler_task.done():
            _scheduler_task.cancel()
        if _monitor_task is not None and not _monitor_task.done():
            _monitor_task.cancel()
        if _digest_task is not None and not _digest_task.done():
            _digest_task.cancel()
        await asyncio.to_thread(flush_now)
        await app.stop()
    http_server.stop()


def main():
    global _bot_app
    if not TOKEN:
        raise RuntimeError("找不到 TELEGRAM_TOKEN，請檢查 .env 檔")

    pull_all_from_gist(get_data_dir())

    webhook_url = _get_webhook_url()
    if webhook_url:
        port = int(os.getenv("PORT", "10000"))
        app = _build_application(use_webhook=True)
        _bot_app = app
        print(f"空品機器人啟動中（Webhook：{webhook_url}）…")
        asyncio.run(_run_webhook(app, webhook_url, port))
        return

    _start_health_server()
    app = _build_application(use_webhook=False)
    _bot_app = app
    print("空品機器人啟動中（Polling）...")
    app.run_polling(
        drop_pending_updates=True,
        bootstrap_retries=-1,
        allowed_updates=Update.ALL_TYPES,
    )


if __name__ == "__main__":
    main()
