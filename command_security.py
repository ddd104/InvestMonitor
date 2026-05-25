from __future__ import annotations

import os
import re
from dataclasses import dataclass


ALLOWED_COMMANDS = {
    "/start",
    "/help",
    "/status",
    "/latest",
    "/digest",
    "/scan_now",
    "/analyze_latest",
    "/reanalyze",
    "/watch",
    "/ignore",
    "/keywords",
    "/add_keyword",
    "/remove_keyword",
    "/queries",
    "/add_query",
    "/remove_query",
    "/watchlist",
    "/add_ticker",
    "/remove_ticker",
    "/thresholds",
    "/set_threshold",
    "/remove_threshold",
    "/pause",
    "/resume",
    "/confirm",
    "/cancel",
}

FORBIDDEN_COMMANDS = {
    "/buy",
    "/sell",
    "/trade",
    "/order",
    "/cancel_order",
    "/broker",
    "/login",
    "/exec",
    "/shell",
    "/cmd",
    "/powershell",
    "/python",
    "/codex",
}

TRADING_PATTERNS = [
    r"买入",
    r"卖出",
    r"下单",
    r"撤单",
    r"登录券商",
    r"\bbuy\b",
    r"\bsell\b",
    r"\border\b",
    r"\bbroker\b",
]

SENSITIVE_PATTERNS = [
    r"\.env",
    r"(api[_ -]?key|token|password|passwd|secret|webhook)\s*[=:]",
    r"验证码",
    r"密码",
    r"密钥",
]

LOG_REDACTION_PATTERNS = [
    re.compile(pattern, re.IGNORECASE) for pattern in SENSITIVE_PATTERNS
]


@dataclass(frozen=True)
class CommandValidation:
    ok: bool
    command: str
    error: str = ""


def allowed_chat_ids_from_env() -> set[str]:
    raw_value = os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "")
    return {item.strip() for item in raw_value.split(",") if item.strip()}


def is_allowed_chat(chat_id: int | str) -> bool:
    return str(chat_id) in allowed_chat_ids_from_env()


def normalize_command(raw_command: str) -> str:
    command = raw_command.strip().split()[0] if raw_command.strip() else ""
    command = command.split("@", 1)[0]
    return command.casefold()


def contains_any_pattern(text: str, patterns: list[str]) -> bool:
    return any(re.search(pattern, text, flags=re.IGNORECASE) for pattern in patterns)


def validate_command_text(text: str) -> CommandValidation:
    normalized = text.strip()
    if not normalized:
        return CommandValidation(False, "", "空消息。")
    if len(normalized) > 2048:
        return CommandValidation(False, "", "命令过长，已拒绝。")
    command = normalize_command(normalized) if normalized.startswith("/") else ""
    if command in FORBIDDEN_COMMANDS or contains_any_pattern(normalized, TRADING_PATTERNS):
        return CommandValidation(False, command, "交易相关请求不受支持。")
    if contains_any_pattern(normalized, SENSITIVE_PATTERNS):
        return CommandValidation(False, command, "不允许通过远程消息更新密钥、令牌、密码或回调密钥。")
    if not normalized.startswith("/"):
        return CommandValidation(False, "", "non_command")
    if command not in ALLOWED_COMMANDS:
        return CommandValidation(False, command, "未知或未授权命令。发送 /help 查看支持列表。")
    return CommandValidation(True, command)


def redact_sensitive(text: str) -> str:
    redacted = text
    for pattern in LOG_REDACTION_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    return redacted[:500]
