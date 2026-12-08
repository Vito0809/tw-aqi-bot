import logging
import os
import threading
import time

import requests

from aqi_api import REGIONS, fetch_all, get_county_summary, normalize_county
from monitor import report_issue

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.groq.com/openai/v1"
DEFAULT_MODEL = "openai/gpt-oss-120b"
GROQ_FALLBACK_MODELS = [
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
]
COOLDOWN_SEC = 4.0
MAX_HISTORY_TURNS = 6
MAX_USERS_IN_MEM = 200

_lock = threading.Lock()
_histories: dict[int, list[dict[str, str]]] = {}
_last_call: dict[int, float] = {}

_ALL_COUNTIES = [c for _, counties in REGIONS.values() for c in counties]


def is_llm_enabled() -> bool:
    return bool(os.getenv("LLM_API_KEY", "").strip())


def get_llm_model() -> str:
    return os.getenv("LLM_MODEL", "").strip() or DEFAULT_MODEL


def get_llm_base_url() -> str:
    return (os.getenv("LLM_BASE_URL", "").strip() or DEFAULT_BASE_URL).rstrip("/")


def clear_history(user_id: int) -> None:
    with _lock:
        _histories.pop(user_id, None)


_WMO = {0: "晴", 1: "大致晴朗", 2: "多雲", 3: "陰", 45: "霧", 48: "霧", 51: "毛毛雨", 53: "毛毛雨", 55: "毛毛雨",
        61: "小雨", 63: "中雨", 65: "大雨", 80: "陣雨", 81: "陣雨", 82: "強陣雨", 95: "雷雨", 96: "雷雨", 99: "雷雨"}


def _fetch_weather(lat: float, lon: float) -> str:
    try:
        r = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": lat, "longitude": lon, "timezone": "Asia/Taipei", "forecast_days": 2,
                "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m",
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            },
            timeout=(3, 5),
        )
        r.raise_for_status()
        d = r.json()
    except Exception:
        return ""
    c, dy = d.get("current", {}), d.get("daily", {})
    out = (f"現在 {_WMO.get(c.get('weather_code'), '—')}，{c.get('temperature_2m')}°C"
           f"（體感 {c.get('apparent_temperature')}°C），濕度 {c.get('relative_humidity_2m')}%，風速 {c.get('wind_speed_10m')} km/h")
    for i, label in enumerate(["今天", "明天"]):
        try:
            out += (f"；{label} {_WMO.get(dy['weather_code'][i], '—')} {dy['temperature_2m_min'][i]}~{dy['temperature_2m_max'][i]}°C"
                    f"，降雨機率 {dy['precipitation_probability_max'][i]}%")
        except (KeyError, IndexError, TypeError):
            pass
    return out


_ENV_KEYWORDS = (
    "空氣", "空品", "aqi", "pm2.5", "pm25", "pm10", "細懸浮", "懸浮微粒",
    "臭氧", "o3", "no2", "so2", "co", "紫爆", "霧霾", "空污", "空汙",
    "天氣", "氣溫", "溫度", "下雨", "降雨", "雨傘", "帶傘", "濕度", "風速",
    "紫外線", "體感", "冷", "熱", "晴", "陰", "颱風",
    "慢跑", "跑步", "運動", "戶外", "爬山", "騎車", "散步", "出門",
    "曬衣", "洗車", "開窗", "口罩", "過敏", "氣喘", "測站",
)


def _needs_env_context(question: str) -> bool:
    low = question.lower()
    return any(k in low for k in _ENV_KEYWORDS)


