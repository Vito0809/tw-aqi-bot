import asyncio
import hashlib
import hmac
import html
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import os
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

from admin import (
    build_digest_status as _build_digest_status,
    check_maintenance as _check_maintenance,
    configure_admin_runtime,
    get_maintenance_msg,
    handle_admin_callback,
    heal_webhook_if_needed as _heal_webhook_if_needed,
    is_maintenance_enabled,
    register_admin_handlers,
    run_system_self_heal as _run_system_self_heal,
)
from ai_chat import ask_llm, clear_history, is_llm_enabled
from aqi_api import (
    POLLUTANTS,
    REGIONS,
    aqi_level_info,
    fetch_all,
    find_nearest_stations,
    format_compare_html,
    format_compare_html_v2,
    format_county_html,
    format_county_html_v2,
    format_detail_html,
    format_detail_html_v2,
    format_favorites_html,
    format_favorites_html_v2,
    format_nearest_html,
    format_nearest_html_v2,
    format_overview_html,
    format_overview_html_v2,
    format_pollutant_html,
    format_pollutant_html_v2,
    format_rank_html,
    format_rank_html_v2,
    format_scenario_html,
    format_scenario_html_v2,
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
)
from cloud_sync import flush_now, heal_local_storage, is_cloud_sync_enabled, pull_all_from_gist
from keyboards import (
    ai_chat_inline,
    ai_chat_inline_v2,
    alert_counties_inline,
    alert_counties_inline_v2,
    alert_list_inline,
    alert_list_inline_v2,
    alert_region_inline,
    alert_region_inline_v2,
    alert_stations_inline,
    alert_stations_inline_v2,
    alert_threshold_inline,
    alert_threshold_inline_v2,
    county_action_buttons,
    county_action_buttons_v2,
    guide_tabs_inline,
    guide_tabs_inline_v2,
    home_counties_inline,
    home_region_inline,
    main_menu_inline,
    main_menu_inline_v2,
    notify_counties_inline,
    notify_counties_inline_v2,
    notify_days_inline,
    notify_days_inline_v2,
    notify_list_inline,
    notify_list_inline_v2,
    notify_region_inline,
    notify_region_inline_v2,
    notify_time_inline,
    notify_time_inline_v2,
    pk_region1_inline,
    pk_region1_inline_v2,
    pk_region2_inline,
    pk_region2_inline_v2,
    pk_step1_inline,
    pk_step1_inline_v2,
    pk_step2_inline,
    pk_step2_inline_v2,
    pollutant_counties_inline,
    pollutant_counties_inline_v2,
    pollutant_menu_inline,
    pollutant_menu_inline_v2,
    pollutant_region_inline,
    pollutant_region_inline_v2,
    pollutant_stations_inline,
    pollutant_stations_inline_v2,
    quick_reply_keyboard,
    quick_reply_keyboard_v2,
)
from monitor import (
    get_digest_interval_hours,
    install_log_buffer,
    is_email_alert_enabled,
    report_issue,
    send_log_digest,
)
from scheduler import (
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
    get_data_dir,
    is_admin,
    record_query,
    reset_cache as reset_stats_cache,
)
from storage import (
    get_ai_chat_users,
    get_favorites,
    get_home_county,
    get_last_county,
    set_ai_chat_mode,
    set_home_county,
    set_last_county,
    toggle_favorite,
)

load_dotenv()
TOKEN = os.getenv("TELEGRAM_TOKEN_V2") or os.getenv("TELEGRAM_TOKEN")

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
install_log_buffer()
logger = logging.getLogger(__name__)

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


def _track_query(user_id: int | None, county: str | None = None, counties: list[str] | None = None) -> None:
    if user_id is None:
        return
    try:
        _spawn_bg(asyncio.to_thread(record_query, user_id, county, counties))
    except RuntimeError:
        record_query(user_id, county=county, counties=counties)


def _stale_banner() -> str:
    return "\n<i>[快取模式] 環境部即時連線逾時，目前顯示最近暫存資料</i>" if is_using_stale_cache() else ""


# NEW INTERFACE (v2) flag. Legacy builders/formatters in keyboards.py and
# aqi_api.py are kept intact and will be removed in a separate follow-up only
# after the new interface is confirmed.
USE_NEW_UI = True


def _crumb(title: str, step: int, total: int, trail: str) -> str:
    return f"<b>{title}（步驟 {step}/{total}）</b>\n<i>{trail}</i>\n"


def _expired_button_notice() -> str:
    return "⏰ 這個按鈕已過期，請重新操作："


