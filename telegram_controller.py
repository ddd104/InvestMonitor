from __future__ import annotations

import logging
import os
import sys
import json
import time
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

from command_handlers import handle_command, handle_natural_language
from command_security import is_allowed_chat, redact_sensitive, validate_command_text
from common import DISCLAIMER, HTTP_HEADERS, LOG_PATH, ROOT_DIR, clip_text, ensure_disclaimer, load_config, load_state, save_state


COMMAND_LOG_PATH = ROOT_DIR / "logs" / "telegram_commands.log"
LOGGER = logging.getLogger("telegram_controller")
COMMAND_LOGGER = logging.getLogger("telegram_commands")


def setup_logging() -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(LOG_PATH, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )

    COMMAND_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not COMMAND_LOGGER.handlers:
        handler = logging.FileHandler(COMMAND_LOG_PATH, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        COMMAND_LOGGER.addHandler(handler)
        COMMAND_LOGGER.setLevel(logging.INFO)
        COMMAND_LOGGER.propagate = False


def telegram_api_url(token: str, method: str) -> str:
    return f"https://api.telegram.org/bot{token}/{method}"


def get_controller_state() -> dict[str, Any]:
    state = load_state()
    controller_state = state.setdefault("telegram_controller", {})
    return controller_state


def save_last_update_id(update_id: int) -> None:
    state = load_state()
    controller_state = state.setdefault("telegram_controller", {})
    controller_state["last_update_id"] = update_id
    save_state(state)


def fetch_updates(token: str, offset: int | None, timeout_seconds: int) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"limit": 50, "timeout": 0, "allowed_updates": json.dumps(["message"])}
    if offset is not None:
        params["offset"] = offset
    response = telegram_request(
        "get",
        token,
        "getUpdates",
        timeout_seconds,
        params=params,
    )
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError(str(payload)[:300])
    updates = payload.get("result", [])
    return updates if isinstance(updates, list) else []


def telegram_request(method_name: str, token: str, api_method: str, timeout_seconds: int, **kwargs: Any) -> requests.Response:
    url = telegram_api_url(token, api_method)
    last_exc: requests.RequestException | None = None
    for attempt in range(1, 4):
        try:
            response = requests.request(
                method_name,
                url,
                headers=HTTP_HEADERS,
                timeout=timeout_seconds,
                **kwargs,
            )
            response.raise_for_status()
            return response
        except requests.RequestException as exc:
            last_exc = exc
            LOGGER.warning(
                "Telegram %s 第 %s 次请求失败：%s",
                api_method,
                attempt,
                exc.__class__.__name__,
            )
            if attempt < 3:
                time.sleep(attempt)
    raise RuntimeError(f"Telegram {api_method} 请求失败：{last_exc.__class__.__name__ if last_exc else 'UnknownError'}")


def split_reply(text: str, limit: int = 3500) -> list[str]:
    normalized = ensure_disclaimer(text)
    if len(normalized) <= limit:
        return [normalized]

    chunks: list[str] = []
    current = ""
    for line in normalized.splitlines():
        candidate = f"{current}\n{line}".strip() if current else line
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(ensure_disclaimer(current))
        current = line
    if current:
        chunks.append(ensure_disclaimer(current))
    return chunks


def send_reply(token: str, chat_id: int | str, text: str, timeout_seconds: int) -> bool:
    ok = True
    for chunk in split_reply(text):
        payload = {
            "chat_id": chat_id,
            "text": chunk,
            "disable_web_page_preview": True,
        }
        try:
            telegram_request("post", token, "sendMessage", timeout_seconds, json=payload)
        except RuntimeError as exc:
            LOGGER.error("Telegram 回复发送失败：%s", exc)
            ok = False
            break
    return ok


