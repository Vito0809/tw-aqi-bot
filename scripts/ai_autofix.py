import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import requests

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASE_URL = "https://api.groq.com/openai/v1"
DEFAULT_MODEL = "openai/gpt-oss-120b"
FALLBACK_MODELS = (
    "openai/gpt-oss-120b",
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
)
# Never allow automated edits to tests, workflows, configs, or this script.
BLOCKED_FILES = {"test_stats.py"}
MAX_CONTEXT_CHARS = 28000
MAX_FILE_CHARS = 12000


def is_allowed_target(rel_path: str) -> bool:
    p = Path(rel_path)
    if p.is_absolute() or ".." in p.parts or len(p.parts) != 1:
        return False
    name = p.name
    if not name.endswith(".py") or name in BLOCKED_FILES:
        return False
    return (ROOT / name).is_file()


def select_relevant_files(problem_text: str) -> list[str]:
    all_py = sorted(
        p.name for p in ROOT.glob("*.py")
        if p.name not in BLOCKED_FILES and p.is_file()
    )
    mentioned = [name for name in all_py if name in problem_text]
    chosen = list(mentioned)
    for fallback in ("bot.py", "ai_chat.py", "aqi_api.py", "admin.py", "monitor.py", "scheduler.py"):
        if fallback in all_py and fallback not in chosen and len(chosen) < 3:
            chosen.append(fallback)
    return chosen[:3]


def build_prompt(problem_text: str, file_names: list[str]) -> list[dict[str, str]]:
    chunks = []
    used = 0
    for name in file_names:
        content = (ROOT / name).read_text(encoding="utf-8")
        if len(content) > MAX_FILE_CHARS:
            content = content[:MAX_FILE_CHARS] + "\n# ... (truncated)"
        block = f"=== {name} ===\n{content}"
        if used + len(block) > MAX_CONTEXT_CHARS:
            break
        chunks.append(block)
        used += len(block)

    system_msg = (
        "You are a careful Python bug-fix assistant for a Telegram air-quality bot.\n"
        "Analyze the error/issue and propose the smallest safe fix.\n"
        "Rules:\n"
        "1. Only edit root-level .py files shown below. Never edit test_stats.py, workflows, or secrets.\n"
        "2. Return strictly valid JSON with this schema:\n"
        '{"summary": "繁體中文簡短診斷與修改重點", "edits": [{"file": "name.py", "search": "exact existing snippet", "replace": "replacement snippet"}]}\n'
        "3. If the problem cannot be fixed safely with the provided code, return {\"summary\": \"...\", \"edits\": []}.\n"
        "4. Each search string must match the file verbatim and uniquely."
    )
    user_msg = f"Problem / error log:\n{problem_text[:6000]}\n\nRelevant source files:\n" + "\n\n".join(chunks)
    return [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": user_msg},
    ]


def extract_json_object(raw: str) -> dict:
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, flags=re.S)
    if fence:
        text = fence.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("LLM response is not a JSON object")
    return data


def call_llm(messages: list[dict[str, str]]) -> dict:
    api_key = os.getenv("LLM_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("LLM_API_KEY is not configured")
    base_url = (os.getenv("LLM_BASE_URL", "").strip() or DEFAULT_BASE_URL).rstrip("/")
    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    primary = os.getenv("LLM_MODEL", "").strip() or DEFAULT_MODEL
    candidates = [primary] + [m for m in FALLBACK_MODELS if m != primary]
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    last_err = ""
    for model in candidates:
        payload: dict[str, object] = {
            "model": model,
            "messages": messages,
            "temperature": 0.1,
            "max_tokens": 2048,
        }
        if base_url.startswith("https://api.groq.com") and model.startswith("openai/gpt-oss"):
            payload["reasoning_effort"] = "low"
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=(10, 60))
            if resp.status_code == 401:
                raise RuntimeError("LLM_API_KEY rejected (HTTP 401)")
            if resp.status_code >= 400:
                last_err = f"{model} HTTP {resp.status_code}: {resp.text[:200]}"
                continue
            content = (resp.json()["choices"][0]["message"].get("content") or "").strip()
            if not content:
                last_err = f"{model} returned empty content"
                continue
            parsed = extract_json_object(content)
            parsed["_model"] = model
            return parsed
        except (ValueError, KeyError, IndexError, requests.RequestException) as exc:
            last_err = f"{model}: {exc}"
    raise RuntimeError(f"All models failed: {last_err}")


def apply_edits(edits: list[dict]) -> tuple[list[str], list[str]]:
    applied: list[str] = []
    errors: list[str] = []
    for edit in edits:
        if not isinstance(edit, dict):
            errors.append("invalid edit entry")
            continue
        rel = str(edit.get("file", "")).strip()
        search = edit.get("search", "")
        replace = edit.get("replace", "")
        if not is_allowed_target(rel):
            errors.append(f"blocked or invalid file: {rel}")
            continue
        if not isinstance(search, str) or not search or not isinstance(replace, str):
            errors.append(f"empty search/replace for {rel}")
            continue
        path = ROOT / rel
        text = path.read_text(encoding="utf-8")
        count = text.count(search)
        if count != 1:
            errors.append(f"{rel}: search snippet matched {count} times (must be 1)")
            continue
        path.write_text(text.replace(search, replace, 1), encoding="utf-8")
        applied.append(rel)
    return applied, errors


