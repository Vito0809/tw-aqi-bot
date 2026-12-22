from datetime import datetime, timedelta, timezone
import logging
import os
import threading
import time

import requests

from aqi_api import REGIONS, fetch_all, get_county_summary, normalize_county
from monitor import list_llm_models, report_issue

logger = logging.getLogger(__name__)

_ORIG_REQ_POST = getattr(requests, "post", None)
_HTTP_SESSION = requests.Session() if hasattr(requests, "Session") else None


def _http_post(*args, **kwargs):
    if _HTTP_SESSION is not None and getattr(requests, "post", None) is _ORIG_REQ_POST:
        return _HTTP_SESSION.post(*args, **kwargs)
    return requests.post(*args, **kwargs)

TW_TZ = timezone(timedelta(hours=8))
DEFAULT_BASE_URL = "https://api.groq.com/openai/v1"
DEFAULT_MODEL = "openai/gpt-oss-120b"
GROQ_FALLBACK_MODELS = [
    "openai/gpt-oss-120b",
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
    "openai/gpt-oss-20b",
]
COOLDOWN_SEC = 4.0
MODEL_COOLDOWN_SEC = 600.0
MODEL_BACKOFF_STEPS = (60.0, 180.0, MODEL_COOLDOWN_SEC)
MODEL_DEPRECATED_COOLDOWN_SEC = 1800.0
TRANSIENT_FAILURE_THRESHOLD = 2
_DEPRECATED_HINTS = ("decommissioned", "model_not_found", "not found", "does not exist", "invalid model", "unknown model")
MAX_HISTORY_TURNS = 6
MAX_USERS_IN_MEM = 200
HISTORY_TTL_SEC = 7200.0

_lock = threading.Lock()
_histories: dict[int, list[dict[str, str]]] = {}
_last_call: dict[int, float] = {}
_active_model_override: str | None = None
_model_cooldown_until: dict[str, float] = {}
_model_fail_streak: dict[str, int] = {}
_last_probe_status: dict[str, object] = {
    "ok": True,
    "repaired": False,
    "active_model": "",
    "detail": "尚未執行巡檢",
    "action": "",
    "checked_at": "",
}

_ALL_COUNTIES = [c for _, counties in REGIONS.values() for c in counties]


def _now_tw() -> str:
    return datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")


def is_llm_enabled() -> bool:
    return bool(os.getenv("LLM_API_KEY", "").strip())


def get_llm_model() -> str:
    return os.getenv("LLM_MODEL", "").strip() or DEFAULT_MODEL


def get_llm_base_url() -> str:
    return (os.getenv("LLM_BASE_URL", "").strip() or DEFAULT_BASE_URL).rstrip("/")


def _get_chat_url(base_url: str) -> str:
    return base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"


def _prune_expired_cooldowns_locked(now: float) -> None:
    expired = [m for m, until in _model_cooldown_until.items() if until <= now]
    for m in expired:
        _model_cooldown_until.pop(m, None)


def get_active_llm_model() -> str:
    primary = get_llm_model()
    with _lock:
        return _active_model_override or primary


def _get_configured_pool() -> list[str]:
    primary = get_llm_model()
    base_url = get_llm_base_url()
    pool = [primary]

    raw_extra = os.getenv("LLM_FALLBACK_MODELS", "").strip()
    if raw_extra:
        for item in raw_extra.split(","):
            name = item.strip()
            if name and name not in pool:
                pool.append(name)

    if base_url.startswith("https://api.groq.com"):
        for fb in GROQ_FALLBACK_MODELS:
            if fb not in pool:
                pool.append(fb)
    return pool


def get_candidate_models(available_models: set[str] | None = None) -> list[str]:
    now = time.monotonic()
    primary = get_llm_model()
    pool = _get_configured_pool()

    with _lock:
        _prune_expired_cooldowns_locked(now)
        override = _active_model_override
        cooled = dict(_model_cooldown_until)

    ordered: list[str] = []
    # Prefer the sticky healthy override while primary is still cooling down.
    if override and override in pool and override not in cooled:
        if primary in cooled:
            ordered.append(override)
        else:
            ordered.append(primary)
            if override != primary:
                ordered.append(override)

    for m in pool:
        if m not in ordered and m not in cooled:
            ordered.append(m)

    # Keep cooled-down models at the tail as last-resort fallback.
    cooled_sorted = sorted(
        (m for m in pool if m not in ordered),
        key=lambda m: cooled.get(m, 0.0),
    )
    ordered.extend(cooled_sorted)

    if available_models:
        in_catalog = [m for m in ordered if m in available_models]
        missing = [m for m in ordered if m not in available_models]
        return in_catalog + missing
    return ordered


