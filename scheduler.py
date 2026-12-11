from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
import uuid

from cloud_sync import push_file_async
from stats import TW_TZ, get_data_dir

logger = logging.getLogger(__name__)

MAX_SCHEDULES_PER_USER = 5
MAX_ALERTS_PER_USER = 5
MIN_ALERT_THRESHOLD = 1
MAX_ALERT_THRESHOLD = 500
ALERT_HYSTERESIS_DROP = 10
ALERT_REPEAT_COOLDOWN_SEC = 6 * 3600
DAY_NAMES = ["一", "二", "三", "四", "五", "六", "日"]

_lock = threading.Lock()
_cache: dict | None = None
_loaded_path: Path | None = None
_cache_sig: tuple[int, int] | None = None
_alerts_cache: dict | None = None
_alerts_loaded_path: Path | None = None
_alerts_sig: tuple[int, int] | None = None


def _file_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def get_schedules_path() -> Path:
    return get_data_dir() / "schedules.json"


def get_alerts_path() -> Path:
    return get_data_dir() / "alerts.json"


def reset_cache() -> None:
    global _cache, _loaded_path, _cache_sig, _alerts_cache, _alerts_loaded_path, _alerts_sig
    with _lock:
        _cache = None
        _loaded_path = None
        _cache_sig = None
        _alerts_cache = None
        _alerts_loaded_path = None
        _alerts_sig = None


def _load_locked(path: Path) -> dict:
    global _cache, _loaded_path, _cache_sig
    sig = _file_sig(path)
    if _cache is not None and _loaded_path == path and _cache_sig == sig:
        return _cache
    data: dict = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        except (OSError, ValueError) as exc:
            logger.warning("讀取排程檔失敗：%s", exc)
    _cache = data
    _loaded_path = path
    _cache_sig = sig
    return _cache


def _save_safe(path: Path, snapshot: dict) -> bool:
    global _cache, _loaded_path, _cache_sig
    try:
        content = json.dumps(snapshot, ensure_ascii=False, indent=2)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
        if _loaded_path == path:
            _cache = snapshot
            _cache_sig = _file_sig(path)
        push_file_async("schedules.json", content)
        return True
    except Exception as exc:
        logger.warning("寫入排程檔失敗：%s", exc)
        return False


def parse_time_str(text: str) -> str | None:
    cleaned = text.strip().replace("：", ":")
    m = re.match(r"^(\d{1,2}):(\d{2})$", cleaned)
    if not m:
        m = re.match(r"^(\d{2})(\d{2})$", cleaned)
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return f"{hh:02d}:{mm:02d}"
    return None


def format_days_label(days: list[int]) -> str:
    s = sorted(set(d for d in days if 0 <= d <= 6))
    if s == [0, 1, 2, 3, 4, 5, 6]:
        return "每天"
    if s == [0, 1, 2, 3, 4]:
        return "每週一～五（平日）"
    if s == [5, 6]:
        return "每週六、日（週末）"
    if not s:
        return "未選星期"
    return "每週" + "、".join(DAY_NAMES[d] for d in s)


def get_user_schedules(user_id: int) -> list[dict]:
    path = get_schedules_path()
    with _lock:
        data = _load_locked(path)
        return [dict(item) for item in data.get(str(user_id), [])]


def get_total_schedule_count() -> int:
    path = get_schedules_path()
    with _lock:
        data = _load_locked(path)
        return sum(1 for items in data.values() for s in items if s.get("enabled", True))


def add_schedule(user_id: int, county: str, days: list[int], time_str: str) -> tuple[bool, str, dict | None]:
    norm_time = parse_time_str(time_str)
    if not norm_time:
        return False, "時間格式錯誤，請輸入 24 小時制（例：07:30 或 18:00）。", None
    clean_days = sorted(set(d for d in days if 0 <= d <= 6))
    if not clean_days:
        return False, "請至少勾選一天。", None

    path = get_schedules_path()
    uid = str(user_id)
    with _lock:
        data = _load_locked(path)
        items = data.setdefault(uid, [])
        if len(items) >= MAX_SCHEDULES_PER_USER:
            return False, f"每位使用者最多可設定 {MAX_SCHEDULES_PER_USER} 組排程，請先刪除舊排程。", None
        entry = {
            "id": uuid.uuid4().hex[:6],
            "county": county,
            "days": clean_days,
            "time": norm_time,
            "enabled": True,
            "last_sent": "",
        }
        items.append(entry)
        snapshot = {k: [dict(x) for x in v] for k, v in data.items()}
    _save_safe(path, snapshot)
    return True, "已新增定時通知！", entry


def toggle_schedule(user_id: int, sched_id: str) -> dict | None:
    path = get_schedules_path()
    uid = str(user_id)
    target = None
    with _lock:
        data = _load_locked(path)
        for item in data.get(uid, []):
            if item.get("id") == sched_id:
                item["enabled"] = not item.get("enabled", True)
                target = dict(item)
                break
        if target is None:
            return None
        snapshot = {k: [dict(x) for x in v] for k, v in data.items()}
    _save_safe(path, snapshot)
    return target


