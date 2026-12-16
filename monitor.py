from collections import deque
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import ctypes
import gc
import html
import logging
import os
import smtplib
import threading
import time

import requests

from stats import get_admin_ids

logger = logging.getLogger(__name__)

_ORIG_REQ_GET = getattr(requests, "get", None)
_ORIG_REQ_POST = getattr(requests, "post", None)
_HTTP_SESSION = requests.Session() if hasattr(requests, "Session") else None


def _http_get(*args, **kwargs):
    if _HTTP_SESSION is not None and getattr(requests, "get", None) is _ORIG_REQ_GET:
        return _HTTP_SESSION.get(*args, **kwargs)
    return requests.get(*args, **kwargs)


def _http_post(*args, **kwargs):
    if _HTTP_SESSION is not None and getattr(requests, "post", None) is _ORIG_REQ_POST:
        return _HTTP_SESSION.post(*args, **kwargs)
    return requests.post(*args, **kwargs)

TW_TZ = timezone(timedelta(hours=8))
ALERT_COOLDOWN_SEC = 600.0
# 自我修復／系統巡檢告警專用冷卻：同一問題 6 小時內只發一次，避免每 30 分鐘巡檢就重複轟炸
SYSTEM_ALERT_COOLDOWN_SEC = 6 * 3600.0
DEFAULT_DIGEST_HOURS = 6.0
_NOISY_LOGGERS = ("httpx", "httpcore", "tornado.access")

_lock = threading.Lock()
_last_sent: dict[str, float] = {}
_log_lock = threading.Lock()
_log_buffer: deque[tuple[str, str, str]] = deque(maxlen=500)
_digest_window_start: str = ""
_handler_installed = False


def _now_tw() -> str:
    return datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")


def get_email_backend() -> str:
    to_addr = os.getenv("ALERT_EMAIL_TO", "").strip()
    if not to_addr:
        return "未設定"
    if os.getenv("RESEND_API_KEY", "").strip():
        return "Resend API"
    if os.getenv("SMTP_USER", "").strip() and os.getenv("SMTP_PASS", "").strip():
        return "SMTP"
    return "未設定"


def is_email_alert_enabled() -> bool:
    return get_email_backend() != "未設定"


def send_email_alert(subject: str, body: str) -> tuple[bool, str]:
    raw_to = os.getenv("ALERT_EMAIL_TO", "").strip()
    recipients = [x.strip() for x in raw_to.split(",") if x.strip()]
    if not recipients:
        return False, "未設定 ALERT_EMAIL_TO"

    resend_key = os.getenv("RESEND_API_KEY", "").strip()
    if resend_key:
        sender = os.getenv("ALERT_EMAIL_FROM", "").strip() or "tw-aqi-bot <onboarding@resend.dev>"
        try:
            resp = _http_post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {resend_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "from": sender,
                    "to": recipients,
                    "subject": subject,
                    "text": body,
                },
                timeout=(4, 8),
            )
            if resp.status_code < 300:
                return True, "Resend 寄出成功"
            return False, f"Resend HTTP {resp.status_code}: {resp.text[:140]}"
        except Exception as exc:
            return False, f"Resend 失敗：{exc}"

    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_pass = os.getenv("SMTP_PASS", "").strip()
    if smtp_user and smtp_pass:
        host = os.getenv("SMTP_HOST", "").strip() or "smtp.gmail.com"
        try:
            port = int(os.getenv("SMTP_PORT", "465").strip() or "465")
        except ValueError:
            port = 465
        sender = os.getenv("ALERT_EMAIL_FROM", "").strip() or smtp_user
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = sender
        msg["To"] = ", ".join(recipients)
        msg.set_content(body)
        try:
            if port == 465:
                with smtplib.SMTP_SSL(host, port, timeout=8) as srv:
                    srv.login(smtp_user, smtp_pass)
                    srv.send_message(msg)
            else:
                with smtplib.SMTP(host, port, timeout=8) as srv:
                    srv.starttls()
                    srv.login(smtp_user, smtp_pass)
                    srv.send_message(msg)
            return True, f"SMTP ({host}:{port}) 寄出成功"
        except Exception as exc:
            return False, f"SMTP 失敗：{exc}"

    return False, "尚未設定 RESEND_API_KEY 或 SMTP_USER/SMTP_PASS"