def _is_model_deprecated_error(status_code: int | None, detail: str) -> bool:
    if status_code == 404:
        return True
    low = (detail or "").lower()
    return any(h in low for h in _DEPRECATED_HINTS)


def _parse_retry_after(resp) -> float | None:
    headers = getattr(resp, "headers", None)
    if not headers or not hasattr(headers, "get"):
        return None
    raw = str(headers.get("Retry-After") or headers.get("retry-after") or "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
        if val > 0:
            return max(10.0, min(MODEL_COOLDOWN_SEC, val))
    except ValueError:
        return None
    return None


def _record_model_failure(
    model: str,
    *,
    immediate_cooldown: bool = False,
    cooldown_sec: float | None = None,
) -> float | None:
    global _active_model_override
    now = time.monotonic()
    with _lock:
        streak = _model_fail_streak.get(model, 0) + 1
        _model_fail_streak[model] = streak
        if not immediate_cooldown and streak < TRANSIENT_FAILURE_THRESHOLD:
            return None
        if cooldown_sec is None:
            idx = min(streak - 1, len(MODEL_BACKOFF_STEPS) - 1)
            cooldown_sec = MODEL_BACKOFF_STEPS[idx]
        _model_cooldown_until[model] = max(_model_cooldown_until.get(model, 0.0), now + cooldown_sec)
        if _active_model_override == model:
            _active_model_override = None
        return cooldown_sec


def _mark_model_unhealthy(model: str, cooldown_sec: float = MODEL_COOLDOWN_SEC) -> None:
    global _active_model_override
    now = time.monotonic()
    with _lock:
        _model_cooldown_until[model] = max(_model_cooldown_until.get(model, 0.0), now + cooldown_sec)
        if _active_model_override == model:
            _active_model_override = None


def _promote_active_model(model: str) -> tuple[bool, str]:
    global _active_model_override
    primary = get_llm_model()
    with _lock:
        prev_active = _active_model_override or primary
        _model_cooldown_until.pop(model, None)
        _model_fail_streak.pop(model, None)
        _active_model_override = None if model == primary else model
        new_active = _active_model_override or primary
        return new_active != prev_active, prev_active


def get_llm_status() -> dict[str, object]:
    now = time.monotonic()
    primary = get_llm_model()
    with _lock:
        _prune_expired_cooldowns_locked(now)
        active = _active_model_override or primary
        cooled_info = {
            m: max(1, int(until - now))
            for m, until in _model_cooldown_until.items()
            if until > now
        }
        last_probe = dict(_last_probe_status)
    return {
        "enabled": is_llm_enabled(),
        "base_url": get_llm_base_url(),
        "primary_model": primary,
        "active_model": active,
        "failover_active": active != primary,
        "cooled_down_models": cooled_info,
        "last_probe": last_probe,
    }


def reset_llm_runtime_state() -> None:
    global _active_model_override, _last_probe_status
    with _lock:
        _histories.clear()
        _last_call.clear()
        _active_model_override = None
        _model_cooldown_until.clear()
        _model_fail_streak.clear()
        _last_probe_status = {
            "ok": True,
            "repaired": False,
            "active_model": "",
            "detail": "尚未執行巡檢",
            "action": "",
            "checked_at": "",
        }


def clear_history(user_id: int) -> None:
    with _lock:
        _histories.pop(user_id, None)


def _prune_memory_locked(now: float) -> int:
    removed = 0
    for uid, ts in list(_last_call.items()):
        if now - ts > HISTORY_TTL_SEC:
            _last_call.pop(uid, None)
            if _histories.pop(uid, None) is not None:
                removed += 1
    for uid in list(_histories.keys()):
        if uid not in _last_call:
            _histories.pop(uid, None)
            removed += 1
    if len(_histories) > MAX_USERS_IN_MEM:
        ranked = sorted(_histories.keys(), key=lambda u: _last_call.get(u, 0.0))
        excess = len(_histories) - MAX_USERS_IN_MEM
        for uid in ranked[:excess]:
            _histories.pop(uid, None)
            _last_call.pop(uid, None)
            removed += 1
    if len(_last_call) > MAX_USERS_IN_MEM * 2:
        ranked_calls = sorted(_last_call.items(), key=lambda kv: kv[1])
        excess_calls = len(_last_call) - MAX_USERS_IN_MEM * 2
        for uid, _ in ranked_calls[:excess_calls]:
            if uid not in _histories:
                _last_call.pop(uid, None)
    return removed


def prune_ai_memory(now: float | None = None) -> int:
    cur = time.monotonic() if now is None else float(now)
    with _lock:
        return _prune_memory_locked(cur)


def _record_probe_status(
    ok: bool,
    repaired: bool,
    active_model: str,
    detail: str,
    action: str = "",
) -> dict[str, object]:
    global _last_probe_status
    entry = {
        "ok": ok,
        "repaired": repaired,
        "active_model": active_model,
        "detail": detail,
        "action": action,
        "checked_at": _now_tw(),
    }
    with _lock:
        _last_probe_status = entry
    return entry


def _extract_error_detail(resp) -> str:
    try:
        err_msg = resp.json().get("error", {}).get("message", "")
        if err_msg:
            return f"HTTP {resp.status_code}: {err_msg}"
    except Exception:
        pass
    text = getattr(resp, "text", "") or ""
    return f"HTTP {resp.status_code}: {text[:160]}" if text else f"HTTP {resp.status_code}"


def _probe_completion(base_url: str, api_key: str, model: str) -> tuple[bool, int | None, str]:
    url = _get_chat_url(base_url)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload: dict[str, object] = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "temperature": 0,
        "max_tokens": 1,
    }
    if base_url.startswith("https://api.groq.com") and model.startswith("openai/gpt-oss"):
        payload["reasoning_effort"] = "low"

    try:
        resp = _http_post(url, headers=headers, json=payload, timeout=(4, 10))
        if resp.status_code == 401:
            return False, 401, "HTTP 401（LLM_API_KEY 無效或已失效）"
        if resp.status_code >= 400:
            return False, resp.status_code, _extract_error_detail(resp)
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            return False, resp.status_code, f"{model} 回傳空白 choices"
        return True, resp.status_code, "OK"
    except requests.Timeout:
        return False, None, f"{model} 探測回應逾時"
    except requests.RequestException as exc:
        return False, None, f"{model} 連線錯誤：{exc}"
    except Exception as exc:
        return False, None, f"{model} 探測異常：{exc}"


