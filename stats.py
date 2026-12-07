"""匿名使用統計模組（僅紀錄 user_id 與查詢行為，不存個資與對話內容）"""
import csv
from datetime import datetime, timedelta, timezone
import io
import json
import logging
import os
from pathlib import Path
import re
import threading

logger = logging.getLogger(__name__)

TW_TZ = timezone(timedelta(hours=8))
MAX_DAILY_DAYS = 30

_lock = threading.Lock()
_state: dict | None = None
_loaded_path: Path | None = None


def get_data_dir() -> Path:
    """回傳資料儲存目錄：優先使用環境變數 DATA_DIR，預設為專案目錄。"""
    custom = os.getenv("DATA_DIR", "").strip()
    if custom:
        return Path(custom)
    return Path(__file__).parent


def get_stats_path() -> Path:
    return get_data_dir() / "usage_stats.json"


def _empty_state() -> dict:
    return {
        "total_queries": 0,
        "users": [],
        "county_counts": {},
        "daily": {},
    }


def _today_tw(now: datetime | None = None) -> str:
    dt = now if now is not None else datetime.now(TW_TZ)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TW_TZ)
    else:
        dt = dt.astimezone(TW_TZ)
    return dt.strftime("%Y-%m-%d")


def _load_locked(path: Path) -> dict:
    global _state, _loaded_path
    if _state is not None and _loaded_path == path:
        return _state

    data = _empty_state()
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data["total_queries"] = int(raw.get("total_queries", 0))
                data["users"] = list(dict.fromkeys(str(u) for u in raw.get("users", [])))
                cc = raw.get("county_counts", {})
                if isinstance(cc, dict):
                    data["county_counts"] = {str(k): int(v) for k, v in cc.items()}
                daily = raw.get("daily", {})
                if isinstance(daily, dict):
                    cleaned_daily = {}
                    for dkey, dval in daily.items():
                        if isinstance(dval, dict):
                            cleaned_daily[str(dkey)] = {
                                "queries": int(dval.get("queries", 0)),
                                "users": list(dict.fromkeys(str(u) for u in dval.get("users", []))),
                            }
                    data["daily"] = cleaned_daily
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("讀取使用統計檔失敗，改用空白狀態：%s", exc)

    _state = data
    _loaded_path = path
    return _state


