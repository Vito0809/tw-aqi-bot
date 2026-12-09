from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import threading
import time

import requests

logger = logging.getLogger(__name__)

_ORIG_REQ_GET = getattr(requests, "get", None)
_ORIG_REQ_PATCH = getattr(requests, "patch", None)
_HTTP_SESSION = requests.Session() if hasattr(requests, "Session") else None


def _http_get(*args, **kwargs):
    if _HTTP_SESSION is not None and getattr(requests, "get", None) is _ORIG_REQ_GET:
        return _HTTP_SESSION.get(*args, **kwargs)
    return requests.get(*args, **kwargs)


def _http_patch(*args, **kwargs):
    if _HTTP_SESSION is not None and getattr(requests, "patch", None) is _ORIG_REQ_PATCH:
        return _HTTP_SESSION.patch(*args, **kwargs)
    return requests.patch(*args, **kwargs)

TW_TZ = timezone(timedelta(hours=8))
MANAGED_FILES = ("favorites.json", "usage_stats.json", "schedules.json", "alerts.json")
GIST_API = "https://api.github.com/gists/{gist_id}"
MAX_AUTO_RETRIES = 3

_sync_lock = threading.Lock()
_pending_files: dict[str, str] = {}
_timer: threading.Timer | None = None
_consecutive_failures = 0
_last_error = ""
_last_success_at = ""


def _now_tw() -> str:
    return datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")


def is_cloud_sync_enabled() -> bool:
    return bool(os.getenv("GIST_ID", "").strip() and os.getenv("GIST_TOKEN", "").strip())


def _headers() -> dict[str, str]:
    token = os.getenv("GIST_TOKEN", "").strip()
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def reset_sync_runtime_state() -> None:
    global _timer, _consecutive_failures, _last_error, _last_success_at
    with _sync_lock:
        if _timer is not None:
            _timer.cancel()
            _timer = None
        _pending_files.clear()
        _consecutive_failures = 0
        _last_error = ""
        _last_success_at = ""


def get_sync_status() -> dict[str, object]:
    with _sync_lock:
        return {
            "enabled": is_cloud_sync_enabled(),
            "pending_count": len(_pending_files),
            "pending_files": sorted(_pending_files.keys()),
            "consecutive_failures": _consecutive_failures,
            "last_error": _last_error,
            "last_success_at": _last_success_at,
        }


def pull_all_from_gist(data_dir: Path, only_files: set[str] | None = None) -> dict[str, bool]:
    if not is_cloud_sync_enabled():
        return {}
    gist_id = os.getenv("GIST_ID", "").strip()
    restored: dict[str, bool] = {}
    targets = MANAGED_FILES if only_files is None else tuple(f for f in MANAGED_FILES if f in only_files)
    try:
        resp = _http_get(
            GIST_API.format(gist_id=gist_id),
            headers=_headers(),
            timeout=(4, 6),
        )
        resp.raise_for_status()
        files = resp.json().get("files") or {}
        data_dir.mkdir(parents=True, exist_ok=True)
        for fname in targets:
            entry = files.get(fname)
            if not entry or not entry.get("content"):
                continue
            content = entry["content"]
            try:
                parsed = json.loads(content)
                if not isinstance(parsed, dict):
                    continue
            except ValueError:
                continue
            target = data_dir / fname
            tmp = target.with_suffix(".json.tmp")
            tmp.write_text(content, encoding="utf-8")
            os.replace(tmp, target)
            restored[fname] = True
        if restored:
            logger.info("已從 GitHub Gist 還原資料：%s", ", ".join(restored.keys()))
    except Exception as exc:
        logger.warning("從 GitHub Gist 還原資料失敗（將改用本機狀態）：%s", exc)
    return restored


def _patch_gist(files_map: dict[str, str]) -> tuple[bool, str]:
    global _consecutive_failures, _last_error, _last_success_at
    if not is_cloud_sync_enabled() or not files_map:
        return False, "未啟用 Gist 同步或無待同步資料"
    gist_id = os.getenv("GIST_ID", "").strip()
    payload = {"files": {k: {"content": v} for k, v in files_map.items()}}
    try:
        resp = _http_patch(
            GIST_API.format(gist_id=gist_id),
            headers=_headers(),
            json=payload,
            timeout=(4, 6),
        )
        resp.raise_for_status()
        with _sync_lock:
            _consecutive_failures = 0
            _last_error = ""
            _last_success_at = _now_tw()
        return True, "OK"
    except Exception as exc:
        err_msg = str(exc)
        with _sync_lock:
            _consecutive_failures += 1
            _last_error = err_msg
        logger.warning("同步資料至 GitHub Gist 失敗：%s", err_msg)
        return False, err_msg


def _requeue_failed_batch(batch: dict[str, str], schedule_retry: bool) -> None:
    global _timer
    with _sync_lock:
        # Preserve any newer content written while the failed request was in flight.
        for fname, content in batch.items():
            if fname not in _pending_files:
                _pending_files[fname] = content
        should_retry = schedule_retry and _consecutive_failures <= MAX_AUTO_RETRIES
        if should_retry and _timer is None:
            backoff = min(30.0, 2.0 * (2 ** max(0, _consecutive_failures - 1)))
            _timer = threading.Timer(backoff, _flush_pending)
            _timer.daemon = True
            _timer.start()