def probe_and_repair_llm(force_probe: bool = False) -> dict[str, object]:
    primary = get_llm_model()
    api_key = os.getenv("LLM_API_KEY", "").strip()
    if not api_key:
        status = _record_probe_status(True, False, "", "未啟用")
        return {**status, "primary_model": primary, "auth_error": False}

    base_url = get_llm_base_url()
    models_ok, models_detail, available_models = list_llm_models(base_url, api_key)
    if not models_ok and "401" in models_detail:
        status = _record_probe_status(
            False,
            False,
            get_active_llm_model(),
            models_detail,
            "請檢查並更新 Render 的 LLM_API_KEY",
        )
        return {**status, "primary_model": primary, "auth_error": True}

    now = time.monotonic()
    with _lock:
        _prune_expired_cooldowns_locked(now)
        current_active = _active_model_override or primary
        primary_cooled = primary in _model_cooldown_until
        active_cooled = current_active in _model_cooldown_until

    # Attempt automatic recovery back to the primary model once its cooldown expires.
    if current_active != primary and not primary_cooled:
        if not available_models or primary in available_models:
            ok, code, detail = _probe_completion(base_url, api_key, primary)
            if code == 401:
                status = _record_probe_status(
                    False,
                    False,
                    current_active,
                    detail,
                    "請檢查並更新 Render 的 LLM_API_KEY",
                )
                return {**status, "primary_model": primary, "auth_error": True}
            if ok:
                _promote_active_model(primary)
                action = f"主模型 {primary} 已恢復健康，自動從 {current_active} 切回主模型"
                status = _record_probe_status(True, True, primary, "主模型自動恢復", action)
                return {
                    **status,
                    "primary_model": primary,
                    "previous_model": current_active,
                    "restored_primary": True,
                    "auth_error": False,
                }
            cd = MODEL_DEPRECATED_COOLDOWN_SEC if code in (400, 404) else MODEL_COOLDOWN_SEC
            _mark_model_unhealthy(primary, cd)

    # Detect removed/deprecated active model from /models catalog.
    need_repair = False
    fail_reason = ""
    if available_models and current_active not in available_models:
        need_repair = True
        fail_reason = f"模型 {current_active} 不在供應商可用清單中（可能已下線）"
        _mark_model_unhealthy(current_active, MODEL_DEPRECATED_COOLDOWN_SEC)
    elif force_probe or active_cooled or not models_ok:
        ok, code, detail = _probe_completion(base_url, api_key, current_active)
        if code == 401:
            status = _record_probe_status(
                False,
                False,
                current_active,
                detail,
                "請檢查並更新 Render 的 LLM_API_KEY",
            )
            return {**status, "primary_model": primary, "auth_error": True}
        if ok:
            _promote_active_model(current_active)
            status = _record_probe_status(True, False, current_active, f"模型 {current_active} 實測回應正常")
            return {**status, "primary_model": primary, "auth_error": False}
        need_repair = True
        fail_reason = detail
        cd = MODEL_DEPRECATED_COOLDOWN_SEC if code in (400, 404) else MODEL_COOLDOWN_SEC
        _mark_model_unhealthy(current_active, cd)
    else:
        status = _record_probe_status(True, False, current_active, f"模型 {current_active} 狀態正常")
        return {**status, "primary_model": primary, "auth_error": False}

    # Probe remaining fallback candidates until a healthy model is promoted.
    candidates = get_candidate_models(available_models if available_models else None)
    tried: list[str] = [current_active]
    last_detail = fail_reason

    for cand in candidates:
        if cand == current_active:
            continue
        if available_models and cand not in available_models:
            _mark_model_unhealthy(cand, MODEL_DEPRECATED_COOLDOWN_SEC)
            continue
        tried.append(cand)
        ok, code, detail = _probe_completion(base_url, api_key, cand)
        if code == 401:
            status = _record_probe_status(
                False,
                False,
                current_active,
                detail,
                "請檢查並更新 Render 的 LLM_API_KEY",
            )
            return {**status, "primary_model": primary, "auth_error": True}
        if ok:
            _promote_active_model(cand)
            action = f"已自動切換至健康備援模型 {cand}"
            status = _record_probe_status(
                True,
                True,
                cand,
                f"原模型 {current_active} 異常（{fail_reason}）",
                action,
            )
            return {
                **status,
                "primary_model": primary,
                "previous_model": current_active,
                "restored_primary": cand == primary,
                "auth_error": False,
            }
        last_detail = detail
        cd = MODEL_DEPRECATED_COOLDOWN_SEC if code in (400, 404) else MODEL_COOLDOWN_SEC
        _mark_model_unhealthy(cand, cd)

    action = f"已自動探測 {len(tried)} 個候選模型皆失敗，請檢查 LLM_API_KEY 或供應商狀態"
    status = _record_probe_status(False, False, get_active_llm_model(), last_detail or "未知錯誤", action)
    return {**status, "primary_model": primary, "auth_error": False}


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
            lines.append(
                f"全臺平均 AQI：{avg_tw}；最佳：{rows[-1]['county']}({rows[-1]['aqi']})；"
                f"最高：{rows[0]['county']}({rows[0]['aqi']})"
            )

    return "\n".join(lines)


