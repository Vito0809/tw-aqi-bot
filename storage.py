import json
import os
from pathlib import Path
import threading

from cloud_sync import push_file_async

_lock = threading.Lock()

# In-memory copy of favorites.json, validated against the file on disk.
# Reads are dict lookups; the file is only re-read when it changed on disk
# (e.g. restored from cloud backup or repaired by the self-heal pass).
_cache: dict | None = None
_cache_path: Path | None = None
_cache_sig: tuple[int, int] | None = None


def _db_path() -> Path:
    custom = os.getenv("DATA_DIR", "").strip()
    base = Path(custom) if custom else Path(__file__).parent
    return base / "favorites.json"


def reset_cache() -> None:
    global _cache, _cache_path, _cache_sig
    with _lock:
        _cache = None
        _cache_path = None
        _cache_sig = None


def _file_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _load_locked() -> dict:
    global _cache, _cache_path, _cache_sig
    path = _db_path()
    sig = _file_sig(path)
    if _cache is not None and _cache_path == path and _cache_sig == sig:
        return _cache
    data: dict = {}
    if sig is not None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        except (json.JSONDecodeError, OSError):
            data = {}
    _cache = data
    _cache_path = path
    _cache_sig = sig
    return _cache


def _save_locked(data: dict):
    global _cache, _cache_path, _cache_sig
    try:
        content = json.dumps(data, ensure_ascii=False, indent=2)
        path = _db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
        _cache = data
        _cache_path = path
        _cache_sig = _file_sig(path)
        push_file_async("favorites.json", content)
    except OSError:
        pass


def get_favorites(user_id: int) -> list[str]:
    with _lock:
        return list(_load_locked().get(str(user_id), []))


def toggle_favorite(user_id: int, county: str) -> tuple[bool, list[str]]:
    with _lock:
        data = _load_locked()
        key = str(user_id)
        favs = data.get(key, [])
        if county in favs:
            favs.remove(county)
            added = False
        else:
            if len(favs) >= 6:
                favs = favs[-5:]
            favs.append(county)
            added = True
        data[key] = favs
        _save_locked(data)
        return added, list(favs)


_AI_KEY = "_ai_chat_users"
_HOME_KEY = "_home_county"
_LAST_KEY = "_last_county"


def get_home_county(user_id: int) -> str | None:
    with _lock:
        val = _load_locked().get(_HOME_KEY, {}).get(str(user_id))
        return str(val) if val else None


def set_home_county(user_id: int, county: str | None) -> None:
    with _lock:
        data = _load_locked()
        homes = dict(data.get(_HOME_KEY, {}))
        if county:
            homes[str(user_id)] = county
        else:
            homes.pop(str(user_id), None)
        data[_HOME_KEY] = homes
        _save_locked(data)


def get_last_county(user_id: int) -> str | None:
    with _lock:
        val = _load_locked().get(_LAST_KEY, {}).get(str(user_id))
        return str(val) if val else None


def set_last_county(user_id: int, county: str | None) -> None:
    with _lock:
        data = _load_locked()
        lasts = dict(data.get(_LAST_KEY, {}))
        if county:
            lasts[str(user_id)] = county
        else:
            lasts.pop(str(user_id), None)
        data[_LAST_KEY] = lasts
        _save_locked(data)


def get_ai_chat_users() -> set[int]:
    with _lock:
        return {int(x) for x in _load_locked().get(_AI_KEY, [])}


def set_ai_chat_mode(user_id: int, on: bool) -> None:
    with _lock:
        data = _load_locked()
        users = set(data.get(_AI_KEY, []))
        if on:
            users.add(user_id)
        else:
            users.discard(user_id)
        data[_AI_KEY] = sorted(users)
        _save_locked(data)
