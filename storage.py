import json
import os
from pathlib import Path

from cloud_sync import push_file_async


def _db_path() -> Path:
    custom = os.getenv("DATA_DIR", "").strip()
    base = Path(custom) if custom else Path(__file__).parent
    return base / "favorites.json"


def _load() -> dict:
    path = _db_path()
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _save(data: dict):
    try:
        content = json.dumps(data, ensure_ascii=False, indent=2)
        path = _db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        push_file_async("favorites.json", content)
    except OSError:
        pass


def get_favorites(user_id: int) -> list[str]:
    return _load().get(str(user_id), [])


def toggle_favorite(user_id: int, county: str) -> tuple[bool, list[str]]:
    data = _load()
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
    _save(data)
    return added, favs