def _format_notify_list_html(user_id: int) -> str:
    items = get_user_schedules(user_id)
    if not items:
        return (
            "<b>🔔 每週定時空品通知</b>\n"
            "<i>目前沒有資料 — 點選下方「新增定時通知」開始設定。</i>\n"
            "<blockquote>設定縣市、每週通知日與時間（臺灣時間 UTC+8），屆時系統將自動推播即時空品資訊。</blockquote>"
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


def _format_alert_list_html(user_id: int) -> str:
    items = get_user_alerts(user_id)
    if not items:
        return (
            "<b>⚠️ 空品惡化主動預警（自訂 AQI 閾值）</b>\n"
            "<i>目前沒有資料 — 點選下方「新增縣市預警」或「新增測站預警」開始設定。</i>\n"
            "<blockquote>可自由選擇「縣市」或「單一測站」，並自訂觸發門檻（例：AQI >= 101 橘警或任意 1~500 數值）。\n"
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
        "外出建議配戴口罩並減少戶外劇烈活動。\n"
        "<i>AQI 分級：🟢 良好　🟡 普通　🟠 敏感族群　🔴 不健康　🟣 非常不健康　🟤 危害</i>"
    )


def _format_guide_html(tab: str) -> str:
    _tab_names = {"aqi": "AQI 6 級標準", "pollutants": "6 大污染物", "tips": "防護與口罩"}
    _crumb_line = f"<i>主選單 › 空品小百科 › {_tab_names.get(tab, 'AQI 6 級標準')}</i>\n"
    _legend = "\n<i>AQI 分級：🟢 良好　🟡 普通　🟠 敏感族群　🔴 不健康　🟣 非常不健康　🟤 危害</i>"
    if tab == "pollutants":
        lines = [
            f"• <b>{m['name']}</b>（<code>{m['unit']}</code>）\n  {m['desc']}"
            for m in POLLUTANTS.values()
        ]
        return (
            _crumb_line
            + "<b>6 大空氣污染物說明</b>\n"
            + "<blockquote>" + "\n".join(lines) + "</blockquote>"
            + _legend
        )
    if tab == "tips":
        return (
            _crumb_line
            + "<b>空品防護與生活建議</b>\n"
            "<blockquote>"
            "• <b>何時戴口罩</b>：AQI 超過 100 或 PM2.5 超過 35 μg/m³ 時，建議外出配戴貼合臉部的醫療口罩或 N95 口罩。\n"
            "• <b>臭氧（O₃）特別提醒</b>：晴朗高溫的下午 13:00–17:00 臭氧最容易升高，且一般口罩無法過濾氣態臭氧，建議避開午後劇烈戶外運動。\n"
            "• <b>開窗與清淨機</b>：AQI ≤ 50 且有微風時適合開窗換氣；AQI > 100 建議關閉迎風面門窗並開啟空氣清淨機。\n"
            "• <b>陽台曬衣</b>：PM10 揚塵或 PM2.5 偏高時，室外衣物容易沾附微粒，建議改放室內除濕晾乾。"
            "</blockquote>"
            + _legend
        )
    return (
        _crumb_line
        + "<b>環境部官方 AQI 6 級標準</b>\n"
        "<blockquote>"
        "🟢 <b>0–50 良好</b>：空氣品質令人滿意，幾乎無污染風險，適合所有戶外活動。\n"
        "🟡 <b>51–100 普通</b>：一般民眾可正常活動；極敏感族群建議留意身體狀況。\n"
        "🟠 <b>101–150 對敏感族群不健康</b>：兒童、長輩、過敏或心肺患者應減少長時間劇烈戶外活動，外出建議戴口罩。\n"
        "🔴 <b>151–200 對所有族群不健康</b>：一般大眾也可能感到不適，建議減少外出、配戴密合口罩並關窗。\n"
        "🟣 <b>201–300 非常不健康</b>：健康警報，建議停止戶外運動並待在室內開清淨機。\n"
        "🟤 <b>301–500 危害</b>：緊急狀況，全體民眾應避免外出。"
        "</blockquote>"
        + _legend
    )


async def _edit_or_reply(msg, text: str, reply_markup: InlineKeyboardMarkup):
    try:
        if msg.text:
            await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
            return
    except BadRequest as exc:
        low = str(exc).lower()
        if "query is too old" in low:
            await msg.reply_text(_expired_button_notice(), reply_markup=reply_markup)
            return
        if "message is not modified" in low:
            return
    except Exception:
        pass
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)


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
            reply_markup=main_menu_inline_v2(user_id),
        )
        return

    county_name = sites[0]["county"]
    _track_query(user_id, county=county_name)
    if user_id is not None:
        try:
            await asyncio.to_thread(set_last_county, user_id, county_name)
        except RuntimeError:
            set_last_county(user_id, county_name)
    caption = format_county_html_v2(sites, all_sites)
    buf = await asyncio.to_thread(make_comparison_chart, sites, all_sites)
    buttons = county_action_buttons_v2(county_name, user_id)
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
    caption = format_compare_html_v2(sites_a, sites_b)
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
                InlineKeyboardButton("🏠 主選單", callback_data="menu"),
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
        format_rank_html_v2(all_sites),
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton("全臺 22 縣市總覽", callback_data="overview"),
                InlineKeyboardButton("重新整理", callback_data="rank"),
            ],
            [InlineKeyboardButton("🏠 主選單", callback_data="menu")],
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
        format_overview_html_v2(all_sites),
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton("紅黑榜 Top 5", callback_data="rank"),
                InlineKeyboardButton("重新整理", callback_data="overview"),
            ],
            [InlineKeyboardButton("🏠 主選單", callback_data="menu")],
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
                await target_msg.reply_text("找不到該測站，請重新選擇。", reply_markup=pollutant_region_inline_v2(pol_key))
                return
            county_sites = None
            county_name = station["county"]
            _track_query(user_id, county=county_name)
        elif county_query:
            county_sites, all_sites = await asyncio.to_thread(query_with_all, county_query)
            if not county_sites:
                await target_msg.reply_text("找不到該縣市，請重新選擇。", reply_markup=pollutant_region_inline_v2(pol_key))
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
    caption = format_pollutant_html_v2(pol_key, all_sites, county_sites, station)
    await _reply_photo_safe(
        target_msg,
        buf,
        caption,
        reply_markup=pollutant_menu_inline_v2(county=county_name, station_name=station_name, active_key=pol_key),
    )


