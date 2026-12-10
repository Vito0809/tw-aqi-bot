import asyncio
from datetime import datetime
import hashlib
import html
import io
import logging
import os
import platform
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import Forbidden, RetryAfter
from telegram.ext import Application, CommandHandler, ContextTypes

from ai_chat import get_llm_status, is_llm_enabled, probe_and_repair_llm, prune_ai_memory
from aqi_api import clear_cache, fetch_all, get_cache_info, heal_moenv_api
from chart import make_stats_chart, make_trend_chart
from cloud_sync import (
    flush_now,
    get_sync_status,
    heal_cloud_sync,
    heal_local_storage,
    is_cloud_sync_enabled,
)
from keyboards import admin_panel_inline as _admin_panel_inline_base
from monitor import (
    get_digest_interval_hours,
    get_email_backend,
    get_memory_rss_mb,
    heal_memory_usage,
    is_email_alert_enabled,
    report_issue,
    send_log_digest,
)
from scheduler import (
    disable_user_alerts,
    disable_user_schedules,
    get_total_alert_count,
    get_total_schedule_count,
    reset_cache as reset_scheduler_cache,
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
    reset_cache as reset_stats_cache,
    reset_stats,
)
from storage import get_ai_chat_users

logger = logging.getLogger(__name__)

BOT_START_MONOTONIC = time.monotonic()
BOT_START_TW = datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")
_maintenance_enabled = False
_maintenance_msg = "系統例行維護中，請稍後再試。"
_last_heal_summary: dict[str, object] = {"checked_at": "", "ok": True, "repaired": 0, "failed": 0}
_runtime: dict[str, object] = {}


def configure_admin_runtime(
    *,
    get_bot_app,
    get_webhook_url,
    get_token,
    get_task_status,
    heal_background_tasks,
    prune_temp_states,
    touch_temp_state,
    pending_broadcasts: dict[int, str],
    ai_chat_users: set[int],
    reply_photo_safe,
) -> None:
    _runtime.clear()
    _runtime.update({
        "get_bot_app": get_bot_app,
        "get_webhook_url": get_webhook_url,
        "get_token": get_token,
        "get_task_status": get_task_status,
        "heal_background_tasks": heal_background_tasks,
        "prune_temp_states": prune_temp_states,
        "touch_temp_state": touch_temp_state,
        "pending_broadcasts": pending_broadcasts,
        "ai_chat_users": ai_chat_users,
        "reply_photo_safe": reply_photo_safe,
    })


def admin_panel_inline() -> InlineKeyboardMarkup:
    return _admin_panel_inline_base(_maintenance_enabled)


def is_maintenance_enabled() -> bool:
    return _maintenance_enabled


def get_maintenance_msg() -> str:
    return _maintenance_msg


def _get_bot_app() -> Application | None:
    fn = _runtime.get("get_bot_app")
    return fn() if callable(fn) else None


def _get_webhook_url() -> str | None:
    fn = _runtime.get("get_webhook_url")
    return fn() if callable(fn) else None


def _get_token() -> str:
    fn = _runtime.get("get_token")
    return str(fn() or "") if callable(fn) else ""


def _pending_broadcasts_store() -> dict[int, str]:
    store = _runtime.get("pending_broadcasts")
    return store if isinstance(store, dict) else {}


def _ai_chat_users_store() -> set[int]:
    store = _runtime.get("ai_chat_users")
    return store if isinstance(store, set) else set()


async def _reply_photo_safe(target_msg, buf, caption: str, reply_markup=None):
    fn = _runtime.get("reply_photo_safe")
    if callable(fn):
        await fn(target_msg, buf, caption, reply_markup=reply_markup)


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
        "• /heal — 全系統 7 大模組主動檢測與自我修復\n"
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
    env_tg = "[已設定]" if _get_token() else "[未設定]"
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
    task_status_fn = _runtime.get("get_task_status")
    sched_ok, mon_ok = task_status_fn() if callable(task_status_fn) else (False, False)
    sched_engine = "[運行中]" if sched_ok else "[未啟動]"
    mon_engine = "[運行中]" if mon_ok else "[未啟動]"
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
    secret = hashlib.sha256(_get_token().encode("utf-8")).hexdigest()[:32]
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

async def _run_system_self_heal(app: Application | None = None, force: bool = False) -> dict[str, object]:
    global _last_heal_summary
    target_app = app or _get_bot_app()
    data_dir = get_data_dir()
    checks: list[tuple[str, dict[str, object]]] = []

    # 1. Background worker task watchdog
    bg_heal_fn = _runtime.get("heal_background_tasks")
    bg_res = bg_heal_fn(target_app) if callable(bg_heal_fn) else {"ok": True, "repaired": False, "detail": "背景任務略過", "action": ""}
    checks.append(("背景任務", bg_res))

    # 2. Local JSON storage integrity and Gist restore
    storage_res = await asyncio.to_thread(heal_local_storage, data_dir)
    if storage_res.get("repaired"):
        reset_stats_cache()
        reset_scheduler_cache()
        ai_users = _ai_chat_users_store()
        ai_users.clear()
        ai_users.update(get_ai_chat_users())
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
    prune_fn = _runtime.get("prune_temp_states")
    if callable(prune_fn):
        prune_fn()
    prune_ai_memory()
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
    report = await _run_system_self_heal(_get_bot_app(), force=True)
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
    _pending_broadcasts_store()[update.effective_user.id] = msg_body
    touch_fn = _runtime.get("touch_temp_state")
    if callable(touch_fn):
        touch_fn("bc", update.effective_user.id)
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

async def handle_admin_callback(q, context: ContextTypes.DEFAULT_TYPE, user_id: int) -> None:
    global _maintenance_enabled
    if not is_admin(user_id):
        await q.answer("僅限管理員使用", show_alert=True)
        return
    await q.answer()
    action = q.data.split(":", 1)[1]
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
        _pending_broadcasts_store().pop(user_id, None)
        await q.message.reply_text("已取消公告推播。")
    elif action == "bc_confirm":
        msg_body = _pending_broadcasts_store().pop(user_id, None)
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


def register_admin_handlers(app: Application) -> None:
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

check_maintenance = _check_maintenance
build_digest_status = _build_digest_status
heal_webhook_if_needed = _heal_webhook_if_needed
run_system_self_heal = _run_system_self_heal
