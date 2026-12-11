# Interface notes:
# - The format_*_html functions below are the LEGACY interface. They are kept
#   intact for now and will be removed in a separate follow-up only after the
#   new interface is confirmed.
# - The new interface lives in the "NEW INTERFACE (v2)" section at the end of
#   this file (format_*_html_v2). bot.py wires the v2 formatters in.
import html
import json
import logging
import math
import os
from pathlib import Path
import threading
import time

import requests
from dotenv import load_dotenv

load_dotenv()

API_URL = "https://data.moenv.gov.tw/api/v2/aqx_p_432"
API_KEY = os.getenv("MOENV_API_KEY")

REGIONS = {
    "north": ("北部地區", ["基隆市", "臺北市", "新北市", "桃園市", "新竹市", "新竹縣", "宜蘭縣"]),
    "central": ("中部地區", ["苗栗縣", "臺中市", "彰化縣", "南投縣", "雲林縣"]),
    "south": ("南部地區", ["嘉義市", "嘉義縣", "臺南市", "高雄市", "屏東縣"]),
    "east_island": ("東部與離島", ["花蓮縣", "臺東縣", "澎湖縣", "金門縣", "連江縣"]),
}

logger = logging.getLogger(__name__)

_ORIG_REQ_GET = getattr(requests, "get", None)
_HTTP_SESSION = requests.Session() if hasattr(requests, "Session") else None


def _http_get(*args, **kwargs):
    if _HTTP_SESSION is not None and getattr(requests, "get", None) is _ORIG_REQ_GET:
        return _HTTP_SESSION.get(*args, **kwargs)
    return requests.get(*args, **kwargs)

_CACHE = {"ts": 0.0, "data": [], "stale": False}
_CACHE_LOCK = threading.Lock()
# One in-flight upstream fetch at a time. Threads that arrive while a fetch
# is running wait for it instead of starting a duplicate request.
_FETCH_LOCK = threading.Lock()
# Data is published hourly, so a 10 minute TTL is plenty and keeps the
# upstream request rate low even with many concurrent users.
CACHE_TTL = 600
STALE_MAX_AGE = 3 * 3600
# publishtime of the data last written to the disk snapshot. The snapshot is
# only rewritten when this changes, not on every successful fetch.
_LAST_SNAPSHOT_PUBTIME: str | None = None


def _get_api_key() -> str:
    return (os.getenv("MOENV_API_KEY") or API_KEY or "").strip()


def _snapshot_path() -> Path:
    custom = os.getenv("DATA_DIR", "").strip()
    base = Path(custom) if custom else Path(__file__).parent
    return base / "aqi_cache_snapshot.json"


def _snapshot_pubtime(data: list[dict]) -> str:
    return (data[0].get("publishtime") or "") if data else ""


def _save_disk_snapshot(ts: float, data: list[dict]) -> None:
    global _LAST_SNAPSHOT_PUBTIME
    pubtime = _snapshot_pubtime(data)
    # Skip the rewrite when the snapshot already holds this publish time.
    if pubtime and pubtime == _LAST_SNAPSHOT_PUBTIME and _snapshot_path().exists():
        return
    try:
        path = _snapshot_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"ts": ts, "data": data}, ensure_ascii=False)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)
        _LAST_SNAPSHOT_PUBTIME = pubtime
    except OSError:
        pass


def _load_disk_snapshot(max_age: float = STALE_MAX_AGE) -> tuple[float, list[dict]] | None:
    global _LAST_SNAPSHOT_PUBTIME
    path = _snapshot_path()
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        ts = float(raw.get("ts") or 0.0)
        data = raw.get("data")
        if not isinstance(data, list) or not data:
            return None
        if ts <= 0 or (time.time() - ts) >= max_age:
            return None
        _LAST_SNAPSHOT_PUBTIME = _snapshot_pubtime(data)
        return ts, data
    except (OSError, ValueError, TypeError):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def _to_num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _avg(vals):
    clean = [v for v in vals if v is not None]
    return round(sum(clean) / len(clean), 1) if clean else None


def _parse_record(r: dict) -> dict:
    return {
        "sitename": r.get("sitename") or "",
        "county": r.get("county") or "",
        "aqi": _to_num(r.get("aqi")),
        "pm25": _to_num(r.get("pm2.5")),
        "pm10": _to_num(r.get("pm10")),
        "o3": _to_num(r.get("o3")),
        "o3_8hr": _to_num(r.get("o3_8hr")),
        "no2": _to_num(r.get("no2")),
        "so2": _to_num(r.get("so2")),
        "co": _to_num(r.get("co")),
        "pollutant": (r.get("pollutant") or "").strip(),
        "status": (r.get("status") or "無資料").strip(),
        "wind_speed": _to_num(r.get("wind_speed")),
        "wind_direc": _to_num(r.get("wind_direc")),
        "lat": _to_num(r.get("latitude")),
        "lon": _to_num(r.get("longitude")),
        "publishtime": (r.get("publishtime") or "").strip(),
    }


def is_using_stale_cache() -> bool:
    return bool(_CACHE.get("stale"))


def get_cache_info() -> dict:
    data = _CACHE.get("data") or []
    ts = _CACHE.get("ts") or 0.0
    age = round(time.time() - ts, 1) if ts > 0 else None
    pubtime = data[0].get("publishtime", "") if data else ""
    return {
        "has_data": bool(data),
        "station_count": len(data),
        "age_sec": age,
        "ttl_sec": CACHE_TTL,
        "stale": bool(_CACHE.get("stale")),
        "publishtime": pubtime,
    }


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE["ts"] = 0.0
        _CACHE["data"] = []
        _CACHE["stale"] = False


def _cache_fresh(force: bool) -> list[dict] | None:
    """Return cached data if it is fresh, else None. Short lock only."""
    if force:
        return None
    with _CACHE_LOCK:
        if _CACHE["data"] and (time.time() - _CACHE["ts"] < CACHE_TTL):
            _CACHE["stale"] = False
            return _CACHE["data"]
    return None


def _store_fresh(ts: float, parsed: list[dict]) -> None:
    """Store a fresh fetch. Only the cache update holds the lock; the disk
    snapshot write and chart warm-up happen outside it."""
    with _CACHE_LOCK:
        _CACHE["ts"] = ts
        _CACHE["data"] = parsed
        _CACHE["stale"] = False
    _save_disk_snapshot(ts, parsed)
    _warm_shared_charts(parsed)


def _warm_shared_charts(parsed: list[dict]) -> None:
    """Pre-render the charts every user shares (overview, ranking) when the
    data actually changes, so the first user after a refresh gets a cache
    hit instead of paying the render cost. Never breaks the fetch."""
    try:
        from chart import warm_shared_charts

        warm_shared_charts(parsed)
    except Exception:
        logger.debug("圖表預渲染失敗（不影響空品快取）", exc_info=True)