async def send_favorites(target_msg, user_id: int):
    favs = await asyncio.to_thread(get_favorites, user_id)
    if not favs:
        await target_msg.reply_text(
            "<b>尚未加入任何關注縣市</b>\n"
            "先查詢一個縣市，再點選卡片下方的「加入關注」，之後就能一鍵總覽。",
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_inline_v2(user_id),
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
    rows.append([InlineKeyboardButton("🏠 主選單", callback_data="menu")])
    await target_msg.reply_text(
        format_favorites_html_v2(favs, all_sites) + _stale_banner(),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if USE_NEW_UI:
        home = await asyncio.to_thread(get_home_county, user_id)
        if home is None:
            welcome = (
                "<b>臺灣即時空氣品質查詢</b>\n"
                "直接輸入縣市或測站名稱（如 <code>台中</code>、<code>埔里</code>），"
                "或傳送定位找附近測站，也能從下方選單操作。\n\n"
                "<i>不紀錄姓名、帳號與對話內容，定位僅即時計算距離（詳見 /privacy）。</i>"
            )
            await update.message.reply_text(welcome, parse_mode=ParseMode.HTML, reply_markup=quick_reply_keyboard_v2(user_id))
            await update.message.reply_text(
                _crumb("設定常用縣市", 1, 2, "主選單 › 設定常用縣市")
                + "第一次使用，先選一個最常查詢的縣市，之後主選單會優先顯示它（也可以先跳過）：",
                parse_mode=ParseMode.HTML,
                reply_markup=home_region_inline(),
            )
            return
        welcome = (
            f"<b>臺灣即時空氣品質查詢</b>\n"
            f"歡迎回來！常用縣市是 <b>{html.escape(home)}</b>，直接點下方快捷鍵或輸入縣市、測站名稱查詢。\n\n"
            "<i>不紀錄姓名、帳號與對話內容，定位僅即時計算距離（詳見 /privacy）。</i>"
        )
        await update.message.reply_text(welcome, parse_mode=ParseMode.HTML, reply_markup=quick_reply_keyboard_v2(user_id))
        await update.message.reply_text("請選擇功能或區域：", reply_markup=main_menu_inline_v2(user_id))
        return
    welcome = (
        "<b>臺灣即時空氣品質查詢</b>\n"
        "直接輸入縣市或測站名稱（如 <code>台中</code>、<code>埔里</code>），"
        "或傳送定位找附近測站，也能從下方選單操作。\n\n"
        "<i>不紀錄姓名、帳號與對話內容，定位僅即時計算距離（詳見 /privacy）。</i>"
    )
    await update.message.reply_text(welcome, parse_mode=ParseMode.HTML, reply_markup=quick_reply_keyboard())
    await update.message.reply_text("請選擇功能或區域：", reply_markup=main_menu_inline())


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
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
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=main_menu_inline_v2(user_id))


async def guide_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _check_maintenance(update.message, update.effective_user.id):
        return
    await update.message.reply_text(
        _format_guide_html("aqi"),
        parse_mode=ParseMode.HTML,
        reply_markup=guide_tabs_inline_v2("aqi"),
    )


async def notify_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if await _check_maintenance(update.message, user_id):
        return
    _notify_drafts.pop(user_id, None)
    await update.message.reply_text(
        _format_notify_list_html(user_id),
        parse_mode=ParseMode.HTML,
        reply_markup=notify_list_inline_v2(user_id),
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
                reply_markup=alert_list_inline_v2(user_id),
            )
            return
        all_sites = await asyncio.to_thread(fetch_all)
        t_type, resolved, candidates = _resolve_alert_target(raw_target, all_sites)
        if t_type and resolved:
            _, msg_txt, _ = await asyncio.to_thread(add_alert, user_id, t_type, resolved, threshold)
            await update.message.reply_text(
                f"{msg_txt}\n\n" + _format_alert_list_html(user_id),
                parse_mode=ParseMode.HTML,
                reply_markup=alert_list_inline_v2(user_id),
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
            reply_markup=alert_list_inline_v2(user_id),
        )
        return
    await update.message.reply_text(
        _format_alert_list_html(user_id),
        parse_mode=ParseMode.HTML,
        reply_markup=alert_list_inline_v2(user_id),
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
                [InlineKeyboardButton("🏠 回主選單", callback_data="menu")],
            ]),
        )
        return
    question = parts[1].strip()
    markup = ai_chat_inline_v2() if user_id in _ai_chat_users else InlineKeyboardMarkup(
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
        await asyncio.to_thread(set_ai_chat_mode, user_id, False)
        await update.message.reply_text(
            "已結束連續對話，現在直接輸入縣市或測站名稱即可查詢空品。",
            reply_markup=main_menu_inline_v2(user_id),
        )
        return
    if not is_llm_enabled():
        await update.message.reply_text("目前尚未設定模型金鑰，暫時無法使用對話功能。")
        return
    _ai_chat_users.add(user_id)
    await asyncio.to_thread(set_ai_chat_mode, user_id, True)
    await update.message.reply_text(
        "已進入連續對話模式，直接打字即可提問（隨時可點下方按鈕結束）：",
        reply_markup=ai_chat_inline_v2(),
    )


async def privacy_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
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
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=main_menu_inline_v2(user_id))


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
            _crumb("雙城空品對比", 1, 2, "主選單 › 雙城對比 › 選第 1 個縣市") + "請選擇第 1 個縣市所在區域，或點選常用組合：",
            parse_mode=ParseMode.HTML,
            reply_markup=pk_step1_inline_v2(),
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
                reply_markup=pk_step1_inline_v2(),
            )
            return
        city1 = sites[0]["county"]
        await update.message.reply_text(
            _crumb("雙城空品對比", 2, 2, "主選單 › 雙城對比 › 選第 2 個縣市") + f"已選第 1 個縣市：<b>{city1}</b>\n請選擇要對比的第 2 個縣市：",
            parse_mode=ParseMode.HTML,
            reply_markup=pk_step2_inline_v2(city1),
        )
        return
    await send_compare(update.message, update.effective_user.id, context.args[0], context.args[1])