def _flush_pending() -> None:
    global _timer
    with _sync_lock:
        _timer = None
        batch = dict(_pending_files)
        _pending_files.clear()
    if not batch:
        return
    ok, _ = _patch_gist(batch)
    if not ok:
        _requeue_failed_batch(batch, schedule_retry=True)


def push_file_async(filename: str, content: str, delay: float = 2.0) -> None:
    global _timer
    if not is_cloud_sync_enabled():
        return
    with _sync_lock:
        _pending_files[filename] = content
        if _timer is not None:
            _timer.cancel()
        _timer = threading.Timer(delay, _flush_pending)
        _timer.daemon = True
        _timer.start()


def flush_now() -> bool:
    global _timer
    with _sync_lock:
        if _timer is not None:
            _timer.cancel()
            _timer = None
        batch = dict(_pending_files)
        _pending_files.clear()
    if not batch:
        return True
    ok, _ = _patch_gist(batch)
    if not ok:
        _requeue_failed_batch(batch, schedule_retry=False)
    return ok


def heal_local_storage(data_dir: Path) -> dict[str, object]:
    repaired: list[str] = []
    corrupt_files: set[str] = set()
    missing_files: set[str] = set()

    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except OSError as exc:
        return {
            "ok": False,
            "repaired": False,
            "repaired_files": [],
            "detail": f"資料目錄不可寫入（{data_dir}）：{exc}",
            "action": "請檢查 DATA_DIR 權限或磁碟空間",
        }

    stamp = str(int(time.time()))
    for fname in MANAGED_FILES:
        fpath = data_dir / fname
        if not fpath.exists():
            missing_files.add(fname)
            continue
        try:
            raw = json.loads(fpath.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("JSON root must be an object")
        except (OSError, ValueError):
            corrupt_files.add(fname)
            backup = data_dir / f"{fname}.corrupt.{stamp}"
            try:
                os.replace(fpath, backup)
            except OSError:
                pass

    need_restore = corrupt_files | (missing_files if is_cloud_sync_enabled() else set())
    restored_from_gist: dict[str, bool] = {}
    if need_restore and is_cloud_sync_enabled():
        restored_from_gist = pull_all_from_gist(data_dir, only_files=need_restore)
        for fname in sorted(restored_from_gist.keys()):
            repaired.append(f"{fname}（已從 Gist 還原）")

    # Re-initialize any corrupt files that could not be restored from Gist.
    for fname in sorted(corrupt_files):
        if restored_from_gist.get(fname):
            continue
        fpath = data_dir / fname
        try:
            tmp = fpath.with_suffix(".json.tmp")
            tmp.write_text("{}\n", encoding="utf-8")
            os.replace(tmp, fpath)
            repaired.append(f"{fname}（已隔離損毀檔並重建空白結構）")
        except OSError as exc:
            return {
                "ok": False,
                "repaired": bool(repaired),
                "repaired_files": repaired,
                "detail": f"重建 {fname} 失敗：{exc}",
                "action": "請檢查磁碟權限",
            }

    if repaired:
        return {
            "ok": True,
            "repaired": True,
            "repaired_files": repaired,
            "detail": f"偵測到 {len(repaired)} 個資料檔異常或缺漏",
            "action": "、".join(repaired),
        }
    return {
        "ok": True,
        "repaired": False,
        "repaired_files": [],
        "detail": "本機 JSON 資料結構完整且目錄可寫入",
        "action": "",
    }


def heal_cloud_sync(data_dir: Path) -> dict[str, object]:
    if not is_cloud_sync_enabled():
        return {
            "ok": True,
            "repaired": False,
            "detail": "未啟用",
            "action": "",
        }

    status = get_sync_status()
    pending_before = int(status["pending_count"])
    if pending_before > 0:
        ok = flush_now()
        if ok:
            return {
                "ok": True,
                "repaired": True,
                "detail": f"偵測到 {pending_before} 筆待同步佇列",
                "action": f"已補送 {pending_before} 筆資料至 GitHub Gist",
            }
        after = get_sync_status()
        return {
            "ok": False,
            "repaired": False,
            "detail": f"Gist 補送失敗：{after['last_error']}",
            "action": f"已保留 {after['pending_count']} 筆待同步佇列，待網路恢復後自動重試",
        }

    missing = {fname for fname in MANAGED_FILES if not (data_dir / fname).exists()}
    if missing:
        restored = pull_all_from_gist(data_dir, only_files=missing)
        if restored:
            names = "、".join(sorted(restored.keys()))
            return {
                "ok": True,
                "repaired": True,
                "detail": "本機缺少雲端備份檔",
                "action": f"已從 GitHub Gist 自動補回 {names}",
            }

    return {
        "ok": True,
        "repaired": False,
        "detail": "GitHub Gist 同步佇列正常",
        "action": "",
    }