def _stale_fallback() -> list[dict] | None:
    with _CACHE_LOCK:
        cached = list(_CACHE["data"]) if _CACHE["data"] else []
        cached_ts = _CACHE["ts"]
    if cached and (time.time() - cached_ts < STALE_MAX_AGE):
        with _CACHE_LOCK:
            _CACHE["stale"] = True
        return cached
    snap = _load_disk_snapshot(STALE_MAX_AGE)
    if snap is not None:
        snap_ts, snap_data = snap
        with _CACHE_LOCK:
            _CACHE["ts"] = snap_ts
            _CACHE["data"] = snap_data
            _CACHE["stale"] = True
        logger.warning("環境部 API 暫時無法連線，已自動改用本機磁碟快照降級服務（%d 站）", len(snap_data))
        return snap_data
    return None


def fetch_all(force: bool = False) -> list[dict]:
    fresh = _cache_fresh(force)
    if fresh is not None:
        return fresh
    api_key = _get_api_key()
    if not api_key:
        raise RuntimeError("找不到 MOENV_API_KEY，請檢查 .env 檔")

    entered_at = time.time()
    if not _FETCH_LOCK.acquire(blocking=False):
        # Another thread is already fetching: wait for it instead of
        # firing a duplicate upstream request, then use its result.
        wait_started = time.monotonic()
        for _ in range(300):
            time.sleep(0.1)
            with _CACHE_LOCK:
                if _CACHE["data"] and _CACHE["ts"] >= entered_at:
                    _CACHE["stale"] = False
                    return _CACHE["data"]
            if time.monotonic() - wait_started > 30:
                break
        fallback = _stale_fallback()
        if fallback is not None:
            return fallback
        raise requests.Timeout("環境部 API 回應逾時（另一請求仍在進行中）")

    try:
        # Re-check under the fetch lock: a previous fetch may have
        # refreshed the cache while we were waiting to acquire it.
        fresh = _cache_fresh(force)
        if fresh is not None:
            return fresh

        last_err = None
        backoff_delays = (0.6, 1.5)
        for attempt in range(3):
            try:
                resp = _http_get(
                    API_URL,
                    params={"api_key": api_key, "format": "JSON", "limit": 1000},
                    timeout=(4, 8),
                )
                resp.raise_for_status()
                raw = resp.json()
                records = raw["records"] if isinstance(raw, dict) else raw
                parsed = [_parse_record(r) for r in records]
                if parsed:
                    _store_fresh(time.time(), parsed)
                    return parsed
            except (requests.RequestException, ValueError) as exc:
                last_err = exc
                if attempt < len(backoff_delays):
                    time.sleep(backoff_delays[attempt])

        fallback = _stale_fallback()
        if fallback is not None:
            return fallback

        raise last_err or requests.Timeout("環境部 API 回應逾時")
    finally:
        _FETCH_LOCK.release()



def heal_moenv_api(force: bool = False) -> dict[str, object]:
    cache = get_cache_info()
    need_refresh = force or not cache["has_data"] or cache["stale"] or cache["age_sec"] is None or cache["age_sec"] > 1800
    if not need_refresh:
        return {
            "ok": True,
            "repaired": False,
            "detail": f"快取正常（{cache['station_count']} 站，{int(cache['age_sec'])} 秒前更新）",
            "action": "",
        }
    try:
        sites = fetch_all(force=True)
        if is_using_stale_cache():
            return {
                "ok": True,
                "repaired": True,
                "detail": "環境部 API 暫時無法連線",
                "action": f"已自動啟用快取／磁碟快照降級服務（{len(sites)} 站）",
            }
        return {
            "ok": True,
            "repaired": bool(cache["stale"] or not cache["has_data"]),
            "detail": f"環境部 API 即時拉取正常（{len(sites)} 站）",
            "action": "已重新拉取並刷新環境部即時快取" if (cache["stale"] or not cache["has_data"]) else "",
        }
    except Exception as exc:
        return {
            "ok": False,
            "repaired": False,
            "detail": f"環境部 API 刷新失敗：{exc}",
            "action": "已重試 3 次且無可用快照，請檢查 MOENV_API_KEY 或環境部服務狀態",
        }


def normalize_county(name: str) -> str:
    return name.strip().replace("台", "臺")


def query_with_all(user_input: str, force: bool = False):
    key = normalize_county(user_input)
    all_sites = fetch_all(force=force)
    if not key:
        return [], all_sites
    sites = [s for s in all_sites if key in s["county"]]
    if not sites:
        sites = [s for s in all_sites if key in s["sitename"]]
    return sites, all_sites


def query_county(user_input: str):
    sites, _ = query_with_all(user_input)
    return sites


def _haversine_km(lat1, lon1, lat2, lon2) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def find_nearest_stations(lat: float, lon: float, top_n: int = 3):
    all_sites = fetch_all()
    ranked = []
    for s in all_sites:
        if s["lat"] is not None and s["lon"] is not None:
            item = dict(s)
            item["distance_km"] = round(_haversine_km(lat, lon, s["lat"], s["lon"]), 1)
            ranked.append(item)
    ranked.sort(key=lambda x: x["distance_km"])
    return ranked[:top_n], all_sites


def aqi_level_info(aqi):
    if aqi is None:
        return "⚪", "無資料", "□□□□□"
    if aqi <= 50:
        return "🟢", "良好", "■□□□□"
    if aqi <= 100:
        return "🟡", "普通", "■■□□□"
    if aqi <= 150:
        return "🟠", "對敏感族群不健康", "■■■□□"
    if aqi <= 200:
        return "🔴", "對所有族群不健康", "■■■■□"
    if aqi <= 300:
        return "🟣", "非常不健康", "■■■■■"
    return "🟤", "危害", "■■■■■"