async def pollutant_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _check_maintenance(update.message, update.effective_user.id):
        return
    if not context.args:
        await update.message.reply_text(
            _crumb("依污染物即時監測", 1, 3, "主選單 › 污染物查詢 › 選污染物") + "請選擇要查看的污染物：",
            parse_mode=ParseMode.HTML,
            reply_markup=pollutant_menu_inline_v2(),
        )
        return
    pol_key = normalize_pollutant(context.args[0])
    if not pol_key:
        await update.message.reply_text(
            "找不到該污染物，請從下方選擇：",
            reply_markup=pollutant_menu_inline_v2(),
        )
        return
    if len(context.args) >= 2:
        await send_pollutant(update.message, update.effective_user.id, pol_key, county_query=context.args[1])
        return
    meta = POLLUTANTS[pol_key]
    await update.message.reply_text(
        _crumb("依污染物即時監測", 2, 3, "主選單 › 污染物查詢 › 選區域") + f"已選污染物：<b>{meta['name']}</b>\n請選擇查詢區域或縣市：",
        parse_mode=ParseMode.HTML,
        reply_markup=pollutant_region_inline_v2(pol_key),
    )


async def myid_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    await update.message.reply_text(
        f"🆔 你的 Telegram <code>user_id</code>：<code>{user_id}</code>\n"
        f"若要啟用管理員功能，請將此數字填入雲端平台的環境變數 <code>ADMIN_USER_ID</code>。",
        parse_mode=ParseMode.HTML,
    )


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
        caption = format_pollutant_html_v2(pending_pol, all_sites, None, top_station) + dist_note
        near_row = [
            InlineKeyboardButton(
                f"{s['sitename']} ({s['distance_km']}km)",
                callback_data=f"pol_s:{pending_pol}|{s['sitename']}",
            )
            for s in nearest
        ]
        base_kb = pollutant_menu_inline_v2(
            county=top_station["county"],
            station_name=top_station["sitename"],
            active_key=pending_pol,
        )
        merged_kb = InlineKeyboardMarkup([near_row, *base_kb.inline_keyboard])
        await _reply_photo_safe(update.message, buf, caption, reply_markup=merged_kb)
        return

    _track_query(user_id, county=nearest[0]["county"] if nearest else None)
    if nearest and user_id is not None:
        try:
            await asyncio.to_thread(set_last_county, user_id, nearest[0]["county"])
        except RuntimeError:
            set_last_county(user_id, nearest[0]["county"])
    buf = await asyncio.to_thread(make_comparison_chart, nearest, all_sites, "離你最近的 3 座環境部測站空品對比")
    await _reply_photo_safe(
        update.message,
        buf,
        format_nearest_html_v2(nearest),
        reply_markup=county_action_buttons_v2(nearest[0]["county"], user_id),
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user_id = q.from_user.id
    data = q.data

    if data.startswith("admin:"):
        await handle_admin_callback(q, context, user_id)
        return

    if is_maintenance_enabled() and not is_admin(user_id):
        await q.answer(get_maintenance_msg(), show_alert=True)
        return

    if data.startswith("fav:"):
        county = data.split(":", 1)[1]
        added, _ = await asyncio.to_thread(toggle_favorite, user_id, county)
        await q.answer(f"已加入關注：{county}" if added else f"已取消關注：{county}", show_alert=False)
        try:
            await q.edit_message_reply_markup(reply_markup=county_action_buttons_v2(county, user_id))
        except Exception:
            pass
        return

    _loading = (
        "正在取得最新空品…"
        if data in ("rank", "overview")
        or data.startswith(("county:", "refresh:", "pk:", "pol_s:", "pol_c:", "pol_all:"))
        else None
    )
    try:
        await q.answer(_loading) if _loading else await q.answer()
    except BadRequest as exc:
        if "query is too old" in str(exc).lower():
            await q.message.reply_text(_expired_button_notice(), reply_markup=main_menu_inline_v2(user_id))
            return

    if data == "menu":
        await q.message.reply_text("請選擇功能或區域：", reply_markup=main_menu_inline_v2(user_id))
    elif data.startswith("home:"):
        parts = data.split(":", 2)
        act = parts[1]
        arg = parts[2] if len(parts) > 2 else ""
        if act == "new":
            await _edit_or_reply(
                q.message,
                _crumb("設定常用縣市", 1, 2, "主選單 › 設定常用縣市") + "請選擇你最常查詢的區域：",
                home_region_inline(),
            )
        elif act == "r" and arg in REGIONS:
            rname, _ = REGIONS[arg]
            await _edit_or_reply(
                q.message,
                _crumb("設定常用縣市", 1, 2, "主選單 › 設定常用縣市") + f"{rname} — 請選擇縣市：",
                home_counties_inline(arg),
            )
        elif act == "c":
            await asyncio.to_thread(set_home_county, user_id, arg)
            await q.message.reply_text(
                f"已設定常用縣市：<b>{html.escape(arg)}</b>，之後會優先顯示在主選單與快捷鍵盤。",
                parse_mode=ParseMode.HTML,
                reply_markup=main_menu_inline_v2(user_id),
            )
        elif act == "skip":
            await q.message.reply_text(
                "好的，之後隨時可以從主選單設定常用縣市：",
                reply_markup=main_menu_inline_v2(user_id),
            )
    elif data == "rank":
        await send_rank(q.message, user_id)
    elif data == "overview":
        await send_overview(q.message, user_id)
    elif data.startswith("guide:"):
        tab = data.split(":", 1)[1]
        if tab not in ("aqi", "pollutants", "tips"):
            tab = "aqi"
        await _edit_or_reply(q.message, _format_guide_html(tab), guide_tabs_inline_v2(tab))
    elif data.startswith("ai:"):
        act = data.split(":", 1)[1]
        if act == "open":
            if not is_llm_enabled():
                await q.message.reply_text("目前尚未設定模型金鑰，暫時無法使用對話功能。")
                return
            _ai_chat_users.add(user_id)
            await asyncio.to_thread(set_ai_chat_mode, user_id, True)
            await q.message.reply_text(
                "已進入連續對話模式，直接打字即可提問（隨時可點下方按鈕結束）：",
                reply_markup=ai_chat_inline_v2(),
            )
        elif act == "clear":
            clear_history(user_id)
            await q.message.reply_text("已清除這次的對話紀錄。", reply_markup=ai_chat_inline_v2())
        elif act == "exit":
            _ai_chat_users.discard(user_id)
            await asyncio.to_thread(set_ai_chat_mode, user_id, False)
            await q.message.reply_text("已結束連續對話，回到空品查詢。", reply_markup=main_menu_inline_v2(user_id))
    elif data.startswith("ntf:"):
        parts = data.split(":", 2)
        act = parts[1]
        arg = parts[2] if len(parts) > 2 else ""
        if act == "list":
            _notify_drafts.pop(user_id, None)
            await _edit_or_reply(q.message, _format_notify_list_html(user_id), notify_list_inline_v2(user_id))
        elif act == "new":
            _notify_drafts[user_id] = {"county": None, "days": {0, 1, 2, 3, 4}, "awaiting_time": False}
            _touch_temp_state("ntf", user_id)
            await _edit_or_reply(
                q.message,
                _crumb("新增定時通知", 1, 3, "主選單 › 定時通知 › 選縣市") + "請選擇要追蹤的區域或縣市：",
                notify_region_inline_v2(),
            )
        elif act == "r" and arg in REGIONS:
            rname, _ = REGIONS[arg]
            await _edit_or_reply(
                q.message,
                _crumb("新增定時通知", 1, 3, "主選單 › 定時通知 › 選縣市") + f"{rname} — 請選擇縣市：",
                notify_counties_inline_v2(arg),
            )
        elif act == "c":
            draft = _notify_drafts.setdefault(user_id, {"county": arg, "days": {0, 1, 2, 3, 4}, "awaiting_time": False})
            draft["county"] = arg
            draft["awaiting_time"] = False
            await _edit_or_reply(
                q.message,
                _crumb("新增定時通知", 2, 3, "主選單 › 定時通知 › 選星期") + f"已選縣市：<b>{html.escape(arg)}</b>\n請勾選每週通知日（目前：{format_days_label(list(draft['days']))}）：",
                notify_days_inline_v2(draft["days"]),
            )
        elif act == "d" and arg.isdigit():
            draft = _notify_drafts.get(user_id)
            if not draft or not draft.get("county"):
                await _edit_or_reply(q.message, _format_notify_list_html(user_id), notify_list_inline_v2(user_id))
                return
            d_idx = int(arg)
            if d_idx in draft["days"]:
                draft["days"].remove(d_idx)
            else:
                draft["days"].add(d_idx)
            await _edit_or_reply(
                q.message,
                _crumb("新增定時通知", 2, 3, "主選單 › 定時通知 › 選星期") + f"已選縣市：<b>{html.escape(draft['county'])}</b>\n請勾選每週通知日（目前：{format_days_label(list(draft['days']))}）：",
                notify_days_inline_v2(draft["days"]),
            )
        elif act == "preset":
            draft = _notify_drafts.get(user_id)
            if not draft or not draft.get("county"):
                await _edit_or_reply(q.message, _format_notify_list_html(user_id), notify_list_inline_v2(user_id))
                return
            if arg == "wd":
                draft["days"] = {0, 1, 2, 3, 4}
            elif arg == "all":
                draft["days"] = {0, 1, 2, 3, 4, 5, 6}
            elif arg == "we":
                draft["days"] = {5, 6}
            await _edit_or_reply(
                q.message,
                _crumb("新增定時通知", 2, 3, "主選單 › 定時通知 › 選星期") + f"已選縣市：<b>{html.escape(draft['county'])}</b>\n請勾選每週通知日（目前：{format_days_label(list(draft['days']))}）：",
                notify_days_inline_v2(draft["days"]),
            )
        elif act == "next_time":
            draft = _notify_drafts.get(user_id)
            if not draft or not draft.get("county") or not draft.get("days"):
                await q.message.reply_text("請至少勾選一天再繼續。")
                return
            await _edit_or_reply(
                q.message,
                _crumb("新增定時通知", 3, 3, "主選單 › 定時通知 › 選時間") + f"縣市：<b>{html.escape(draft['county'])}</b>｜{format_days_label(list(draft['days']))}\n請選擇通知時間（臺灣時間 UTC+8）：",
                notify_time_inline_v2(),
            )
        elif act == "custom_time":
            draft = _notify_drafts.get(user_id)
            if not draft or not draft.get("county"):
                await _edit_or_reply(q.message, _format_notify_list_html(user_id), notify_list_inline_v2(user_id))
                return
            draft["awaiting_time"] = True
            await q.message.reply_text(
                f"請直接輸入 24 小時制時間（臺灣時間），例如 <code>07:15</code> 或 <code>18:30</code>：",
                parse_mode=ParseMode.HTML,
            )
        elif act == "t":
            draft = _notify_drafts.pop(user_id, None)
            if not draft or not draft.get("county"):
                await _edit_or_reply(q.message, _format_notify_list_html(user_id), notify_list_inline_v2(user_id))
                return
            ok, msg_txt, _ = await asyncio.to_thread(add_schedule, user_id, draft["county"], list(draft["days"]), arg)
            prefix = f"{msg_txt}\n\n"
            await _edit_or_reply(q.message, prefix + _format_notify_list_html(user_id), notify_list_inline_v2(user_id))
        elif act == "tog":
            await asyncio.to_thread(toggle_schedule, user_id, arg)
            await _edit_or_reply(q.message, _format_notify_list_html(user_id), notify_list_inline_v2(user_id))
        elif act == "del":
            await asyncio.to_thread(delete_schedule, user_id, arg)
            await _edit_or_reply(q.message, _format_notify_list_html(user_id), notify_list_inline_v2(user_id))
    elif data.startswith("alt:"):
        parts = data.split(":", 2)
        act = parts[1]
        arg = parts[2] if len(parts) > 2 else ""
        if act == "list":
            _alert_drafts.pop(user_id, None)
            await _edit_or_reply(q.message, _format_alert_list_html(user_id), alert_list_inline_v2(user_id))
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
                _crumb("新增縣市空品預警", 1, 2, "主選單 › 空品預警 › 選縣市") + "請選擇要監控的區域或縣市：",
                alert_region_inline_v2("county"),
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
                _crumb("新增測站空品預警", 1, 2, "主選單 › 空品預警 › 選測站") + "請選擇區域以挑選測站，或直接輸入測站名稱：",
                alert_region_inline_v2("station"),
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
                _crumb("新增縣市空品預警", 1, 2, "主選單 › 空品預警 › 選縣市") + f"{rname} — 請選擇縣市：",
                alert_counties_inline_v2(arg, "county"),
            )
        elif act == "sr" and arg in REGIONS:
            rname, _ = REGIONS[arg]
            await _edit_or_reply(
                q.message,
                _crumb("新增測站空品預警", 1, 2, "主選單 › 空品預警 › 選測站") + f"{rname} — 請先選擇縣市以列出測站：",
                alert_counties_inline_v2(arg, "station"),
            )
        elif act == "sc":
            all_sites = await asyncio.to_thread(fetch_all)
            county_sites = [s for s in all_sites if s.get("county") == arg]
            if not county_sites:
                await _edit_or_reply(
                    q.message,
                    f"暫時無法取得 <b>{html.escape(arg)}</b> 測站清單，請稍後再試或改用輸入測站名稱。",
                    alert_region_inline_v2("station"),
                )
                return
            await _edit_or_reply(
                q.message,
                _crumb("新增測站空品預警", 1, 2, "主選單 › 空品預警 › 選測站") + f"已選縣市：<b>{html.escape(arg)}</b>，請選擇測站：",
                alert_stations_inline_v2(arg, county_sites),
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
                _crumb("新增縣市空品預警", 2, 2, "主選單 › 空品預警 › 選門檻")
                + f"監控縣市：<b>{html.escape(arg)}</b>（以縣市內最高測站 AQI 判斷）\n"
                f"請選擇觸發通知的 AQI 門檻，或點選自行輸入任意數值（{MIN_ALERT_THRESHOLD}~{MAX_ALERT_THRESHOLD}）：",
                alert_threshold_inline_v2(),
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
                    alert_list_inline_v2(user_id),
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
                _crumb("新增測站空品預警", 2, 2, "主選單 › 空品預警 › 選門檻")
                + f"監控測站：<b>{html.escape(arg)}</b>\n"
                f"請選擇觸發通知的 AQI 門檻，或點選自行輸入任意數值（{MIN_ALERT_THRESHOLD}~{MAX_ALERT_THRESHOLD}）：",
                alert_threshold_inline_v2(),
            )
        elif act == "custom_th":
            draft = _alert_drafts.get(user_id)
            if not draft or not draft.get("target"):
                await _edit_or_reply(q.message, _format_alert_list_html(user_id), alert_list_inline_v2(user_id))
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
                await _edit_or_reply(q.message, _format_alert_list_html(user_id), alert_list_inline_v2(user_id))
                return
            val = parse_threshold_int(arg)
            if val is None:
                await _edit_or_reply(q.message, _format_alert_list_html(user_id), alert_list_inline_v2(user_id))
                return
            _, msg_txt, _ = await asyncio.to_thread(
                add_alert, user_id, str(draft.get("target_type", "county")), str(draft["target"]), val
            )
            await _edit_or_reply(
                q.message,
                f"{msg_txt}\n\n" + _format_alert_list_html(user_id),
                alert_list_inline_v2(user_id),
            )
        elif act == "tog":
            await asyncio.to_thread(toggle_alert, user_id, arg)
            await _edit_or_reply(q.message, _format_alert_list_html(user_id), alert_list_inline_v2(user_id))
        elif act == "del":
            await asyncio.to_thread(delete_alert, user_id, arg)
            await _edit_or_reply(q.message, _format_alert_list_html(user_id), alert_list_inline_v2(user_id))
    elif data == "pol_menu":
        await _edit_or_reply(
            q.message,
            _crumb("依污染物即時監測", 1, 3, "主選單 › 污染物查詢 › 選污染物") + "請選擇要查看的污染物：",
            pollutant_menu_inline_v2(),
        )
    elif data.startswith("pol_loc:"):
        pol_key = data.split(":", 1)[1]
        if pol_key in POLLUTANTS:
            meta = POLLUTANTS[pol_key]
            await _edit_or_reply(
                q.message,
                _crumb("依污染物即時監測", 2, 3, "主選單 › 污染物查詢 › 選區域") + f"已選污染物：<b>{meta['name']}</b>\n請選擇區域／縣市，或傳送定位查詢最近測站：",
                pollutant_region_inline_v2(pol_key),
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
                reply_markup=quick_reply_keyboard_v2(user_id),
            )
    elif data.startswith("pol_r:"):
        pol_key, rkey = data.split(":", 1)[1].split("|", 1)
        if pol_key in POLLUTANTS and rkey in REGIONS:
            meta = POLLUTANTS[pol_key]
            rname, _ = REGIONS[rkey]
            await _edit_or_reply(
                q.message,
                _crumb("依污染物即時監測", 2, 3, "主選單 › 污染物查詢 › 選縣市") + f"已選污染物：<b>{meta['name']}</b>\n{rname} — 請選擇縣市：",
                pollutant_counties_inline_v2(pol_key, rkey),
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
                _crumb("依污染物即時監測", 3, 3, "主選單 › 污染物查詢 › 選測站") + f"已選：<b>{county}</b>｜<b>{meta['name']}</b>\n請選擇單一測站，或查看全縣市測站對比：",
                pollutant_stations_inline_v2(pol_key, county, station_names),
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
            _crumb("雙城空品對比", 1, 2, "主選單 › 雙城對比 › 選第 1 個縣市") + "請選擇第 1 個縣市所在區域，或點選常用組合：",
            pk_step1_inline_v2(),
        )
    elif data.startswith("pk_r1:"):
        rkey = data.split(":", 1)[1]
        rname, _ = REGIONS[rkey]
        await _edit_or_reply(
            q.message,
            _crumb("雙城空品對比", 1, 2, "主選單 › 雙城對比 › 選第 1 個縣市") + f"{rname} — 請選擇第 1 個縣市：",
            pk_region1_inline_v2(rkey),
        )
    elif data.startswith("pk_pick2:"):
        city1 = data.split(":", 1)[1]
        await _edit_or_reply(
            q.message,
            _crumb("雙城空品對比", 2, 2, "主選單 › 雙城對比 › 選第 2 個縣市") + f"已選第 1 個縣市：<b>{city1}</b>\n請選擇要對比的第 2 個縣市：",
            pk_step2_inline_v2(city1),
        )
    elif data.startswith("pk_r2:"):
        city1, rkey = data.split(":", 1)[1].split("|", 1)
        rname, _ = REGIONS[rkey]
        await _edit_or_reply(
            q.message,
            _crumb("雙城空品對比", 2, 2, "主選單 › 雙城對比 › 選第 2 個縣市") + f"已選第 1 個縣市：<b>{city1}</b>\n{rname} — 請選擇第 2 個縣市：",
            pk_region2_inline_v2(city1, rkey),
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
        rows.append([InlineKeyboardButton("🏠 主選單", callback_data="menu")])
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
            await q.message.reply_text(
                format_scenario_html_v2(sites) + _stale_banner(),
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton(f"查看 {sites[0]['county']} 儀表板", callback_data=f"county:{sites[0]['county']}"),
                        InlineKeyboardButton("🏠 主選單", callback_data="menu"),
                    ],
                ]),
            )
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
                format_detail_html_v2(sites) + _stale_banner() + "\n\n<b>點選下方按鈕查看本縣市各污染物專項圖表：</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=pollutant_menu_inline_v2(county=cname),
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
                reply_markup=notify_time_inline_v2(),
            )
            return
        _notify_drafts.pop(user_id, None)
        ok, msg_txt, _ = await asyncio.to_thread(add_schedule, user_id, draft["county"], list(draft["days"]), parsed)
        prefix = f"{msg_txt}\n\n"
        await update.message.reply_text(
            prefix + _format_notify_list_html(user_id),
            parse_mode=ParseMode.HTML,
            reply_markup=notify_list_inline_v2(user_id),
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
                reply_markup=alert_region_inline_v2("station"),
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
                reply_markup=alert_threshold_inline_v2(),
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
                reply_markup=alert_threshold_inline_v2(),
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
            reply_markup=alert_list_inline_v2(user_id),
        )
        return

    if user_id in _ai_chat_users:
        await _reply_ai(update.message, user_id, text, ai_chat_inline_v2())
        return

    if "主選單" in text:
        await update.message.reply_text("請選擇功能或區域：", reply_markup=main_menu_inline_v2(user_id))
        return
    if "問答" in text:
        if not is_llm_enabled():
            await update.message.reply_text("目前尚未設定模型金鑰，暫時無法使用對話功能。")
            return
        _ai_chat_users.add(user_id)
        await asyncio.to_thread(set_ai_chat_mode, user_id, True)
        await update.message.reply_text(
            "已進入連續對話模式，直接打字即可提問（隨時可點下方按鈕結束）：",
            reply_markup=ai_chat_inline_v2(),
        )
        return
    if "雙城對比" in text:
        await update.message.reply_text(
            _crumb("雙城空品對比", 1, 2, "主選單 › 雙城對比 › 選第 1 個縣市") + "請選擇第 1 個縣市所在區域，或點選常用組合：",
            parse_mode=ParseMode.HTML,
            reply_markup=pk_step1_inline_v2(),
        )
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
            _crumb("依污染物即時監測", 1, 3, "主選單 › 污染物查詢 › 選污染物") + "請選擇要查看的污染物：",
            parse_mode=ParseMode.HTML,
            reply_markup=pollutant_menu_inline_v2(),
        )
        return

    pol_key = normalize_pollutant(text)
    if pol_key:
        meta = POLLUTANTS[pol_key]
        await update.message.reply_text(
            _crumb("依污染物即時監測", 2, 3, "主選單 › 污染物查詢 › 選區域") + f"已選污染物：<b>{meta['name']}</b>\n請選擇查詢區域或縣市：",
            parse_mode=ParseMode.HTML,
            reply_markup=pollutant_region_inline_v2(pol_key),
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
                    body = format_county_html_v2(sites, all_sites)
                    try:
                        await app.bot.send_message(
                            chat_id=uid,
                            text=header + body,
                            parse_mode=ParseMode.HTML,
                            reply_markup=InlineKeyboardMarkup([
                                [
                                    InlineKeyboardButton(f"查看 {county} 完整圖表", callback_data=f"county:{county}"),
                                    InlineKeyboardButton("管理通知", callback_data="ntf:list"),
                                ],
                                [InlineKeyboardButton("🏠 主選單", callback_data="menu")],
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
        reply_markup=main_menu_inline_v2(update.effective_user.id),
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
    await asyncio.to_thread(
        report_issue,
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
                await asyncio.to_thread(
                    report_issue,
                    cat,
                    f"全系統巡檢發現 {len(failed_items)} 項異常",
                    summary,
                    actions or "請使用 /heal 或 /health 查看詳情",
                )
            elif repaired_items:
                summary = "；".join(f"{name}: {r.get('detail')}" for name, r in repaired_items)
                actions = "；".join(str(r.get("action") or "") for _, r in repaired_items if r.get("action"))
                await asyncio.to_thread(
                    report_issue,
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
        BotCommand("myid", "查詢自己的 Telegram 數字 ID"),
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


configure_admin_runtime(
    get_bot_app=lambda: _bot_app,
    get_webhook_url=_get_webhook_url,
    get_token=lambda: TOKEN or "",
    get_task_status=lambda: (
        _scheduler_task is not None and not _scheduler_task.done(),
        _monitor_task is not None and not _monitor_task.done(),
    ),
    heal_background_tasks=_heal_background_tasks,
    prune_temp_states=_prune_temp_states,
    touch_temp_state=_touch_temp_state,
    pending_broadcasts=_pending_broadcasts,
    ai_chat_users=_ai_chat_users,
    reply_photo_safe=_reply_photo_safe,
)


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
    register_admin_handlers(app)
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.LOCATION, handle_location))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.COMMAND, unknown_command))
    app.add_error_handler(error_handler)
    return app


async def _run_webhook(app: Application, base_url: str, port: int) -> None:
    global _scheduler_task, _monitor_task, _digest_task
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
            if _monitor_task is None or _monitor_task.done():
                _monitor_task = asyncio.create_task(_health_monitor_loop(app))
            if _digest_task is None or _digest_task.done():
                _digest_task = asyncio.create_task(_log_digest_loop())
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
        tasks_to_stop = [
            t for t in (_scheduler_task, _monitor_task, _digest_task, *list(_bg_tasks))
            if t is not None and not t.done()
        ]
        for t in tasks_to_stop:
            t.cancel()
        if tasks_to_stop:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks_to_stop, return_exceptions=True),
                    timeout=5.0,
                )
            except asyncio.TimeoutError:
                logger.warning("關機等待背景任務收尾逾時，將直接執行雲端同步。")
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