def extract_message(update: dict[str, Any]) -> tuple[int | None, str, str]:
    message = update.get("message")
    if not isinstance(message, dict):
        return None, "", ""
    chat = message.get("chat")
    if not isinstance(chat, dict):
        return None, "", ""
    chat_id = chat.get("id")
    text = str(message.get("text") or "").strip()
    username = ""
    from_user = message.get("from")
    if isinstance(from_user, dict):
        username = str(from_user.get("username") or from_user.get("id") or "")
    try:
        return int(chat_id), text, username
    except (TypeError, ValueError):
        return None, text, username


def log_command(chat_id: int | str, username: str, status: str, text: str) -> None:
    COMMAND_LOGGER.info(
        "chat_id=%s user=%s status=%s command=%s",
        chat_id,
        username or "-",
        status,
        redact_sensitive(text),
    )


def handle_update(token: str, update: dict[str, Any], timeout_seconds: int) -> None:
    update_id = int(update.get("update_id"))
    chat_id, text, username = extract_message(update)
    if chat_id is None or not text:
        save_last_update_id(update_id)
        return

    if not is_allowed_chat(chat_id):
        log_command(chat_id, username, "unauthorized_ignored", text)
        save_last_update_id(update_id)
        return

    validation = validate_command_text(text)
    if not validation.ok:
        if validation.error == "non_command":
            try:
                result = handle_natural_language(text, chat_id)
                status = "natural_ok" if result.ok else "natural_unmatched"
                log_command(chat_id, username, status, text)
                if not send_reply(token, chat_id, result.text, timeout_seconds):
                    log_command(chat_id, username, "reply_failed", text)
            except Exception as exc:
                LOGGER.exception("Telegram 自然语言处理失败")
                log_command(chat_id, username, f"natural_exception:{exc.__class__.__name__}", text)
                send_reply(token, chat_id, "自然语言处理失败，请查看日志文件。", timeout_seconds)
            save_last_update_id(update_id)
            return
        log_command(chat_id, username, "rejected", text)
        send_reply(token, chat_id, validation.error, timeout_seconds)
        save_last_update_id(update_id)
        return

    try:
        result = handle_command(text, chat_id)
        status = "ok" if result.ok else "error"
        log_command(chat_id, username, status, text)
        if not send_reply(token, chat_id, result.text, timeout_seconds):
            log_command(chat_id, username, "reply_failed", text)
    except Exception as exc:
        LOGGER.exception("Telegram 命令处理失败")
        log_command(chat_id, username, f"exception:{exc.__class__.__name__}", text)
        send_reply(token, chat_id, "命令处理失败，请查看 logs/telegram_commands.log。", timeout_seconds)
    finally:
        save_last_update_id(update_id)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    setup_logging()
    load_dotenv(ROOT_DIR / ".env")
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    allowed_chat_ids = os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").strip()
    if not token:
        LOGGER.error("未配置 TELEGRAM_BOT_TOKEN。")
        return 2
    if not allowed_chat_ids:
        LOGGER.error("未配置 TELEGRAM_ALLOWED_CHAT_IDS，所有 Telegram 控制命令都会被拒绝。")
        return 2

    config = load_config()
    timeout_seconds = int(config.get("request_timeout_seconds", 15))
    controller_state = get_controller_state()
    last_update_id = controller_state.get("last_update_id")
    if isinstance(last_update_id, int) or (isinstance(last_update_id, str) and last_update_id.isdigit()):
        offset = int(last_update_id) + 1
    else:
        offset = None

    try:
        updates = fetch_updates(token, offset, timeout_seconds)
    except Exception as exc:
        LOGGER.error("getUpdates 失败：%s", exc.__class__.__name__)
        return 1

    if not updates:
        LOGGER.info("Telegram 无新消息。%s", DISCLAIMER)
        return 0

    for update in updates:
        try:
            handle_update(token, update, timeout_seconds)
        except Exception:
            LOGGER.exception("Telegram update 处理失败：%s", clip_text(str(update), 300))

    LOGGER.info("Telegram 控制器处理完成：%s 条。%s", len(updates), DISCLAIMER)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
