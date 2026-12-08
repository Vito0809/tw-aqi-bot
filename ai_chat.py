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
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
    "openai/gpt-oss-20b",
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


_AQI_KEYWORDS = (
    "空氣", "空品", "aqi", "pm2.5", "pm25", "pm10", "細懸浮", "懸浮微粒",
    "臭氧", "o3", "no2", "so2", "co", "紫爆", "霧霾", "空污", "空汙",
    "慢跑", "跑步", "運動", "戶外", "爬山", "騎車", "散步", "出門",
    "曬衣", "開窗", "口罩", "過敏", "氣喘", "測站",
)


def _needs_env_context(question: str) -> bool:
    low = question.lower()
    return any(k in low for k in _AQI_KEYWORDS)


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

    matched_sites = [
        s for s in all_sites
        if s.get("sitename") and normalize_county(s["sitename"]) in norm_q
    ]
    if matched_sites:
        for s in matched_sites[:3]:
            aqi = s["aqi"] if s.get("aqi") is not None else "無"
            pm25 = s["pm25"] if s.get("pm25") is not None else "無"
            pm10 = s["pm10"] if s.get("pm10") is not None else "無"
            o3 = s["o3"] if s.get("o3") is not None else "無"
            lines.append(
                f"測站「{s['sitename']}」（{s['county']}）：AQI {aqi}（{s.get('status', '無資料')}）、"
                f"PM2.5 {pm25} μg/m³、PM10 {pm10} μg/m³、O3 {o3} ppb"
            )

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
            site_names = "、".join(s["sitename"] for s in sites if s.get("sitename"))
            lines.append(
                f"{county}：平均 AQI {avg_aqi}、PM2.5 {avg_pm} μg/m³、O3 {avg_o3} ppb"
                f"（共 {len(sites)} 站：{site_names}）"
            )

    if not matched_sites and not matched_counties:
        lines.append("比對結果：未在環境部現有 22 縣市與 84 座測站中找到提問中的特定地名。")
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
        "你是一個自然、實用的繁體中文 AI 助手，內建在 Telegram 機器人中。\n"
        "回覆原則：\n"
        "1. 直接回答重點，不要冗長開場白或客套結尾；一般問題控制在 250 字內，教學或程式碼可適度拉長。\n"
        "2. 適合手機閱讀：善用短段落與條列，不要使用 Markdown 表格（|---|）。\n"
        "3. 你沒有連網搜尋功能。除了下方明確附上的「即時空品參考」外，凡是詢問任何即時／最新資訊"
        "（例如天氣、氣溫、降雨、新聞、股價、匯率、比分、時刻表、最新活動等），"
        "一律直接且誠實回答「我無法查詢即時資訊，做不到」，不要猜測、不要編造，也不要硬轉移到空氣品質。\n"
        "4. 空品問題規則：若下方有對應縣市或測站的即時數據，請嚴格依據數據回答，不要捏造數字；"
        "若使用者問的是某個特定地名／鄉鎮的空氣品質，但下方資料中沒有該地名對應的測站或縣市數據，"
        "請直接明確回答「目前環境部在［該地名］沒有設置測站，無法提供該地即時空品數據」"
        "（不要用全臺平均敷衍，可簡短建議改查所屬縣市或傳送 GPS 定位找最近測站）。"
    )
    if aqi_ctx:
        system_prompt += f"\n\n[即時空品參考]\n{aqi_ctx}"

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
            resp = requests.post(url, headers=headers, json=payload, timeout=(4, 15))
            if resp.status_code == 401:
                report_issue("llm_auth", "AI 模型金鑰驗證失敗", f"HTTP 401（模型：{candidate_model}）", "請檢查並更新 Render 的 LLM_API_KEY")
                return "⚠️ AI 模型金鑰無效（HTTP 401），請檢查 Render 的 LLM_API_KEY 是否正確且無多餘空白。"
            if resp.status_code in (400, 404, 429, 500, 502, 503, 504):
                err_msg = ""
                try:
                    err_msg = resp.json().get("error", {}).get("message", "")
                except Exception:
                    err_msg = resp.text[:160]
                last_detail = f"HTTP {resp.status_code}: {err_msg}"
                logger.warning("模型 %s 呼叫失敗（%s），切換下一個備援模型", candidate_model, last_detail)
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
            last_detail = f"{candidate_model} 回應逾時"
            logger.warning("模型 %s 回應逾時，切換下一個備援模型", candidate_model)
            continue
        except Exception as exc:
            last_detail = str(exc)
            logger.warning("呼叫開源大模型失敗：%s", exc)
            break

    if not reply:
        detail_hint = f"（{last_detail[:120]}）" if last_detail else ""
        report_issue("llm_down", "AI 模型全部備援呼叫失敗", last_detail or "未知錯誤", f"已自動嘗試 {len(candidates)} 個備援模型")
        return f"⚠️ 無法連線到 AI 模型服務{detail_hint}，請稍後再試或檢查 Render 的 LLM_API_KEY。"

    if keep_history:
        with _lock:
            hist = _histories.setdefault(user_id, [])
            hist.append({"role": "user", "content": question[:800]})
            hist.append({"role": "assistant", "content": reply[:1000]})
            if len(hist) > MAX_HISTORY_TURNS * 2:
                _histories[user_id] = hist[-(MAX_HISTORY_TURNS * 2):]

    return reply
