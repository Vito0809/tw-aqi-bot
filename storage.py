import json
import os
from pathlib import Path
import threading

from cloud_sync import push_file_async

_lock = threading.Lock()


def _db_path() -> Path:
    custom = os.getenv("DATA_DIR", "").strip()
    base = Path(custom) if custom else Path(__file__).parent
    return base / "favorites.json"


def _load_locked() -> dict:
    path = _db_path()
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _save_locked(data: dict):
    try:
        content = json.dumps(data, ensure_ascii=False, indent=2)
        path = _db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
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
