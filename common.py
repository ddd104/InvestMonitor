from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


ROOT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = ROOT_DIR / "config.json"
STATE_PATH = ROOT_DIR / "state.json"
LOG_PATH = ROOT_DIR / "logs" / "monitor.log"
DATA_DIR = ROOT_DIR / "data"
DB_PATH = DATA_DIR / "monitor.db"
REPORTS_DIR = ROOT_DIR / "reports"

DISCLAIMER = "仅信息提醒，不是买卖建议，不自动交易。"
HTTP_HEADERS = {
    "User-Agent": "InvestMonitor/2.0 (+local Windows information monitor)",
}


def setup_logging(module_name: str = "invest_monitor") -> logging.Logger:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(module_name)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(LOG_PATH, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )
    return logger


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def local_now() -> datetime:
    return datetime.now().astimezone()


def load_json_file(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return default

    try:
        with path.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except json.JSONDecodeError as exc:
        logging.getLogger(__name__).error("JSON 解析失败：%s (%s)", path.name, exc)
        return default

    if not isinstance(data, dict):
        logging.getLogger(__name__).warning("%s 顶层结构不是对象，已使用默认值。", path.name)
        return default

    return data


def save_json_file(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    with temp_path.open("w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
        file.write("\n")
    temp_path.replace(path)


def load_config() -> dict[str, Any]:
    return load_json_file(CONFIG_PATH, {})


def default_state() -> dict[str, Any]:
    return {
        "notified_entries": {},
        "price_alerts": {},
        "processed_urls": {},
        "title_hashes": {},
        "event_hashes": {},
    }


def load_state() -> dict[str, Any]:
    state = load_json_file(STATE_PATH, default_state())
    for key, value in default_state().items():
        state.setdefault(key, value)
    return state


def save_state(state: dict[str, Any]) -> None:
    save_json_file(STATE_PATH, state)


def strip_html(value: str) -> str:
    without_tags = re.sub(r"<[^>]+>", " ", value or "")
    unescaped = html.unescape(without_tags)
    return re.sub(r"\s+", " ", unescaped).strip()


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", strip_html(value)).strip()


def hash_text(value: str) -> str:
    return hashlib.sha256(normalize_space(value).casefold().encode("utf-8")).hexdigest()


def clip_text(value: str, max_length: int = 600) -> str:
    value = normalize_space(value)
    if len(value) <= max_length:
        return value
    return value[: max_length - 3].rstrip() + "..."


def safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def json_loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return default


def ensure_disclaimer(text: str) -> str:
    if DISCLAIMER in text:
        return text
    return f"{text.rstrip()}\n\n{DISCLAIMER}"
