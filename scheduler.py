from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import threading
import uuid

from cloud_sync import push_file_async
from stats import TW_TZ, get_data_dir

logger = logging.getLogger(__name__)

MAX_SCHEDULES_PER_USER = 5
DAY_NAMES = ["一", "二", "三", "四", "五", "六", "日"]

_lock = threading.Lock()
_cache: dict | None = None
_loaded_path: Path | None = None


def get_schedules_path() -> Path:
    return get_data_dir() / "schedules.json"


def reset_cache() -> None:
    global _cache, _loaded_path
    with _lock:
        _cache = None
        _loaded_path = None


def _load_locked(path: Path) -> dict:
    global _cache, _loaded_path
    if _cache is not None and _loaded_path == path:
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
    return _cache


def _save_safe(path: Path, snapshot: dict) -> bool:
    try:
        content = json.dumps(snapshot, ensure_ascii=False, indent=2)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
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