def delete_schedule(user_id: int, sched_id: str) -> bool:
    path = get_schedules_path()
    uid = str(user_id)
    with _lock:
        data = _load_locked(path)
        items = data.get(uid, [])
        new_items = [x for x in items if x.get("id") != sched_id]
        if len(new_items) == len(items):
            return False
        if new_items:
            data[uid] = new_items
        else:
            data.pop(uid, None)
        snapshot = {k: [dict(x) for x in v] for k, v in data.items()}
    _save_safe(path, snapshot)
    return True


def pop_due_schedules(now: datetime | None = None) -> list[tuple[int, dict]]:
    dt = now if now is not None else datetime.now(TW_TZ)
    dt = dt.replace(tzinfo=TW_TZ) if dt.tzinfo is None else dt.astimezone(TW_TZ)
    weekday = dt.weekday()
    hhmm = dt.strftime("%H:%M")
    stamp = dt.strftime("%Y-%m-%d %H:%M")

    path = get_schedules_path()
    due: list[tuple[int, dict]] = []
    changed = False
    with _lock:
        data = _load_locked(path)
        for uid, items in data.items():
            if not str(uid).isdigit():
                continue
            for item in items:
                if not item.get("enabled", True):
                    continue
                if weekday in item.get("days", []) and item.get("time") == hhmm:
                    if item.get("last_sent") != stamp:
                        item["last_sent"] = stamp
                        due.append((int(uid), dict(item)))
                        changed = True
        snapshot = {k: [dict(x) for x in v] for k, v in data.items()} if changed else None
    if changed and snapshot is not None:
        _save_safe(path, snapshot)
    return due


def disable_user_schedules(user_id: int) -> int:
    path = get_schedules_path()
    uid = str(user_id)
    disabled = 0
    with _lock:
        data = _load_locked(path)
        for item in data.get(uid, []):
            if item.get("enabled", True):
                item["enabled"] = False
                disabled += 1
        snapshot = {k: [dict(x) for x in v] for k, v in data.items()} if disabled else None
    if disabled and snapshot is not None:
        _save_safe(path, snapshot)
    return disabled
def _load_alerts_locked(path: Path) -> dict:
    global _alerts_cache, _alerts_loaded_path, _alerts_sig
    sig = _file_sig(path)
    if _alerts_cache is not None and _alerts_loaded_path == path and _alerts_sig == sig:
        return _alerts_cache
    data: dict = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        except (OSError, ValueError) as exc:
            logger.warning("讀取預警規則檔失敗：%s", exc)
    _alerts_cache = data
    _alerts_loaded_path = path
    _alerts_sig = sig
    return _alerts_cache


def _save_alerts_safe(path: Path, snapshot: dict) -> bool:
    global _alerts_cache, _alerts_loaded_path, _alerts_sig
    try:
        content = json.dumps(snapshot, ensure_ascii=False, indent=2)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
        if _alerts_loaded_path == path:
            _alerts_cache = snapshot
            _alerts_sig = _file_sig(path)
        push_file_async("alerts.json", content)
        return True
    except Exception as exc:
        logger.warning("寫入預警規則檔失敗：%s", exc)
        return False


def parse_threshold_int(text: str) -> int | None:
    cleaned = text.strip()
    cleaned = re.sub(r"^(?:aqi|AQI|>=|>|超過|達)\s*", "", cleaned).strip()
    if not cleaned.isdigit():
        return None
    val = int(cleaned)
    if MIN_ALERT_THRESHOLD <= val <= MAX_ALERT_THRESHOLD:
        return val
    return None


def get_user_alerts(user_id: int) -> list[dict]:
    path = get_alerts_path()
    with _lock:
        data = _load_alerts_locked(path)
        return [dict(item) for item in data.get(str(user_id), [])]


def get_total_alert_count() -> int:
    path = get_alerts_path()
    with _lock:
        data = _load_alerts_locked(path)
        return sum(1 for items in data.values() for a in items if a.get("enabled", True))