def _send_telegram_admin_alert(html_text: str) -> tuple[bool, str]:
    token = os.getenv("TELEGRAM_TOKEN", "").strip()
    admins = sorted(get_admin_ids())
    if not token:
        return False, "未設定 TELEGRAM_TOKEN"
    if not admins:
        return False, "未設定 ADMIN_USER_ID"

    ok_count = 0
    last_err = ""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for uid in admins:
        try:
            resp = _http_post(
                url,
                json={
                    "chat_id": int(uid),
                    "text": html_text[:3900],
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=(4, 8),
            )
            if resp.status_code == 200:
                ok_count += 1
            else:
                last_err = f"HTTP {resp.status_code}"
        except Exception as exc:
            last_err = str(exc)

    if ok_count:
        return True, f"已通知 {ok_count}/{len(admins)} 位管理員"
    return False, f"Telegram 通知失敗（{last_err}）"


def _dispatch(title: str, detail: str, action: str) -> dict[str, tuple[bool, str]]:
    ts = _now_tw()
    action_line = f"\n自動處理：{action}" if action else ""
    html_text = (
        f"<b>[系統監控告警]</b>\n"
        f"• 項目：<b>{html.escape(title)}</b>\n"
        f"• 時間（UTC+8）：<code>{ts}</code>\n"
        f"• 詳情：<code>{html.escape(detail[:600])}</code>"
        + (f"\n• 自動處理：{html.escape(action)}" if action else "")
    )
    plain_text = (
        f"tw-aqi-bot 系統監控告警\n"
        f"項目：{title}\n"
        f"時間（UTC+8）：{ts}\n"
        f"詳情：{detail[:1000]}"
        f"{action_line}\n"
    )
    tg_res = _send_telegram_admin_alert(html_text)
    if is_email_alert_enabled():
        mail_res = send_email_alert(f"[tw-aqi-bot 告警] {title}", plain_text)
    else:
        mail_res = (False, "未設定 Email 告警")
    if not tg_res[0]:
        logger.warning("告警 Telegram 發送失敗：%s", tg_res[1])
    if is_email_alert_enabled() and not mail_res[0]:
        logger.warning("告警 Email 發送失敗：%s", mail_res[1])
    return {"telegram": tg_res, "email": mail_res}


def report_issue(
    category: str,
    title: str,
    detail: str,
    action: str = "",
    force: bool = False,
) -> dict[str, tuple[bool, str]] | None:
    if not force:
        now = time.monotonic()
        with _lock:
            prev = _last_sent.get(category, 0.0)
            cooldown = SYSTEM_ALERT_COOLDOWN_SEC if category in {"system_repaired", "system_health"} else ALERT_COOLDOWN_SEC
            if now - prev < cooldown:
                return None
            _last_sent[category] = now
        t = threading.Thread(target=_dispatch, args=(title, detail, action), daemon=True)
        t.start()
        return None
    return _dispatch(title, detail, action)


def list_llm_models(base_url: str, api_key: str) -> tuple[bool, str, set[str]]:
    if not api_key:
        return True, "未啟用", set()
    root = base_url.rstrip("/")
    if root.endswith("/chat/completions"):
        root = root[: -len("/chat/completions")]
    url = f"{root}/models"
    try:
        resp = _http_get(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=(4, 8),
        )
        if resp.status_code == 200:
            model_ids: set[str] = set()
            try:
                payload = resp.json()
                for item in payload.get("data", []):
                    mid = item.get("id")
                    if isinstance(mid, str) and mid.strip():
                        model_ids.add(mid.strip())
            except Exception:
                pass
            return True, "OK", model_ids
        if resp.status_code == 401:
            return False, "HTTP 401（LLM_API_KEY 無效或已失效）", set()
        return False, f"HTTP {resp.status_code}", set()
    except Exception as exc:
        return False, str(exc), set()


def check_llm_health(base_url: str, api_key: str) -> tuple[bool, str]:
    ok, detail, _ = list_llm_models(base_url, api_key)
    return ok, detail


class _RingLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < logging.WARNING and record.name.startswith(_NOISY_LOGGERS):
            return
        try:
            msg = record.getMessage()
            if record.exc_info:
                exc_type, exc_val, _ = record.exc_info
                if exc_type is not None:
                    msg = f"{msg} | {exc_type.__name__}: {exc_val}"
            ts = datetime.fromtimestamp(record.created, tz=TW_TZ).strftime("%m-%d %H:%M:%S")
            with _log_lock:
                _log_buffer.append((ts, record.levelname, msg[:300]))
        except Exception:
            pass


def install_log_buffer() -> None:
    global _handler_installed, _digest_window_start
    with _log_lock:
        if _handler_installed:
            return
        _digest_window_start = _now_tw()
        handler = _RingLogHandler()
        handler.setLevel(logging.INFO)
        logging.getLogger().addHandler(handler)
        _handler_installed = True


def get_digest_interval_hours() -> float:
    raw = os.getenv("LOG_DIGEST_HOURS", "").strip()
    if not raw:
        return DEFAULT_DIGEST_HOURS
    try:
        val = float(raw)
        return max(0.0, val)
    except ValueError:
        return DEFAULT_DIGEST_HOURS


def send_log_digest(status_summary: str = "") -> tuple[bool, str, dict[str, int]]:
    global _digest_window_start
    now_str = _now_tw()
    with _log_lock:
        entries = list(_log_buffer)
        window_start = _digest_window_start or now_str

    err_lines = [f"[{ts}] [{lv}] {m}" for ts, lv, m in entries if lv in ("ERROR", "CRITICAL")]
    warn_lines = [f"[{ts}] [{lv}] {m}" for ts, lv, m in entries if lv == "WARNING"]
    info_lines = [f"[{ts}] [{lv}] {m}" for ts, lv, m in entries if lv == "INFO"]
    counts = {"error": len(err_lines), "warning": len(warn_lines), "info": len(info_lines)}

    if not is_email_alert_enabled():
        return False, "未設定 Email 告警環境變數", counts

    parts = [
        "tw-aqi-bot 定期日誌匯總報告",
        f"統計區間（UTC+8）：{window_start} ～ {now_str}",
        f"日誌統計：ERROR {counts['error']} 筆 ｜ WARNING {counts['warning']} 筆 ｜ INFO {counts['info']} 筆",
    ]
    if status_summary:
        parts.append(f"\n[系統狀態]\n{status_summary}")

    issues = err_lines + warn_lines
    if issues:
        parts.append("\n[錯誤與警告紀錄（最多顯示近期 60 筆）]\n" + "\n".join(issues[-60:]))
    else:
        parts.append("\n[錯誤與警告紀錄]\n本區間內無錯誤或警告。")

    if info_lines:
        parts.append("\n[近期系統紀錄（最多顯示 30 筆）]\n" + "\n".join(info_lines[-30:]))

    body = "\n".join(parts) + "\n"
    tag = f"異常 {len(issues)} 筆" if issues else "運作正常"
    subject = f"[tw-aqi-bot 日誌匯總] {tag}（{now_str[:16]}）"
    ok, detail = send_email_alert(subject, body)
    if ok:
        with _log_lock:
            _log_buffer.clear()
            _digest_window_start = now_str
    return ok, detail, counts


def get_memory_rss_mb() -> float | None:
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        return round(int(parts[1]) / 1024.0, 1)
    except OSError:
        pass
    return None


def heal_memory_usage(warn_mb: float = 435.0, critical_mb: float = 470.0) -> dict[str, object]:
    rss = get_memory_rss_mb()
    if rss is None:
        return {
            "ok": True,
            "repaired": False,
            "rss_mb": None,
            "detail": "非 Linux 容器環境（略過 RSS 檢測）",
            "action": "",
        }
    if rss < warn_mb:
        return {
            "ok": True,
            "repaired": False,
            "rss_mb": rss,
            "detail": f"容器記憶體正常（{rss:.1f} MB / 512 MB）",
            "action": "",
        }
    gc.collect()
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass
    after = get_memory_rss_mb()
    after_val = after if after is not None else rss
    freed = max(0.0, round(rss - after_val, 1))
    if after_val >= critical_mb:
        return {
            "ok": False,
            "repaired": freed > 0,
            "rss_mb": after_val,
            "detail": f"容器記憶體偏高（{after_val:.1f} MB，接近 Render 512 MB 上限）",
            "action": f"已執行 GC 釋放 {freed:.1f} MB，建議觀察或重啟釋放記憶體",
        }
    if freed < 1.0 or after_val >= warn_mb:
        # GC 沒真的回收、或回收後仍在警戒值以上：不算修復成功，
        # 只回報狀態，不要觸發「已自動完成自我修復」告警。
        return {
            "ok": True,
            "repaired": False,
            "rss_mb": after_val,
            "detail": f"容器記憶體偏高但穩定（{after_val:.1f} MB / 512 MB），GC 回收 {freed:.1f} MB",
            "action": "",
        }
    return {
        "ok": True,
        "repaired": True,
        "rss_mb": after_val,
        "detail": f"偵測到記憶體達警戒值（{rss:.1f} MB）",
        "action": f"已自動執行 GC 回收 {freed:.1f} MB，目前降至 {after_val:.1f} MB",
    }