def ask_llm(user_id: int, question: str, keep_history: bool = True) -> str:
    api_key = os.getenv("LLM_API_KEY", "").strip()
    if not api_key:
        return "還沒設定好，現在還不能用問答功能。"

    now = time.monotonic()
    with _lock:
        prev = _last_call.get(user_id, 0.0)
        if now - prev < COOLDOWN_SEC:
            wait = round(COOLDOWN_SEC - (now - prev), 1)
            return f"先等 {wait} 秒再問一次。"
        _last_call[user_id] = now
        if len(_histories) > MAX_USERS_IN_MEM or len(_last_call) > MAX_USERS_IN_MEM * 2:
            _prune_memory_locked(now)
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
    url = _get_chat_url(base_url)
    primary_model = get_llm_model()
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    candidates = get_candidate_models()
    last_detail = ""
    reply = ""
    succeeded_model = ""
    failed_models: list[str] = []

    for candidate_model in candidates:
        payload: dict[str, object] = {
            "model": candidate_model,
            "messages": messages,
            "temperature": 0.6,
            "max_tokens": 2048,
        }
        if base_url.startswith("https://api.groq.com") and candidate_model.startswith("openai/gpt-oss"):
            payload["reasoning_effort"] = "low"
        try:
            resp = _http_post(url, headers=headers, json=payload, timeout=(4, 15))
            if resp.status_code == 401:
                report_issue(
                    "llm_auth",
                    "AI 模型金鑰驗證失敗",
                    f"HTTP 401（模型：{candidate_model}）",
                    "請檢查並更新 Render 的 LLM_API_KEY",
                )
                return "問答服務暫時異常（HTTP 401），已通知管理員處理。"
            if resp.status_code in (400, 404, 429, 500, 502, 503, 504):
                last_detail = _extract_error_detail(resp)
                failed_models.append(candidate_model)
                if _is_model_deprecated_error(resp.status_code, last_detail):
                    _record_model_failure(candidate_model, immediate_cooldown=True, cooldown_sec=MODEL_DEPRECATED_COOLDOWN_SEC)
                    logger.warning("模型 %s 疑似已下線（%s），熔斷並切換備援", candidate_model, last_detail)
                elif resp.status_code == 400:
                    # Non-model 400 (e.g. bad request / prompt issue): fall back without quarantining the model.
                    logger.warning("模型 %s 回傳請求錯誤（%s），暫不熔斷，嘗試下一個模型", candidate_model, last_detail)
                elif resp.status_code == 429:
                    retry_after = _parse_retry_after(resp)
                    _record_model_failure(candidate_model, immediate_cooldown=True, cooldown_sec=retry_after)
                    logger.warning("模型 %s 遭遇限流（%s），暫時冷卻並切換備援", candidate_model, last_detail)
                else:
                    cd = _record_model_failure(candidate_model)
                    if cd is not None:
                        logger.warning("模型 %s 連續失敗（%s），冷卻 %ds 並切換備援", candidate_model, last_detail, int(cd))
                    else:
                        logger.warning("模型 %s 暫時失敗（%s），本次改用備援模型", candidate_model, last_detail)
                continue
            resp.raise_for_status()
            data = resp.json()
            choice = data["choices"][0]
            reply = (choice["message"].get("content") or "").strip()
            if reply:
                succeeded_model = candidate_model
                break
            last_detail = f"{candidate_model} 回傳空白內容（finish_reason={choice.get('finish_reason')}）"
            _record_model_failure(candidate_model)
            failed_models.append(candidate_model)
            logger.warning("模型 %s 回傳空白內容：%s", candidate_model, last_detail)
        except requests.Timeout:
            last_detail = f"{candidate_model} 回應逾時"
            _record_model_failure(candidate_model)
            failed_models.append(candidate_model)
            logger.warning("模型 %s 回應逾時，切換下一個備援模型", candidate_model)
            continue
        except requests.RequestException as exc:
            last_detail = f"{candidate_model} 連線失敗：{exc}"
            _record_model_failure(candidate_model)
            failed_models.append(candidate_model)
            logger.warning("模型 %s 連線異常（%s），切換下一個備援模型", candidate_model, exc)
            continue
        except Exception as exc:
            last_detail = str(exc)
            logger.warning("呼叫開源大模型失敗：%s", exc)
            break

    if not reply:
        report_issue(
            "llm_down",
            "AI 模型全部備援呼叫失敗",
            last_detail or "未知錯誤",
            f"已自動嘗試 {len(candidates)} 個備援模型",
        )
        return "現在連不到問答服務，晚點再試一次。"

    changed, prev_active = _promote_active_model(succeeded_model)
    if changed and failed_models and succeeded_model != primary_model:
        report_issue(
            "llm_failover",
            "AI 模型已自動切換至備援模型",
            f"原模型 {prev_active} 呼叫異常（{last_detail[:200]}）",
            f"已自動切換並鎖定備援模型 {succeeded_model}，冷卻期滿後將自動嘗試恢復主模型 {primary_model}",
        )
    elif changed and succeeded_model == primary_model:
        logger.info("AI 主模型 %s 已恢復正常運作", primary_model)

    if keep_history:
        with _lock:
            hist = _histories.setdefault(user_id, [])
            hist.append({"role": "user", "content": question[:800]})
            hist.append({"role": "assistant", "content": reply[:1000]})
            if len(hist) > MAX_HISTORY_TURNS * 2:
                _histories[user_id] = hist[-(MAX_HISTORY_TURNS * 2):]

    return reply