def add_alert(
    user_id: int,
    target_type: str,
    target: str,
    threshold: int,
) -> tuple[bool, str, dict | None]:
    if target_type not in ("county", "station"):
        return False, "預警對象類型無效，請選擇縣市或測站。", None
    clean_target = target.strip()
    if not clean_target:
        return False, "預警對象不可為空。", None
    if not isinstance(threshold, int) or not (MIN_ALERT_THRESHOLD <= threshold <= MAX_ALERT_THRESHOLD):
        return (
            False,
            f"AQI 閾值必須介於 {MIN_ALERT_THRESHOLD} 至 {MAX_ALERT_THRESHOLD} 之間的整數。",
            None,
        )
    path = get_alerts_path()
    uid = str(user_id)
    with _lock:
        data = _load_alerts_locked(path)
        items = data.setdefault(uid, [])
        for existing in items:
            if existing.get("target_type") == target_type and existing.get("target") == clean_target:
                existing["threshold"] = threshold
                existing["enabled"] = True
                existing["in_alert"] = False
                updated = dict(existing)
                snapshot = {k: [dict(x) for x in v] for k, v in data.items()}
                break
        else:
            if len(items) >= MAX_ALERTS_PER_USER:
                return (
                    False,
                    f"每位使用者最多可設定 {MAX_ALERTS_PER_USER} 組預警規則，請先刪除舊規則。",
                    None,
                )
            updated = {
                "id": uuid.uuid4().hex[:6],
                "target_type": target_type,
                "target": clean_target,
                "threshold": threshold,
                "enabled": True,
                "in_alert": False,
                "last_alert_ts": 0.0,
                "last_alert_aqi": None,
            }
            items.append(updated)
            snapshot = {k: [dict(x) for x in v] for k, v in data.items()}
    _save_alerts_safe(path, snapshot)
    kind_label = "測站" if target_type == "station" else "縣市"
    return True, f"已設定 {kind_label}「{clean_target}」AQI >= {threshold} 主動預警。", updated


def toggle_alert(user_id: int, alert_id: str) -> dict | None:
    path = get_alerts_path()
    uid = str(user_id)
    target = None
    with _lock:
        data = _load_alerts_locked(path)
        for item in data.get(uid, []):
            if item.get("id") == alert_id:
                item["enabled"] = not item.get("enabled", True)
                if item["enabled"]:
                    item["in_alert"] = False
                target = dict(item)
                break
        if target is None:
            return None
        snapshot = {k: [dict(x) for x in v] for k, v in data.items()}
    _save_alerts_safe(path, snapshot)
    return target


def delete_alert(user_id: int, alert_id: str) -> bool:
    path = get_alerts_path()
    uid = str(user_id)
    with _lock:
        data = _load_alerts_locked(path)
        items = data.get(uid, [])
        new_items = [x for x in items if x.get("id") != alert_id]
        if len(new_items) == len(items):
            return False
        if new_items:
            data[uid] = new_items
        else:
            data.pop(uid, None)
        snapshot = {k: [dict(x) for x in v] for k, v in data.items()}
    _save_alerts_safe(path, snapshot)
    return True


def disable_user_alerts(user_id: int) -> int:
    path = get_alerts_path()
    uid = str(user_id)
    disabled = 0
    with _lock:
        data = _load_alerts_locked(path)
        for item in data.get(uid, []):
            if item.get("enabled", True):
                item["enabled"] = False
                disabled += 1
        snapshot = {k: [dict(x) for x in v] for k, v in data.items()} if disabled else None
    if disabled and snapshot is not None:
        _save_alerts_safe(path, snapshot)
    return disabled


def evaluate_threshold_alerts(
    all_sites: list[dict],
    now_ts: float | None = None,
) -> list[tuple[int, dict, int, list[dict]]]:
    if not all_sites:
        return []
    cur_ts = time.time() if now_ts is None else float(now_ts)
    by_county: dict[str, list[dict]] = {}
    by_station: dict[str, dict] = {}
    for site in all_sites:
        if site.get("aqi") is None:
            continue
        county = site.get("county", "")
        if county:
            by_county.setdefault(county, []).append(site)
        sname = site.get("sitename", "")
        if sname:
            by_station[sname] = site

    path = get_alerts_path()
    triggered: list[tuple[int, dict, int, list[dict]]] = []
    changed = False
    with _lock:
        data = _load_alerts_locked(path)
        for uid, items in data.items():
            if not str(uid).isdigit():
                continue
            for item in items:
                if not item.get("enabled", True):
                    continue
                target_type = item.get("target_type", "county")
                target = item.get("target", "")
                threshold = int(item.get("threshold", 101))
                if target_type == "station":
                    site = by_station.get(target)
                    if not site:
                        continue
                    matched = [site]
                    cur_aqi = int(round(float(site["aqi"])))
                else:
                    matched = by_county.get(target, [])
                    if not matched:
                        continue
                    cur_aqi = int(round(max(float(s["aqi"]) for s in matched)))

                in_alert = bool(item.get("in_alert", False))
                last_ts = float(item.get("last_alert_ts", 0.0) or 0.0)
                rearm_level = max(0, threshold - ALERT_HYSTERESIS_DROP)

                if cur_aqi <= rearm_level:
                    if in_alert:
                        item["in_alert"] = False
                        changed = True
                    continue

                if cur_aqi >= threshold:
                    if (not in_alert) or (cur_ts - last_ts >= ALERT_REPEAT_COOLDOWN_SEC):
                        item["in_alert"] = True
                        item["last_alert_ts"] = cur_ts
                        item["last_alert_aqi"] = cur_aqi
                        triggered.append((int(uid), dict(item), cur_aqi, list(matched)))
                        changed = True
        snapshot = {k: [dict(x) for x in v] for k, v in data.items()} if changed else None
    if changed and snapshot is not None:
        _save_alerts_safe(path, snapshot)
    return triggered