def run_checks() -> tuple[bool, str]:
    py_files = sorted(p.name for p in ROOT.glob("*.py"))
    c_proc = subprocess.run(
        [sys.executable, "-m", "py_compile", *py_files],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if c_proc.returncode != 0:
        return False, (c_proc.stdout + "\n" + c_proc.stderr).strip()

    t_proc = subprocess.run(
        [sys.executable, "-m", "unittest", "test_stats.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    output = (t_proc.stdout + "\n" + t_proc.stderr).strip()
    return t_proc.returncode == 0, output[-2000:]


def get_git_diff() -> str:
    proc = subprocess.run(
        ["git", "diff"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc.stdout


def notify_telegram(text: str) -> None:
    token = os.getenv("TELEGRAM_TOKEN", "").strip()
    raw_admin = os.getenv("ADMIN_USER_ID", "").strip()
    if not token or not raw_admin:
        return
    admin_ids = re.findall(r"\d+", raw_admin)
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for uid in admin_ids:
        try:
            requests.post(
                url,
                json={"chat_id": int(uid), "text": text[:3900], "disable_web_page_preview": True},
                timeout=(5, 10),
            )
        except requests.RequestException:
            pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--context-file", default="")
    parser.add_argument("--out-dir", default="proposal_out")
    args = parser.parse_args()

    problem_text = ""
    if args.context_file and Path(args.context_file).is_file():
        problem_text = Path(args.context_file).read_text(encoding="utf-8", errors="replace").strip()
    if not problem_text:
        problem_text = os.getenv("AI_PROBLEM_CONTEXT", "").strip()
    if not problem_text:
        problem_text = "No error log provided; inspect recent code health only."

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    run_id = os.getenv("GITHUB_RUN_ID", "local")
    repo = os.getenv("GITHUB_REPOSITORY", "")
    run_url = f"https://github.com/{repo}/actions/runs/{run_id}" if repo and run_id != "local" else ""

    files = select_relevant_files(problem_text)
    messages = build_prompt(problem_text, files)

    try:
        result = call_llm(messages)
    except Exception as exc:
        report = f"## AI 檢查失敗\n\n未能產生修補提案：`{exc}`\n"
        (out_dir / "report.md").write_text(report, encoding="utf-8")
        (out_dir / "summary.json").write_text(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), encoding="utf-8")
        notify_telegram(f"[AI 檢查通知] 未能產生修補提案：{exc}\n{run_url}")
        return 0

    summary = str(result.get("summary", "（無說明）")).strip()
    model_used = str(result.get("_model", ""))
    edits = result.get("edits") if isinstance(result.get("edits"), list) else []

    applied, edit_errors = apply_edits(edits)
    diff_text = get_git_diff() if applied else ""
    checks_ok = False
    check_output = ""
    if diff_text:
        checks_ok, check_output = run_checks()
    else:
        check_output = "沒有套用任何程式碼修改。"

    (out_dir / "fix.patch").write_text(diff_text, encoding="utf-8")
    meta = {
        "ok": bool(diff_text and checks_ok),
        "run_id": run_id,
        "model": model_used,
        "files_inspected": files,
        "files_edited": sorted(set(applied)),
        "edit_errors": edit_errors,
        "checks_ok": checks_ok,
        "summary": summary,
    }
    (out_dir / "summary.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    status_line = "已通過全部檢查與測試，等待你確認後套用" if meta["ok"] else "尚未通過自動套用條件（僅提供診斷）"
    lines = [
        f"## AI 系統檢查與修補提案（未修改 GitHub）",
        f"- 狀態：**{status_line}**",
        f"- 模型：`{model_used}`",
        f"- 檢查檔案：{', '.join(f'`{f}`' for f in files) or '無'}",
        f"- 擬修改檔案：{', '.join(f'`{f}`' for f in meta['files_edited']) or '無'}",
        f"\n### 診斷說明\n{summary}\n",
    ]
    if edit_errors:
        lines.append("### 套用略過／錯誤\n" + "\n".join(f"- {e}" for e in edit_errors) + "\n")
    if diff_text:
        lines.append("### 擬套用的 Diff\n```diff\n" + diff_text[:6000] + "\n```\n")
        lines.append(f"### 測試結果（{'PASS' if checks_ok else 'FAIL'}）\n```text\n{check_output}\n```\n")
    if meta["ok"]:
        lines.append(
            "### 確認套用方式\n"
            "此流程為 **唯讀模式**，不會自動改動 GitHub 任何內容。\n"
            f"確認無誤後，請至 **Actions → AI Apply Fix → Run workflow**，填入：\n"
            f"- `run_id`: `{run_id}`\n"
            f"- `confirm`: `YES`\n"
            "系統會自動開新分支並建立 Draft PR 供你最後審核合併。"
        )
    report_md = "\n".join(lines) + "\n"
    (out_dir / "report.md").write_text(report_md, encoding="utf-8")

    tg_msg = (
        f"[AI 檢查提案 — 未修改 GitHub]\n"
        f"狀態：{status_line}\n"
        f"摘要：{summary[:500]}\n"
        + (f"確認套用 run_id：{run_id}\n" if meta["ok"] else "")
        + (f"連結：{run_url}" if run_url else "")
    )
    notify_telegram(tg_msg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