def _extract_aqi_context(question: str) -> str:
    if not _needs_env_context(question):
        return ""
    norm_q = normalize_county(question)
    matched_counties = [c for c in _ALL_COUNTIES if c[:2] in norm_q or c in norm_q]
    try:
        all_sites = fetch_all()
    except Exception:
        return "（目前暫時無法取得環境部即時空品資料）"
    if not all_sites:
        return ""

    pub = all_sites[0].get("publishtime", "")
    lines = [f"環境部即時資料時間：{pub}"]

    if matched_counties:
        for county in matched_counties[:2]:
            sites = [s for s in all_sites if s["county"] == county]
            if not sites:
                continue
            aqis = [s["aqi"] for s in sites if s.get("aqi") is not None]
            pms = [s["pm25"] for s in sites if s.get("pm25") is not None]
            o3s = [s["o3"] for s in sites if s.get("o3") is not None]
            avg_aqi = round(sum(aqis) / len(aqis), 1) if aqis else "無"
            avg_pm = round(sum(pms) / len(pms), 1) if pms else "無"
            avg_o3 = round(sum(o3s) / len(o3s), 1) if o3s else "無"
            lines.append(f"{county}：平均 AQI {avg_aqi}、PM2.5 {avg_pm} μg/m³、O3 {avg_o3} ppb（共 {len(sites)} 站）")
            pts = [(x["lat"], x["lon"]) for x in sites if x.get("lat") is not None and x.get("lon") is not None]
            if pts:
                w = _fetch_weather(sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
                if w:
                    lines.append(f"{county}天氣（Open-Meteo）：{w}")
    else:
        rows = get_county_summary(all_sites)
        if rows:
            avg_tw = round(sum(r["aqi"] for r in rows) / len(rows), 1)
            lines.append(f"全臺平均 AQI：{avg_tw}；最佳：{rows[-1]['county']}({rows[-1]['aqi']})；最高：{rows[0]['county']}({rows[0]['aqi']})")

    return "\n".join(lines)


def ask_llm(user_id: int, question: str, keep_history: bool = True) -> str:
    api_key = os.getenv("LLM_API_KEY", "").strip()
    if not api_key:
        return "尚未設定開源大模型金鑰（LLM_API_KEY），請管理員於雲端環境變數設定後再試。"

    now = time.monotonic()
    with _lock:
        prev = _last_call.get(user_id, 0.0)
        if now - prev < COOLDOWN_SEC:
            wait = round(COOLDOWN_SEC - (now - prev), 1)
            return f"⏳ 請稍候 {wait} 秒再提問。"
        _last_call[user_id] = now
        if len(_histories) > MAX_USERS_IN_MEM:
            _histories.clear()
        history = list(_histories.get(user_id, [])) if keep_history else []

    aqi_ctx = _extract_aqi_context(question)
    system_prompt = (
        "你是一個友善、實用的通用 AI 助手，內建在臺灣空氣品質查詢 Telegram 機器人裡。"
        "你可以自由回答任何主題的問題（知識問答、程式、數學、寫作、生活建議、天氣、空品、閒聊等），"
        "不限於空氣品質，請用自然、簡潔的繁體中文回答。\n"
        "規則：\n"
        "1. 若下方有提供即時空品或天氣資料，請以該資料為準，不要編造數字。\n"
        "2. 若使用者問特定地區的即時天氣但沒提到縣市，請提醒他補上縣市名稱。\n"
        "3. 無法取得的即時資訊（例如最新新聞、即時股價）請誠實說明。\n"
        "4. 一般回覆盡量精簡好讀（約 300 字內），若使用者要求詳細說明或程式碼可適度拉長。"
    )
    if aqi_ctx:
        system_prompt += f"\n\n[即時資料參考]\n{aqi_ctx}"

    messages = [{"role": "system", "content": system_prompt}]
    messages.extend(history[-(MAX_HISTORY_TURNS * 2):])
    messages.append({"role": "user", "content": question[:800]})

    base_url = get_llm_base_url()
    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    model = get_llm_model()
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    candidates = [model]
    if base_url.startswith("https://api.groq.com"):
        for fb in GROQ_FALLBACK_MODELS:
            if fb not in candidates:
                candidates.append(fb)

    last_detail = ""
    reply = ""
    for candidate_model in candidates:
        payload = {
            "model": candidate_model,
            "messages": messages,
            "temperature": 0.6,
            "max_tokens": 2048,
        }
        if base_url.startswith("https://api.groq.com") and candidate_model.startswith("openai/gpt-oss"):
            payload["reasoning_effort"] = "low"
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=(4, 20))
            if resp.status_code == 429:
                return "⚠️ 目前模型免費額度忙碌中（HTTP 429），請過幾秒再試。"
            if resp.status_code == 401:
                report_issue("llm_auth", "AI 模型金鑰驗證失敗", f"HTTP 401（模型：{candidate_model}）", "請檢查並更新 Render 的 LLM_API_KEY")
                return "⚠️ AI 模型金鑰無效（HTTP 401），請檢查 Render 的 LLM_API_KEY 是否正確且無多餘空白。"
            if resp.status_code in (400, 404):
                err_msg = ""
                try:
                    err_msg = resp.json().get("error", {}).get("message", "")
                except Exception:
                    err_msg = resp.text[:160]
                last_detail = f"HTTP {resp.status_code}: {err_msg}"
                logger.warning("模型 %s 呼叫失敗（%s）", candidate_model, last_detail)
                continue
            resp.raise_for_status()
            data = resp.json()
            choice = data["choices"][0]
            reply = (choice["message"].get("content") or "").strip()
            if reply:
                break
            last_detail = f"{candidate_model} 回傳空白內容（finish_reason={choice.get('finish_reason')}）"
            logger.warning("模型 %s 回傳空白內容：%s", candidate_model, last_detail)
        except requests.Timeout:
            report_issue("llm_timeout", "AI 模型回應逾時", f"模型 {candidate_model} 超過 20 秒無回應")
            return "⚠️ AI 模型回應逾時，請稍後再試。"
        except Exception as exc:
            last_detail = str(exc)
            logger.warning("呼叫開源大模型失敗：%s", exc)
            break

    if not reply:
        detail_hint = f"（{last_detail[:120]}）" if last_detail else ""
        report_issue("llm_down", "AI 模型全部備援呼叫失敗", last_detail or "未知錯誤", f"已自動嘗試 {len(candidates)} 個備援模型")
        return f"⚠️ 無法連線到 AI 模型服務{detail_hint}，請確認 Render 的 LLM_API_KEY 與 LLM_MODEL 設定。"

    if keep_history:
        with _lock:
            hist = _histories.setdefault(user_id, [])
            hist.append({"role": "user", "content": question[:800]})
            hist.append({"role": "assistant", "content": reply[:1000]})
            if len(hist) > MAX_HISTORY_TURNS * 2:
                _histories[user_id] = hist[-(MAX_HISTORY_TURNS * 2):]

    return reply
