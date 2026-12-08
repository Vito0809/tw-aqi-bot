import json
import logging
import os
from pathlib import Path
import threading

import requests

logger = logging.getLogger(__name__)

MANAGED_FILES = ("favorites.json", "usage_stats.json", "schedules.json")
GIST_API = "https://api.github.com/gists/{gist_id}"

_sync_lock = threading.Lock()
_pending_files: dict[str, str] = {}
_timer: threading.Timer | None = None


def is_cloud_sync_enabled() -> bool:
    return bool(os.getenv("GIST_ID", "").strip() and os.getenv("GIST_TOKEN", "").strip())


def _headers() -> dict[str, str]:
    token = os.getenv("GIST_TOKEN", "").strip()
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def pull_all_from_gist(data_dir: Path) -> dict[str, bool]:
    if not is_cloud_sync_enabled():
        return {}
    gist_id = os.getenv("GIST_ID", "").strip()
    restored: dict[str, bool] = {}
    try:
        resp = requests.get(
            GIST_API.format(gist_id=gist_id),
            headers=_headers(),
            timeout=(4, 6),
        )
        resp.raise_for_status()
        files = resp.json().get("files") or {}
        data_dir.mkdir(parents=True, exist_ok=True)
        for fname in MANAGED_FILES:
            entry = files.get(fname)
            if not entry or not entry.get("content"):
                continue
            content = entry["content"]
            try:
                json.loads(content)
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


def _patch_gist(files_map: dict[str, str]) -> bool:
    if not is_cloud_sync_enabled() or not files_map:
        return False
    gist_id = os.getenv("GIST_ID", "").strip()
    payload = {"files": {k: {"content": v} for k, v in files_map.items()}}
    try:
        resp = requests.patch(
            GIST_API.format(gist_id=gist_id),
            headers=_headers(),
            json=payload,
            timeout=(4, 6),
        )
        resp.raise_for_status()
        return True
    except Exception as exc:
        logger.warning("同步資料至 GitHub Gist 失敗：%s", exc)
        return False


def _flush_pending() -> None:
    global _timer
    with _sync_lock:
        _timer = None
        batch = dict(_pending_files)
        _pending_files.clear()
    if batch:
        _patch_gist(batch)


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
    return _patch_gist(batch)