def _save_safe(path: Path, snapshot: dict) -> bool:
    """原子寫入 JSON；任何磁碟錯誤僅記警告，絕不拋出例外影響機器人運作。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, path)
        return True
    except Exception as exc:
        logger.warning("寫入使用統計檔失敗（不影響正常查詢）：%s", exc)
        return False


def _prune_daily(daily: dict, today_str: str) -> None:
    if len(daily) <= MAX_DAILY_DAYS:
        return
    try:
        cutoff = (datetime.strptime(today_str, "%Y-%m-%d") - timedelta(days=MAX_DAILY_DAYS)).strftime("%Y-%m-%d")
        for key in list(daily.keys()):
            if key < cutoff:
                daily.pop(key, None)
    except ValueError:
        pass


def reset_cache() -> None:
    """重置記憶體快取（主要供單元測試使用）。"""
    global _state, _loaded_path
    with _lock:
        _state = None
        _loaded_path = None


def get_admin_ids() -> set[str]:
    """解析所有以 ADMIN_USER_ID 開頭的環境變數（如 ADMIN_USER_ID、ADMIN_USER_ID_2、ADMIN_USER_ID_3...）。"""
    ids: set[str] = set()
    for key, val in os.environ.items():
        if key == "ADMIN_USER_ID" or key.startswith("ADMIN_USER_ID_"):
            ids.update(re.findall(r"\d+", val or ""))
    return ids


def is_admin(user_id: int | None) -> bool:
    if user_id is None:
        return False
    return str(user_id) in get_admin_ids()


def record_query(
    user_id: int | None,
    county: str | None = None,
    counties: list[str] | None = None,
    now: datetime | None = None,
) -> None:
    """紀錄一次匿名查詢行為，絕不拋出例外。"""
    if user_id is None:
        return
    try:
        uid = str(user_id)
        today = _today_tw(now)
        path = get_stats_path()

        with _lock:
            state = _load_locked(path)
            state["total_queries"] += 1
            if uid not in state["users"]:
                state["users"].append(uid)

            day_bucket = state["daily"].setdefault(today, {"queries": 0, "users": []})
            day_bucket["queries"] += 1
            if uid not in day_bucket["users"]:
                day_bucket["users"].append(uid)

            target_counties: list[str] = []
            if county:
                target_counties.append(county)
            if counties:
                target_counties.extend(c for c in counties if c)

            for c in target_counties:
                state["county_counts"][c] = state["county_counts"].get(c, 0) + 1

            _prune_daily(state["daily"], today)
            snapshot = {
                "total_queries": state["total_queries"],
                "users": list(state["users"]),
                "county_counts": dict(state["county_counts"]),
                "daily": {
                    k: {"queries": v["queries"], "users": list(v["users"])}
                    for k, v in state["daily"].items()
                },
            }

        _save_safe(path, snapshot)
    except Exception as exc:
        logger.warning("紀錄使用統計失敗（不影響正常查詢）：%s", exc)


def get_stats_summary(now: datetime | None = None, top_n: int = 5) -> dict:
    """取得統計摘要資料。"""
    today = _today_tw(now)
    path = get_stats_path()
    with _lock:
        state = _load_locked(path)
        day_bucket = state["daily"].get(today, {"queries": 0, "users": []})
        top_counties = sorted(
            state["county_counts"].items(),
            key=lambda kv: (-kv[1], kv[0]),
        )[:top_n]
        return {
            "date_tw": today,
            "total_users": len(state["users"]),
            "today_users": len(day_bucket["users"]),
            "total_queries": state["total_queries"],
            "today_queries": day_bucket["queries"],
            "top_counties": top_counties,
            "storage_path": str(path),
        }


def format_stats_html(summary: dict) -> str:
    """產生管理員 /stats 指令的 Telegram HTML 摘要報告。"""
    medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣"]
    top_counties = summary.get("top_counties") or []
    if top_counties:
        top_lines = "\n".join(
            f"{medals[i] if i < len(medals) else f'{i + 1}.'} <b>{county}</b>：{count:,} 次"
            for i, (county, count) in enumerate(top_counties)
        )
    else:
        top_lines = "<i>尚無縣市查詢紀錄</i>"

    return (
        f"📊 <b>管理員使用統計儀表板</b>\n"
        f"🕒 統計日期（UTC+8）：<code>{summary['date_tw']}</code>\n"
        f"<blockquote>"
        f"👥 累積不重複人數：<b>{summary['total_users']:,}</b> 人\n"
        f"🟢 今日活躍人數：<b>{summary['today_users']:,}</b> 人\n"
        f"🔎 累積總查詢次數：<b>{summary['total_queries']:,}</b> 次\n"
        f"⚡ 今日查詢次數：<b>{summary['today_queries']:,}</b> 次"
        f"</blockquote>\n"
        f"🏆 <b>最常被查詢縣市 Top 5</b>\n"
        f"<blockquote>{top_lines}</blockquote>\n"
        f"🔒 <i>僅紀錄匿名 user_id 與查詢行為，不存個資與對話內容</i>"
    )


def get_all_user_ids() -> list[int]:
    """回傳所有曾互動過的匿名 user_id 清單（供管理員 /broadcast 推播用）。"""
    path = get_stats_path()
    with _lock:
        state = _load_locked(path)
        result: list[int] = []
        for u in state["users"]:
            if str(u).isdigit():
                result.append(int(u))
        return result


def get_daily_trend(days: int = 7, now: datetime | None = None) -> list[dict]:
    """取得近 N 日（臺灣時間 UTC+8）每日查詢量與活躍人數趨勢。"""
    dt = now if now is not None else datetime.now(TW_TZ)
    dt = dt.replace(tzinfo=TW_TZ) if dt.tzinfo is None else dt.astimezone(TW_TZ)
    path = get_stats_path()
    with _lock:
        state = _load_locked(path)
        daily = state["daily"]
        rows: list[dict] = []
        for offset in range(days - 1, -1, -1):
            d = dt - timedelta(days=offset)
            key = d.strftime("%Y-%m-%d")
            bucket = daily.get(key, {"queries": 0, "users": []})
            rows.append({
                "date": d.strftime("%m/%d"),
                "full_date": key,
                "queries": int(bucket.get("queries", 0)),
                "users": len(bucket.get("users", [])),
            })
        return rows


def export_stats_csv(now: datetime | None = None) -> tuple[str, bytes]:
    """匯出 UTF-8-BOM CSV 統計報表（Excel 直接開啟不亂碼），回傳 (檔名, bytes)。"""
    summary = get_stats_summary(now=now, top_n=100)
    trend = get_daily_trend(days=MAX_DAILY_DAYS, now=now)
    buf = io.StringIO()
    writer = csv.writer(buf)

    writer.writerow(["=== 總覽摘要（臺灣時間 UTC+8） ==="])
    writer.writerow(["項目", "數值"])
    writer.writerow(["統計日期", summary["date_tw"]])
    writer.writerow(["累積不重複人數", summary["total_users"]])
    writer.writerow(["今日活躍人數", summary["today_users"]])
    writer.writerow(["累積總查詢次數", summary["total_queries"]])
    writer.writerow(["今日查詢次數", summary["today_queries"]])
    writer.writerow([])

    writer.writerow(["=== 各縣市查詢次數排行 ==="])
    writer.writerow(["名次", "縣市", "查詢次數"])
    for idx, (county, count) in enumerate(summary["top_counties"], start=1):
        writer.writerow([idx, county, count])
    writer.writerow([])

    writer.writerow([f"=== 近 {MAX_DAILY_DAYS} 日每日趨勢 ==="])
    writer.writerow(["日期 (UTC+8)", "查詢次數", "活躍人數"])
    for row in trend:
        writer.writerow([row["full_date"], row["queries"], row["users"]])

    filename = f"tw_aqi_stats_{summary['date_tw'].replace('-', '')}.csv"
    return filename, buf.getvalue().encode("utf-8-sig")


def reset_stats() -> bool:
    """清空全部匿名使用統計資料並寫回磁碟。"""
    global _state, _loaded_path
    path = get_stats_path()
    with _lock:
        _state = _empty_state()
        _loaded_path = path
        snapshot = _empty_state()
    return _save_safe(path, snapshot)