def wind_compass(deg) -> str:
    if deg is None:
        return "—"
    dirs = ["北", "北北東", "東北", "東北東", "東", "東南東", "東南", "南南東",
            "南", "南南西", "西南", "西南西", "西", "西北西", "西北", "北北西"]
    return dirs[int((deg + 11.25) // 22.5) % 16] + "風"


def dispersion_comment(sites: list[dict]) -> str:
    avg_ws = _avg([s["wind_speed"] for s in sites])
    if avg_ws is None:
        return "無風速資料"
    sample_dir = next((wind_compass(s["wind_direc"]) for s in sites if s["wind_direc"] is not None), "")
    if avg_ws < 1.5:
        cond = "弱風，擴散偏弱（易累積）"
    elif avg_ws < 4.0:
        cond = "微風，擴散普通"
    else:
        cond = "強風，利於擴散"
    return f"{sample_dir} {avg_ws} m/s｜{cond}".strip()


def pollutant_insight(sites: list[dict]) -> str:
    polls = [s["pollutant"] for s in sites if s["pollutant"]]
    if not polls:
        return "各項污染物濃度皆在低檔。"
    top = max(set(polls), key=polls.count)
    notes = {
        "細懸浮微粒": "主因 <b>PM2.5</b>，易深入肺泡，常見於弱風累積或交通排放。",
        "臭氧八小時": "主因 <b>O₃ 臭氧</b>，午後光化反應生成，避開中午至傍晚劇烈運動。",
        "臭氧": "主因 <b>O₃ 臭氧</b>，對呼吸道具刺激性，午後宜減少戶外劇烈活動。",
        "懸浮微粒": "主因 <b>PM10</b>，多與揚塵、乾燥風沙或施工相關。",
        "二氧化氮": "主因 <b>NO₂</b>，主要來自都會汽機車交通排放。",
    }
    return notes.get(top, f"主要指標污染物為 <b>{html.escape(top)}</b>。")


def _stars(score: int) -> str:
    score = max(1, min(5, score))
    return f"{score}/5"


def scenario_ratings(sites: list[dict]) -> dict:
    aqi = _avg([s["aqi"] for s in sites]) or 50
    pm25 = _avg([s["pm25"] for s in sites]) or 10
    pm10 = _avg([s["pm10"] for s in sites]) or 20
    o3 = _avg([s["o3"] for s in sites]) or 25
    no2 = _avg([s["no2"] for s in sites]) or 10
    ws = _avg([s["wind_speed"] for s in sites]) or 2.0

    run_s = 5 if aqi <= 40 and o3 < 50 else 4 if aqi <= 70 else 3 if aqi <= 100 else 2 if aqi <= 140 else 1
    run_txt = {5: "非常適合慢跑與球類運動", 4: "適合戶外運動，注意補充水分", 3: "可正常運動，敏感者縮短時間",
               2: "建議降低強度或改室內運動", 1: "不建議戶外劇烈運動"}[run_s]

    dry_s = 5 if pm10 <= 25 and pm25 <= 12 else 4 if pm10 <= 45 and pm25 <= 20 else 3 if pm10 <= 70 else 2 if pm10 <= 100 else 1
    dry_txt = {5: "空氣乾爽潔淨，放心晾曬", 4: "適合曬衣，不易沾附落塵", 3: "尚可晾曬，建議傍晚前收回",
               2: "懸浮微粒偏高，衣物易沾灰塵", 1: "建議改室內除濕烘乾"}[dry_s]

    allergy_s = 5 if pm25 <= 10 and no2 <= 15 else 4 if pm25 <= 18 and no2 <= 25 else 3 if pm25 <= 30 else 2 if pm25 <= 50 else 1
    allergy_txt = {5: "刺激物極低，敏弱族群安心外出", 4: "風險偏低，隨身備口罩即可", 3: "中度注意，通勤建議配戴口罩",
                   2: "刺激物偏高，建議戴醫療/N95 口罩", 1: "高風險，盡量留在室內並開清淨機"}[allergy_s]

    vent_s = 5 if aqi <= 50 and ws >= 1.5 else 4 if aqi <= 80 else 3 if aqi <= 110 else 2 if aqi <= 150 else 1
    vent_txt = {5: "開窗對流換氣效果極佳", 4: "可適度開窗保持室內空氣流通", 3: "短時間換氣即可，搭配清淨機",
                2: "減少開窗，室內開啟空氣清淨機", 1: "建議緊閉門窗並全力開啟清淨機"}[vent_s]

    return {
        "run": (run_s, _stars(run_s), run_txt),
        "dry": (dry_s, _stars(dry_s), dry_txt),
        "allergy": (allergy_s, _stars(allergy_s), allergy_txt),
        "vent": (vent_s, _stars(vent_s), vent_txt),
    }


def format_scenario_html(sites: list[dict]) -> str:
    county = html.escape(sites[0]["county"])
    pubtime = html.escape(sites[0]["publishtime"])
    r = scenario_ratings(sites)
    return "\n".join([
        f"<b>{county}｜生活情境指數</b>",
        f"更新時間：<code>{pubtime}</code>",
        "<blockquote>"
        f"<b>戶外運動</b>　<code>{r['run'][1]}</code>\n　{r['run'][2]}\n\n"
        f"<b>陽台曬衣</b>　<code>{r['dry'][1]}</code>\n　{r['dry'][2]}\n\n"
        f"<b>過敏友善</b>　<code>{r['allergy'][1]}</code>\n　{r['allergy'][2]}\n\n"
        f"<b>開窗通風</b>　<code>{r['vent'][1]}</code>\n　{r['vent'][2]}"
        "</blockquote>",
        f"<b>氣象擴散</b>：{dispersion_comment(sites)}",
    ])


def format_county_html(sites: list[dict], all_sites: list[dict]) -> str:
    county = html.escape(sites[0]["county"])
    pubtime = html.escape(sites[0]["publishtime"])
    ordered = sorted(sites, key=lambda x: (x["aqi"] is not None, x["aqi"] or -1), reverse=True)

    aqis = [s["aqi"] for s in ordered if s["aqi"] is not None]
    worst = max(aqis) if aqis else None
    avg_c = _avg(aqis)
    tw_avg = _avg([s["aqi"] for s in all_sites])

    dot, level, bar = aqi_level_info(worst)
    diff_str = ""
    if avg_c is not None and tw_avg is not None:
        diff = round(avg_c - tw_avg, 1)
        diff_str = f"（較全臺均值 {'+' if diff > 0 else ''}{diff}）"

    lines = [
        f"<b>{county}｜即時空品監測（{len(ordered)} 站）</b>",
        f"更新時間：<code>{pubtime}</code>",
        f"{dot} <b>{level}</b> {bar}　均 AQI <b>{avg_c if avg_c is not None else '—'}</b>{diff_str}",
        "",
    ]

    display_sites = ordered if len(ordered) <= 8 else (ordered[:5] + [None] + ordered[-2:])
    for s in display_sites:
        if s is None:
            lines.append(f"　⋮ <i>其餘 {len(ordered) - 7} 站請見上方圖表或點「細部監測」</i>")
            continue
        s_dot, _, _ = aqi_level_info(s["aqi"])
        aqi_s = "—" if s["aqi"] is None else f"{int(s['aqi']):>3}"
        pm_s = "—" if s["pm25"] is None else f"{int(s['pm25']):>2}"
        lines.append(f"{s_dot} <b>{html.escape(s['sitename'])}</b>　<code>AQI {aqi_s}</code>｜<code>PM2.5 {pm_s}</code>")

    r = scenario_ratings(ordered)
    lines += [
        "",
        "<blockquote>"
        f"<b>擴散</b>：{dispersion_comment(ordered)}\n"
        f"<b>診斷</b>：{pollutant_insight(ordered)}\n"
        f"運動 <code>{r['run'][1]}</code>｜曬衣 <code>{r['dry'][1]}</code>"
        "</blockquote>",
    ]
    return "\n".join(lines)


def format_detail_html(sites: list[dict]) -> str:
    county = html.escape(sites[0]["county"])
    pubtime = html.escape(sites[0]["publishtime"])
    lines = [
        f"<b>{county}｜完整 6 項污染物與風場</b>",
        f"更新時間：<code>{pubtime}</code>",
    ]
    for s in sites:
        fmt = lambda v: "—" if v is None else f"{v:g}"
        wind = f"{wind_compass(s['wind_direc'])} {fmt(s['wind_speed'])} m/s"
        poll = html.escape(s["pollutant"] or "無明顯超標")
        lines.append(
            f"<blockquote>"
            f"<b>{html.escape(s['sitename'])}</b>（主污染物：{poll}）\n"
            f"<code>PM2.5 {fmt(s['pm25']):>4}</code>｜<code>PM10 {fmt(s['pm10']):>4}</code>｜<code>O₃ {fmt(s['o3']):>4}</code>\n"
            f"<code>NO₂   {fmt(s['no2']):>4}</code>｜<code>SO₂  {fmt(s['so2']):>4}</code>｜<code>CO {fmt(s['co']):>4}</code>\n"
            f"風場：{wind}"
            f"</blockquote>"
        )
    return "\n".join(lines)


def format_nearest_html(nearest: list[dict]) -> str:
    best = nearest[0]
    dot, level, bar = aqi_level_info(best["aqi"])
    r = scenario_ratings(nearest)
    lines = [
        "<b>GPS 定位｜最近的 3 座測站</b>",
        f"更新時間：<code>{html.escape(best['publishtime'])}</code>",
        f"{dot} 最近 <b>{html.escape(best['county'])} {html.escape(best['sitename'])}</b>（約 <b>{best['distance_km']} km</b>）",
        f"　評級：<b>{level}</b> {bar}",
        "",
    ]
    for s in nearest:
        s_dot, _, _ = aqi_level_info(s["aqi"])
        aqi_s = "—" if s["aqi"] is None else int(s["aqi"])
        pm_s = "—" if s["pm25"] is None else int(s["pm25"])
        lines.append(
            f"{s_dot} <b>{html.escape(s['sitename'])}</b>（{s['distance_km']} km）"
            f"<code>AQI {aqi_s}</code>｜<code>PM2.5 {pm_s}</code>"
        )
    lines += [
        "",
        "<blockquote>"
        f"{pollutant_insight(nearest)}\n"
        f"運動 <code>{r['run'][1]}</code>｜過敏友善 <code>{r['allergy'][1]}</code>"
        "</blockquote>",
    ]
    return "\n".join(lines)


def format_rank_html(all_sites: list[dict]) -> str:
    valid = sorted([s for s in all_sites if s["aqi"] is not None], key=lambda x: x["aqi"])
    best5 = valid[:5]
    worst5 = valid[-5:][::-1]
    avg_aqi = _avg([s["aqi"] for s in valid])
    pubtime = html.escape(valid[0]["publishtime"]) if valid else ""

    lines = [
        "<b>全臺即時空氣品質紅黑榜</b>",
        f"更新時間：<code>{pubtime}</code>｜全臺 {len(valid)} 站均 AQI <b>{avg_aqi}</b>",
        "",
        "<blockquote><b>空氣最佳 Top 5</b>",
    ]
    for i, s in enumerate(best5, 1):
        pm = int(s["pm25"]) if s["pm25"] is not None else "—"
        lines.append(f"{i}. 🟢 <b>{html.escape(s['county'][:2])}·{html.escape(s['sitename'])}</b>　<code>AQI {int(s['aqi']):>2}</code>｜<code>PM2.5 {pm}</code>")
    lines.append("</blockquote>")

    lines.append("<blockquote><b>空氣最差 Top 5</b>")
    for i, s in enumerate(worst5, 1):
        dot, _, _ = aqi_level_info(s["aqi"])
        pm = int(s["pm25"]) if s["pm25"] is not None else "—"
        lines.append(f"{i}. {dot} <b>{html.escape(s['county'][:2])}·{html.escape(s['sitename'])}</b>　<code>AQI {int(s['aqi']):>2}</code>｜<code>PM2.5 {pm}</code>")
    lines.append("</blockquote>")
    return "\n".join(lines)


def format_compare_html(sites_a: list[dict], sites_b: list[dict]) -> str:
    ca, cb = html.escape(sites_a[0]["county"]), html.escape(sites_b[0]["county"])
    pubtime = html.escape(sites_a[0]["publishtime"])
    aqi_a, aqi_b = _avg([s["aqi"] for s in sites_a]) or 0, _avg([s["aqi"] for s in sites_b]) or 0
    pm_a, pm_b = _avg([s["pm25"] for s in sites_a]) or 0, _avg([s["pm25"] for s in sites_b]) or 0
    o3_a, o3_b = _avg([s["o3"] for s in sites_a]) or 0, _avg([s["o3"] for s in sites_b]) or 0

    if abs(aqi_a - aqi_b) < 0.5:
        verdict = f"<b>{ca}</b> 與 <b>{cb}</b> 目前空氣品質相當。"
    elif aqi_a < aqi_b:
        verdict = f"<b>{ca}</b> 空氣較佳（平均 AQI 低 <b>{round(aqi_b - aqi_a, 1)}</b> 點）"
    else:
        verdict = f"<b>{cb}</b> 空氣較佳（平均 AQI 低 <b>{round(aqi_a - aqi_b, 1)}</b> 點）"

    da, la, _ = aqi_level_info(aqi_a)
    db, lb, _ = aqi_level_info(aqi_b)
    return "\n".join([
        f"<b>雙城空品對比｜{ca} vs {cb}</b>",
        f"更新時間：<code>{pubtime}</code>",
        verdict,
        "",
        "<blockquote>"
        f"{da} <b>{ca}</b>（{la}｜{len(sites_a)} 站）\n"
        f"　<code>AQI {aqi_a:>4}</code>｜<code>PM2.5 {pm_a:>4}</code>｜<code>O₃ {o3_a:>4}</code>\n"
        f"　風場：{dispersion_comment(sites_a)}\n\n"
        f"{db} <b>{cb}</b>（{lb}｜{len(sites_b)} 站）\n"
        f"　<code>AQI {aqi_b:>4}</code>｜<code>PM2.5 {pm_b:>4}</code>｜<code>O₃ {o3_b:>4}</code>\n"
        f"　風場：{dispersion_comment(sites_b)}"
        "</blockquote>",
    ])


def get_county_summary(all_sites: list[dict]) -> list[dict]:
    groups = {}
    for s in all_sites:
        groups.setdefault(s["county"], []).append(s)
    rows = []
    for county, slist in groups.items():
        aqi = _avg([x["aqi"] for x in slist])
        pm = _avg([x["pm25"] for x in slist])
        if aqi is not None:
            rows.append({"county": county, "aqi": aqi, "pm25": pm or 0, "count": len(slist)})
    rows.sort(key=lambda x: x["aqi"], reverse=True)
    return rows


def format_overview_html(all_sites: list[dict]) -> str:
    rows = get_county_summary(all_sites)
    avg_tw = _avg([r["aqi"] for r in rows])
    good = sum(1 for r in rows if r["aqi"] <= 50)
    mod = sum(1 for r in rows if 50 < r["aqi"] <= 100)
    bad = sum(1 for r in rows if r["aqi"] > 100)
    pubtime = html.escape(all_sites[0]["publishtime"]) if all_sites else ""
    return "\n".join([
        "<b>全臺 22 縣市即時空品總覽</b>",
        f"更新時間：<code>{pubtime}</code>",
        "<blockquote>"
        f"全臺縣市均 AQI：<b>{avg_tw}</b>\n"
        f"🟢 良好：<b>{good}</b> 縣市　🟡 普通：<b>{mod}</b> 縣市　🟠+ 警示：<b>{bad}</b> 縣市\n"
        f"最佳縣市：<b>{html.escape(rows[-1]['county'])}</b>（AQI {rows[-1]['aqi']}）\n"
        f"最高縣市：<b>{html.escape(rows[0]['county'])}</b>（AQI {rows[0]['aqi']}）"
        "</blockquote>",
        "直接輸入縣市名稱或點選下方按鈕查看各測站資訊。",
    ])


def format_favorites_html(fav_counties: list[str], all_sites: list[dict]) -> str:
    pubtime = html.escape(all_sites[0]["publishtime"]) if all_sites else ""
    lines = [
        "<b>我的關注縣市即時總覽</b>",
        f"更新時間：<code>{pubtime}</code>",
        "<blockquote>",
    ]
    for c in fav_counties:
        slist = [s for s in all_sites if s["county"] == c]
        if not slist:
            continue
        avg_a = _avg([s["aqi"] for s in slist])
        avg_p = _avg([s["pm25"] for s in slist])
        dot, level, _ = aqi_level_info(avg_a)
        lines.append(f"{dot} <b>{html.escape(c)}</b>（{level}）　<code>AQI {avg_a}</code>｜<code>PM2.5 {avg_p}</code>")
    lines.append("</blockquote>")
    lines.append("點選下方按鈕開啟對應縣市儀表板：")
    return "\n".join(lines)


POLLUTANTS = {
    "pm25": {
        "name": "PM2.5 細懸浮微粒",
        "short": "PM2.5",
        "unit": "μg/m³",
        "thresholds": (15.4, 35.4, 54.4),
        "desc": "粒徑小於 2.5 微米，易深入肺泡與血管，主要來自汽機車、工業排放與境內外傳輸。",
    },
    "pm10": {
        "name": "PM10 懸浮微粒",
        "short": "PM10",
        "unit": "μg/m³",
        "thresholds": (50.0, 100.0, 254.0),
        "desc": "包含揚塵、沙塵暴與道路微粒，濃度高時易引起呼吸道與眼睛不適。",
    },
    "o3": {
        "name": "O₃ 臭氧（小時值）",
        "short": "O₃",
        "unit": "ppb",
        "thresholds": (54.0, 70.0, 85.0),
        "desc": "由氮氧化物與揮發性有機物經日照光化反應生成，午後晴朗時濃度常偏高。",
    },
    "no2": {
        "name": "NO₂ 二氧化氮",
        "short": "NO₂",
        "unit": "ppb",
        "thresholds": (53.0, 100.0, 360.0),
        "desc": "主要來自汽機車與燃燒排放，會刺激呼吸道並促使臭氧生成。",
    },
    "so2": {
        "name": "SO₂ 二氧化硫",
        "short": "SO₂",
        "unit": "ppb",
        "thresholds": (35.0, 75.0, 185.0),
        "desc": "主要來自石化、工業鍋爐與含硫燃料燃燒，高濃度會刺激氣管。",
    },
    "co": {
        "name": "CO 一氧化碳",
        "short": "CO",
        "unit": "ppm",
        "thresholds": (4.4, 9.4, 12.4),
        "desc": "來自燃料不完全燃燒（如車流尖峰路段），會降低血液攜氧能力。",
    },
}

_POLLUTANT_ALIASES = {
    "pm25": "pm25", "pm2.5": "pm25", "細懸浮微粒": "pm25",
    "pm10": "pm10", "懸浮微粒": "pm10",
    "o3": "o3", "o₃": "o3", "臭氧": "o3",
    "no2": "no2", "no₂": "no2", "二氧化氮": "no2",
    "so2": "so2", "so₂": "so2", "二氧化硫": "so2",
    "co": "co", "一氧化碳": "co",
}


def normalize_pollutant(text: str) -> str | None:
    cleaned = text.strip().lower().replace(" ", "")
    return _POLLUTANT_ALIASES.get(cleaned)


def pollutant_color(pol_key: str, val: float | None) -> str:
    if val is None:
        return "#64748b"
    t1, t2, t3 = POLLUTANTS[pol_key]["thresholds"]
    if val <= t1:
        return "#22c55e"
    if val <= t2:
        return "#eab308"
    if val <= t3:
        return "#f97316"
    return "#ef4444"


def format_pollutant_html(
    pol_key: str,
    all_sites: list[dict],
    county_sites: list[dict] | None = None,
    station: dict | None = None,
) -> str:
    meta = POLLUTANTS[pol_key]
    unit = meta["unit"]
    pubtime = html.escape(all_sites[0]["publishtime"]) if all_sites else ""
    tw_vals = [s[pol_key] for s in all_sites if s.get(pol_key) is not None]
    tw_avg = _avg(tw_vals)

    if station is not None:
        county = station["county"]
        same_county = [s[pol_key] for s in all_sites if s["county"] == county and s.get(pol_key) is not None]
        c_avg = _avg(same_county)
        val = station.get(pol_key)
        val_txt = f"{val:g} {unit}" if val is not None else "無資料"
        return "\n".join([
            f"<b>{html.escape(county)}·{html.escape(station['sitename'])} — {meta['name']}</b>",
            f"更新時間：<code>{pubtime}</code>",
            "<blockquote>"
            f"本測站數值：<b>{val_txt}</b>（{html.escape(station['status'])}）\n"
            f"{html.escape(county)}平均：<b>{c_avg if c_avg is not None else '無'} {unit}</b>　｜　全臺平均：<b>{tw_avg if tw_avg is not None else '無'} {unit}</b>\n"
            f"{meta['desc']}"
            "</blockquote>",
        ])

    if county_sites:
        county = html.escape(county_sites[0]["county"])
        valid = sorted(
            [s for s in county_sites if s.get(pol_key) is not None],
            key=lambda s: s[pol_key],
            reverse=True,
        )
        c_avg = _avg([s[pol_key] for s in valid])
        rows = "\n".join(
            f"• <b>{html.escape(s['sitename'])}</b>：<code>{s[pol_key]:g} {unit}</code>（{html.escape(s['status'])}）"
            for s in valid[:8]
        ) or "<i>此縣市目前無該污染物讀數</i>"
        return "\n".join([
            f"<b>{county} — {meta['name']}</b>",
            f"更新時間：<code>{pubtime}</code>",
            "<blockquote>"
            f"縣市平均：<b>{c_avg if c_avg is not None else '無'} {unit}</b>　｜　全臺平均：<b>{tw_avg if tw_avg is not None else '無'} {unit}</b>\n"
            f"{meta['desc']}"
            "</blockquote>",
            f"<blockquote>{rows}</blockquote>",
        ])

    valid_all = sorted(
        [s for s in all_sites if s.get(pol_key) is not None],
        key=lambda s: s[pol_key],
        reverse=True,
    )
    top_lines = "\n".join(
        f"{i}. <b>{html.escape(s['county'])}·{html.escape(s['sitename'])}</b>：<code>{s[pol_key]:g} {unit}</code>"
        for i, s in enumerate(valid_all[:5], start=1)
    ) or "<i>目前無有效資料</i>"
    low_lines = "\n".join(
        f"{i}. <b>{html.escape(s['county'])}·{html.escape(s['sitename'])}</b>：<code>{s[pol_key]:g} {unit}</code>"
        for i, s in enumerate(valid_all[-3:][::-1], start=1)
    ) or "<i>目前無有效資料</i>"
    return "\n".join([
        f"<b>全臺即時 {meta['name']} 監測</b>",
        f"更新時間：<code>{pubtime}</code>　｜　全臺平均：<b>{tw_avg if tw_avg is not None else '無'} {unit}</b>",
        f"<blockquote>{meta['desc']}</blockquote>",
        f"<b>濃度最高 Top 5</b>\n<blockquote>{top_lines}</blockquote>",
        f"<b>濃度最低 Top 3</b>\n<blockquote>{low_lines}</blockquote>",
    ])


# ---------------------------------------------------------------------------
# NEW INTERFACE (v2) — active path, wired in from bot.py.
# Shared style for every result screen:
#   * header first: AQI / level up front, then one shared updated-time line
#   * AQI_LEGEND on ranking / overview / compare / county screens
#   * one shared empty-state wording everywhere
# Legacy format_*_html functions above are kept intact; delete them only
# after the new interface is confirmed.
# ---------------------------------------------------------------------------

AQI_LEGEND = "🟢 良好　🟡 普通　🟠 敏感族群　🔴 不健康　🟣 非常不健康　🟤 危害"


def _updated_line_v2(pubtime: str) -> str:
    return f"更新時間：<code>{html.escape(pubtime or '')}</code>　資料來源：環境部"


def _empty_state_v2(action: str = "按「馬上更新」再查一次") -> str:
    return f"<i>現在查不到資料，晚點再試一次，或{action}。</i>"


def format_scenario_html_v2(sites: list[dict]) -> str:
    county = html.escape(sites[0]["county"])
    pubtime = sites[0]["publishtime"]
    r = scenario_ratings(sites)
    return "\n".join([
        f"<b>{county}｜今天適合做什麼</b>",
        _updated_line_v2(pubtime),
        "<blockquote>"
        f"<b>出門運動</b>　<code>{r['run'][1]}</code>\n　{r['run'][2]}\n\n"
        f"<b>曬衣服</b>　<code>{r['dry'][1]}</code>\n　{r['dry'][2]}\n\n"
        f"<b>過敏的人</b>　<code>{r['allergy'][1]}</code>\n　{r['allergy'][2]}\n\n"
        f"<b>開窗戶</b>　<code>{r['vent'][1]}</code>\n　{r['vent'][2]}"
        "</blockquote>",
        f"<b>風怎麼吹</b>：{dispersion_comment(sites)}",
        f"<i>AQI 分級：{AQI_LEGEND}</i>",
    ])


def format_county_html_v2(sites: list[dict], all_sites: list[dict]) -> str:
    county = html.escape(sites[0]["county"])
    pubtime = sites[0]["publishtime"]
    ordered = sorted(sites, key=lambda x: (x["aqi"] is not None, x["aqi"] or -1), reverse=True)

    aqis = [s["aqi"] for s in ordered if s["aqi"] is not None]
    worst = max(aqis) if aqis else None
    avg_c = _avg(aqis)
    tw_avg = _avg([s["aqi"] for s in all_sites])

    dot, level, bar = aqi_level_info(worst)
    diff_str = ""
    if avg_c is not None and tw_avg is not None:
        diff = round(avg_c - tw_avg, 1)
        diff_str = f"（較全臺均值 {'+' if diff > 0 else ''}{diff}）"

    lines = [
        f"<b>{county}｜現在空氣怎麼樣（{len(ordered)} 站）</b>",
        f"{dot} <b>{level}</b> {bar}　均 AQI <b>{avg_c if avg_c is not None else '—'}</b>{diff_str}",
        _updated_line_v2(pubtime),
    ]
    if not aqis:
        lines.append(_empty_state_v2())
        return "\n".join(lines)
    lines.append("")

    display_sites = ordered if len(ordered) <= 8 else (ordered[:5] + [None] + ordered[-2:])
    for s in display_sites:
        if s is None:
            lines.append(f"　⋮ <i>剩下 {len(ordered) - 7} 站在上面那張圖，或點「看詳細污染物跟風」</i>")
            continue
        s_dot, _, _ = aqi_level_info(s["aqi"])
        aqi_s = "—" if s["aqi"] is None else f"{int(s['aqi']):>3}"
        pm_s = "—" if s["pm25"] is None else f"{int(s['pm25']):>2}"
        lines.append(f"{s_dot} <b>{html.escape(s['sitename'])}</b>　<code>AQI {aqi_s}</code>｜<code>PM2.5 {pm_s}</code>")

    r = scenario_ratings(ordered)
    lines += [
        "",
        "<blockquote>"
        f"<b>風怎麼吹</b>：{dispersion_comment(ordered)}\n"
        f"<b>主要原因</b>：{pollutant_insight(ordered)}\n"
        f"出門出門運動 <code>{r['run'][1]}</code>｜曬衣服 <code>{r['dry'][1]}</code>"
        "</blockquote>",
        f"<i>AQI 分級：{AQI_LEGEND}</i>",
    ]
    return "\n".join(lines)


def format_detail_html_v2(sites: list[dict]) -> str:
    county = html.escape(sites[0]["county"])
    pubtime = sites[0]["publishtime"]
    lines = [
        f"<b>{county}｜6 種污染物跟風，全部列給你</b>",
        _updated_line_v2(pubtime),
    ]
    if not sites:
        lines.append(_empty_state_v2())
        return "\n".join(lines)
    for s in sites:
        fmt = lambda v: "—" if v is None else f"{v:g}"
        wind = f"{wind_compass(s['wind_direc'])} {fmt(s['wind_speed'])} m/s"
        poll = html.escape(s["pollutant"] or "無明顯超標")
        lines.append(
            f"<blockquote>"
            f"<b>{html.escape(s['sitename'])}</b>（主污染物：{poll}）\n"
            f"<code>PM2.5 {fmt(s['pm25']):>4}</code>｜<code>PM10 {fmt(s['pm10']):>4}</code>｜<code>O₃ {fmt(s['o3']):>4}</code>\n"
            f"<code>NO₂   {fmt(s['no2']):>4}</code>｜<code>SO₂  {fmt(s['so2']):>4}</code>｜<code>CO {fmt(s['co']):>4}</code>\n"
            f"風場：{wind}"
            f"</blockquote>"
        )
    return "\n".join(lines)


def format_nearest_html_v2(nearest: list[dict]) -> str:
    if not nearest:
        return "\n".join([
            "<b>離你最近的 3 座測站</b>",
            _empty_state_v2("先確認有沒有傳定位，或直接打縣市名字來查"),
        ])
    best = nearest[0]
    dot, level, bar = aqi_level_info(best["aqi"])
    r = scenario_ratings(nearest)
    lines = [
        "<b>離你最近的 3 座測站</b>",
        f"{dot} 最近的是 <b>{html.escape(best['county'])} {html.escape(best['sitename'])}</b>（約 <b>{best['distance_km']} km</b>）",
        f"　等級：<b>{level}</b> {bar}",
        _updated_line_v2(best["publishtime"]),
        "",
    ]
    for s in nearest:
        s_dot, _, _ = aqi_level_info(s["aqi"])
        aqi_s = "—" if s["aqi"] is None else int(s["aqi"])
        pm_s = "—" if s["pm25"] is None else int(s["pm25"])
        lines.append(
            f"{s_dot} <b>{html.escape(s['sitename'])}</b>（{s['distance_km']} km）"
            f"<code>AQI {aqi_s}</code>｜<code>PM2.5 {pm_s}</code>"
        )
    lines += [
        "",
        "<blockquote>"
        f"{pollutant_insight(nearest)}\n"
        f"出門出門運動 <code>{r['run'][1]}</code>｜過敏的人 <code>{r['allergy'][1]}</code>"
        "</blockquote>",
        f"<i>AQI 分級：{AQI_LEGEND}</i>",
    ]
    return "\n".join(lines)


def format_rank_html_v2(all_sites: list[dict]) -> str:
    valid = sorted([s for s in all_sites if s["aqi"] is not None], key=lambda x: x["aqi"])
    pubtime = valid[0]["publishtime"] if valid else ""
    avg_aqi = _avg([s["aqi"] for s in valid])
    lines = [
        "<b>全臺空氣最好跟最差的前五名</b>",
        _updated_line_v2(pubtime),
        f"全臺 {len(valid)} 站，平均 AQI <b>{avg_aqi if avg_aqi is not None else '—'}</b>",
        f"<i>AQI 分級：{AQI_LEGEND}</i>",
        "",
    ]
    if not valid:
        lines.append(_empty_state_v2())
        return "\n".join(lines)
    best5 = valid[:5]
    worst5 = valid[-5:][::-1]
    lines.append("<blockquote><b>空氣最好的前 5 名</b>")
    for i, s in enumerate(best5, 1):
        pm = int(s["pm25"]) if s["pm25"] is not None else "—"
        lines.append(f"{i}. 🟢 <b>{html.escape(s['county'][:2])}·{html.escape(s['sitename'])}</b>　<code>AQI {int(s['aqi']):>2}</code>｜<code>PM2.5 {pm}</code>")
    lines.append("</blockquote>")

    lines.append("<blockquote><b>空氣最差的前 5 名</b>")
    for i, s in enumerate(worst5, 1):
        dot, _, _ = aqi_level_info(s["aqi"])
        pm = int(s["pm25"]) if s["pm25"] is not None else "—"
        lines.append(f"{i}. {dot} <b>{html.escape(s['county'][:2])}·{html.escape(s['sitename'])}</b>　<code>AQI {int(s['aqi']):>2}</code>｜<code>PM2.5 {pm}</code>")
    lines.append("</blockquote>")
    return "\n".join(lines)


def format_compare_html_v2(sites_a: list[dict], sites_b: list[dict]) -> str:
    ca, cb = html.escape(sites_a[0]["county"]), html.escape(sites_b[0]["county"])
    pubtime = sites_a[0]["publishtime"]
    aqi_a, aqi_b = _avg([s["aqi"] for s in sites_a]) or 0, _avg([s["aqi"] for s in sites_b]) or 0
    pm_a, pm_b = _avg([s["pm25"] for s in sites_a]) or 0, _avg([s["pm25"] for s in sites_b]) or 0
    o3_a, o3_b = _avg([s["o3"] for s in sites_a]) or 0, _avg([s["o3"] for s in sites_b]) or 0

    if abs(aqi_a - aqi_b) < 0.5:
        verdict = f"<b>{ca}</b> 與 <b>{cb}</b> 現在兩個地方空氣差不多。"
    elif aqi_a < aqi_b:
        verdict = f"<b>{ca}</b> 空氣比較好（平均 AQI 低了 <b>{round(aqi_b - aqi_a, 1)}</b> 點）"
    else:
        verdict = f"<b>{cb}</b> 空氣比較好（平均 AQI 低了 <b>{round(aqi_a - aqi_b, 1)}</b> 點）"

    da, la, _ = aqi_level_info(aqi_a)
    db, lb, _ = aqi_level_info(aqi_b)
    return "\n".join([
        f"<b>雙城比一比｜{ca} vs {cb}</b>",
        verdict,
        _updated_line_v2(pubtime),
        "",
        "<blockquote>"
        f"{da} <b>{ca}</b>（{la}｜{len(sites_a)} 站）\n"
        f"　<code>AQI {aqi_a:>4}</code>｜<code>PM2.5 {pm_a:>4}</code>｜<code>O₃ {o3_a:>4}</code>\n"
        f"　風場：{dispersion_comment(sites_a)}\n\n"
        f"{db} <b>{cb}</b>（{lb}｜{len(sites_b)} 站）\n"
        f"　<code>AQI {aqi_b:>4}</code>｜<code>PM2.5 {pm_b:>4}</code>｜<code>O₃ {o3_b:>4}</code>\n"
        f"　風場：{dispersion_comment(sites_b)}"
        "</blockquote>",
        f"<i>AQI 分級：{AQI_LEGEND}</i>",
    ])


def format_overview_html_v2(all_sites: list[dict]) -> str:
    rows = get_county_summary(all_sites)
    avg_tw = _avg([r["aqi"] for r in rows])
    good = sum(1 for r in rows if r["aqi"] <= 50)
    mod = sum(1 for r in rows if 50 < r["aqi"] <= 100)
    bad = sum(1 for r in rows if r["aqi"] > 100)
    pubtime = all_sites[0]["publishtime"] if all_sites else ""
    lines = [
        "<b>全臺 22 個縣市，現在空氣怎麼樣</b>",
        _updated_line_v2(pubtime),
        f"全臺平均 AQI：<b>{avg_tw}</b>",
        f"<i>AQI 分級：{AQI_LEGEND}</i>",
    ]
    if not rows:
        lines.append(_empty_state_v2())
        return "\n".join(lines)
    lines += [
        "<blockquote>"
        f"🟢 良好：<b>{good}</b> 縣市　🟡 普通：<b>{mod}</b> 縣市　🟠+ 警示：<b>{bad}</b> 縣市\n"
        f"空氣最好的縣市：<b>{html.escape(rows[-1]['county'])}</b>（AQI {rows[-1]['aqi']}）\n"
        f"AQI 最高的縣市：<b>{html.escape(rows[0]['county'])}</b>（AQI {rows[0]['aqi']}）"
        "</blockquote>",
        "直接打縣市名字，或點下面的按鈕看各個測站。",
    ]
    return "\n".join(lines)


def format_favorites_html_v2(fav_counties: list[str], all_sites: list[dict]) -> str:
    pubtime = all_sites[0]["publishtime"] if all_sites else ""
    lines = [
        "<b>我關注的縣市，現在怎麼樣</b>",
        _updated_line_v2(pubtime),
        "<blockquote>",
    ]
    shown = 0
    for c in fav_counties:
        slist = [s for s in all_sites if s["county"] == c]
        if not slist:
            lines.append(f"<b>{html.escape(c)}</b>　{_empty_state_v2()}")
            continue
        shown += 1
        avg_a = _avg([s["aqi"] for s in slist])
        avg_p = _avg([s["pm25"] for s in slist])
        dot, level, _ = aqi_level_info(avg_a)
        lines.append(f"{dot} <b>{html.escape(c)}</b>（{level}）　<code>AQI {avg_a}</code>｜<code>PM2.5 {avg_p}</code>")
    lines.append("</blockquote>")
    if shown == 0:
        lines.append(_empty_state_v2())
    lines.append("點下面的按鈕，就能看那個縣市的詳細狀況：")
    return "\n".join(lines)


def format_pollutant_html_v2(
    pol_key: str,
    all_sites: list[dict],
    county_sites: list[dict] | None = None,
    station: dict | None = None,
) -> str:
    meta = POLLUTANTS[pol_key]
    unit = meta["unit"]
    pubtime = all_sites[0]["publishtime"] if all_sites else ""
    tw_vals = [s[pol_key] for s in all_sites if s.get(pol_key) is not None]
    tw_avg = _avg(tw_vals)

    if station is not None:
        county = station["county"]
        same_county = [s[pol_key] for s in all_sites if s["county"] == county and s.get(pol_key) is not None]
        c_avg = _avg(same_county)
        val = station.get(pol_key)
        val_txt = f"{val:g} {unit}" if val is not None else "無資料"
        return "\n".join([
            f"<b>{html.escape(county)}·{html.escape(station['sitename'])} — {meta['name']}</b>",
            _updated_line_v2(pubtime),
            "<blockquote>"
            f"這座測站現在是：<b>{val_txt}</b>（{html.escape(station['status'])}）\n"
            f"{html.escape(county)}平均：<b>{c_avg if c_avg is not None else '無'} {unit}</b>　｜　全臺平均：<b>{tw_avg if tw_avg is not None else '無'} {unit}</b>\n"
            f"{meta['desc']}"
            "</blockquote>",
        ])

    if county_sites:
        county = html.escape(county_sites[0]["county"])
        valid = sorted(
            [s for s in county_sites if s.get(pol_key) is not None],
            key=lambda s: s[pol_key],
            reverse=True,
        )
        c_avg = _avg([s[pol_key] for s in valid])
        rows = "\n".join(
            f"• <b>{html.escape(s['sitename'])}</b>：<code>{s[pol_key]:g} {unit}</code>（{html.escape(s['status'])}）"
            for s in valid[:8]
        ) or _empty_state_v2()
        return "\n".join([
            f"<b>{county} — {meta['name']}</b>",
            _updated_line_v2(pubtime),
            "<blockquote>"
            f"這個這個縣市平均：<b>{c_avg if c_avg is not None else '無'} {unit}</b>　｜　全臺平均：<b>{tw_avg if tw_avg is not None else '無'} {unit}</b>\n"
            f"{meta['desc']}"
            "</blockquote>",
            f"<blockquote>{rows}</blockquote>",
        ])

    valid_all = sorted(
        [s for s in all_sites if s.get(pol_key) is not None],
        key=lambda s: s[pol_key],
        reverse=True,
    )
    top_lines = "\n".join(
        f"{i}. <b>{html.escape(s['county'])}·{html.escape(s['sitename'])}</b>：<code>{s[pol_key]:g} {unit}</code>"
        for i, s in enumerate(valid_all[:5], start=1)
    ) or _empty_state_v2()
    low_lines = "\n".join(
        f"{i}. <b>{html.escape(s['county'])}·{html.escape(s['sitename'])}</b>：<code>{s[pol_key]:g} {unit}</code>"
        for i, s in enumerate(valid_all[-3:][::-1], start=1)
    ) or _empty_state_v2()
    return "\n".join([
        f"<b>全臺 {meta['name']} 監測</b>",
        _updated_line_v2(pubtime),
        f"全臺平均：<b>{tw_avg if tw_avg is not None else '無'} {unit}</b>",
        f"<blockquote>{meta['desc']}</blockquote>",
        f"<b>濃度最高的前 5 名</b>\n<blockquote>{top_lines}</blockquote>",
        f"<b>濃度最低的前 3 名</b>\n<blockquote>{low_lines}</blockquote>",
    ])

