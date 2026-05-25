from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import feedparser
import requests
from dotenv import load_dotenv


ROOT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = ROOT_DIR / "config.json"
STATE_PATH = ROOT_DIR / "state.json"
LOG_PATH = ROOT_DIR / "logs" / "monitor.log"

DISCLAIMER = "仅信息提醒，不是买卖建议，不自动交易。"
HTTP_HEADERS = {
    "User-Agent": "InvestMonitor/1.0 (+local Windows RSS monitor)",
}
NO_CHANNELS_WARNED = False


def setup_logging() -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.FileHandler(LOG_PATH, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_json_file(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return default

    try:
        with path.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except json.JSONDecodeError as exc:
        logging.error("JSON 解析失败：%s (%s)", path.name, exc)
        return default

    if not isinstance(data, dict):
        logging.warning("%s 顶层结构不是对象，已使用默认值。", path.name)
        return default

    return data


def save_json_file(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    with temp_path.open("w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
        file.write("\n")
    temp_path.replace(path)


def default_state() -> dict[str, Any]:
    return {
        "notified_entries": {},
        "price_alerts": {},
    }


def normalize_sources(config: dict[str, Any]) -> list[dict[str, str]]:
    sources = config.get("rss_sources", [])
    normalized: list[dict[str, str]] = []

    if not isinstance(sources, list):
        logging.warning("config.json 中 rss_sources 应为数组。")
        return normalized

    for item in sources:
        if isinstance(item, str):
            url = item.strip()
            name = url
        elif isinstance(item, dict):
            url = str(item.get("url", "")).strip()
            name = str(item.get("name") or url).strip()
        else:
            continue

        if url:
            normalized.append({"name": name or url, "url": url})

    return normalized


def normalize_terms(config: dict[str, Any]) -> list[str]:
    terms: list[str] = []

    keywords = config.get("keywords", [])
    if isinstance(keywords, list):
        terms.extend(str(keyword).strip() for keyword in keywords)
    else:
        logging.warning("config.json 中 keywords 应为数组。")

    watchlist = config.get("watchlist", [])
    if isinstance(watchlist, list):
        for item in watchlist:
            if isinstance(item, str):
                terms.append(item.strip())
            elif isinstance(item, dict):
                for field in ("symbol", "name"):
                    value = str(item.get(field, "")).strip()
                    if value:
                        terms.append(value)
                aliases = item.get("aliases", [])
                if isinstance(aliases, list):
                    terms.extend(str(alias).strip() for alias in aliases)
    else:
        logging.warning("config.json 中 watchlist 应为数组。")

    seen: set[str] = set()
    unique_terms: list[str] = []
    for term in terms:
        folded = term.casefold()
        if term and folded not in seen:
            seen.add(folded)
            unique_terms.append(term)

    return unique_terms


def strip_html(value: str) -> str:
    without_tags = re.sub(r"<[^>]+>", " ", value)
    unescaped = html.unescape(without_tags)
    return re.sub(r"\s+", " ", unescaped).strip()


def entry_text(entry: Any) -> str:
    parts = [
        str(entry.get("title", "")),
        str(entry.get("summary", "")),
        str(entry.get("description", "")),
    ]

    content = entry.get("content", [])
    if isinstance(content, list):
        parts.extend(str(item.get("value", "")) for item in content if isinstance(item, dict))

    return strip_html(" ".join(parts))


def find_matched_terms(text: str, terms: list[str]) -> list[str]:
    folded_text = text.casefold()
    return [term for term in terms if term.casefold() in folded_text]


def stable_entry_key(source_name: str, entry: Any) -> str:
    raw_parts = [
        source_name,
        str(entry.get("id", "")),
        str(entry.get("guid", "")),
        str(entry.get("link", "")),
        str(entry.get("title", "")),
        str(entry.get("published", "")),
        str(entry.get("updated", "")),
    ]
    raw_key = "|".join(part for part in raw_parts if part)
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def clip_text(value: str, max_length: int = 500) -> str:
    if len(value) <= max_length:
        return value
    return value[: max_length - 3].rstrip() + "..."


def build_rss_message(source_name: str, entry: Any, matched_terms: list[str]) -> str:
    title = strip_html(str(entry.get("title", "无标题")))
    link = str(entry.get("link", "")).strip()
    published = str(entry.get("published") or entry.get("updated") or "").strip()
    summary = clip_text(entry_text(entry), 420)

    lines = [
        "投资信息监控提醒",
        f"来源：{source_name}",
        f"命中：{', '.join(matched_terms)}",
        f"标题：{title}",
    ]
    if published:
        lines.append(f"时间：{published}")
    if link:
        lines.append(f"链接：{link}")
    if summary and summary != title:
        lines.append(f"摘要：{summary}")
    lines.append("")
    lines.append(DISCLAIMER)
    return "\n".join(lines)


def env_list(name: str) -> list[str]:
    raw_value = os.getenv(name, "")
    return [item.strip().casefold() for item in raw_value.split(",") if item.strip()]


def resolve_channels() -> list[str]:
    configured = env_list("NOTIFY_CHANNELS")
    valid_channels = ["telegram", "feishu", "dingtalk"]

    if "all" in configured:
        return valid_channels

    if configured:
        unknown = sorted(set(configured) - set(valid_channels))
        if unknown:
            logging.warning("忽略未知通知渠道：%s", ", ".join(unknown))
        return [channel for channel in valid_channels if channel in configured]

    auto_channels: list[str] = []
    if os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"):
        auto_channels.append("telegram")
    if os.getenv("FEISHU_WEBHOOK_URL"):
        auto_channels.append("feishu")
    if os.getenv("DINGTALK_WEBHOOK_URL"):
        auto_channels.append("dingtalk")
    return auto_channels


def post_json(label: str, url: str, payload: dict[str, Any], timeout: int) -> bool:
    try:
        response = requests.post(url, json=payload, timeout=timeout, headers=HTTP_HEADERS)
    except requests.RequestException as exc:
        logging.error("%s 通知发送失败：%s", label, exc.__class__.__name__)
        return False

    if 200 <= response.status_code < 300:
        return True

    logging.error("%s 通知发送失败：HTTP %s %s", label, response.status_code, response.text[:300])
    return False


def send_telegram(message: str, timeout: int) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        logging.warning("Telegram 未配置 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID。")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": message,
        "disable_web_page_preview": True,
    }
    return post_json("Telegram", url, payload, timeout)


def feishu_sign(secret: str, timestamp: str) -> str:
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"), b"", hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def send_feishu(message: str, timeout: int) -> bool:
    webhook_url = os.getenv("FEISHU_WEBHOOK_URL", "").strip()
    if not webhook_url:
        logging.warning("飞书未配置 FEISHU_WEBHOOK_URL。")
        return False

    payload: dict[str, Any] = {
        "msg_type": "text",
        "content": {"text": message},
    }

    secret = os.getenv("FEISHU_SECRET", "").strip()
    if secret:
        timestamp = str(int(datetime.now().timestamp()))
        payload["timestamp"] = timestamp
        payload["sign"] = feishu_sign(secret, timestamp)

    return post_json("飞书", webhook_url, payload, timeout)


def dingtalk_signed_url(webhook_url: str, secret: str) -> str:
    timestamp = str(int(datetime.now().timestamp() * 1000))
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256).digest()
    sign = quote(base64.b64encode(digest).decode("utf-8"), safe="")
    separator = "&" if "?" in webhook_url else "?"
    return f"{webhook_url}{separator}{urlencode({'timestamp': timestamp})}&sign={sign}"


def send_dingtalk(message: str, timeout: int) -> bool:
    webhook_url = os.getenv("DINGTALK_WEBHOOK_URL", "").strip()
    if not webhook_url:
        logging.warning("钉钉未配置 DINGTALK_WEBHOOK_URL。")
        return False

    secret = os.getenv("DINGTALK_SECRET", "").strip()
    url = dingtalk_signed_url(webhook_url, secret) if secret else webhook_url
    payload = {
        "msgtype": "text",
        "text": {"content": message},
    }
    return post_json("钉钉", url, payload, timeout)


def send_notifications(message: str, timeout: int) -> list[str]:
    global NO_CHANNELS_WARNED

    channels = resolve_channels()
    if not channels:
        if not NO_CHANNELS_WARNED:
            logging.warning("没有可用通知渠道。请在 .env 中配置 NOTIFY_CHANNELS 和对应凭据。")
            NO_CHANNELS_WARNED = True
        return []

    sent_channels: list[str] = []
    senders = {
        "telegram": send_telegram,
        "feishu": send_feishu,
        "dingtalk": send_dingtalk,
    }

    for channel in channels:
        if senders[channel](message, timeout):
            sent_channels.append(channel)
            logging.info("已发送通知：%s", channel)

    return sent_channels


def fetch_feed_entries(source: dict[str, str], timeout: int) -> list[Any]:
    try:
        response = requests.get(source["url"], timeout=timeout, headers=HTTP_HEADERS)
        response.raise_for_status()
    except requests.RequestException as exc:
        logging.error("RSS 抓取失败：%s (%s)", source["name"], exc.__class__.__name__)
        return []

    parsed = feedparser.parse(response.content)
    if parsed.bozo:
        logging.warning("RSS 解析可能不完整：%s", source["name"])
    return list(parsed.entries)


def scan_rss(config: dict[str, Any], state: dict[str, Any], timeout: int) -> int:
    sources = normalize_sources(config)
    terms = normalize_terms(config)
    max_items = int(config.get("max_items_per_source", 30))
    notified_entries = state.setdefault("notified_entries", {})
    sent_count = 0

    if not sources:
        logging.warning("未配置 RSS 源。")
        return sent_count
    if not terms:
        logging.warning("未配置关键词或监控标的。")
        return sent_count

    for source in sources:
        entries = fetch_feed_entries(source, timeout)
        logging.info("RSS 源 %s 获取到 %s 条。", source["name"], len(entries))

        for entry in entries[:max_items]:
            text = entry_text(entry)
            matched_terms = find_matched_terms(text, terms)
            if not matched_terms:
                continue

            entry_key = stable_entry_key(source["name"], entry)
            if entry_key in notified_entries:
                continue

            message = build_rss_message(source["name"], entry, matched_terms)
            sent_channels = send_notifications(message, timeout)
            if sent_channels:
                notified_entries[entry_key] = {
                    "source": source["name"],
                    "title": strip_html(str(entry.get("title", ""))),
                    "link": str(entry.get("link", "")),
                    "matched_terms": matched_terms,
                    "sent_channels": sent_channels,
                    "notified_at": utc_now_iso(),
                }
                sent_count += 1

    return sent_count


def normalize_price_thresholds(config: dict[str, Any]) -> dict[str, dict[str, float]]:
    raw_thresholds = config.get("price_thresholds", {})
    thresholds: dict[str, dict[str, float]] = {}

    if not isinstance(raw_thresholds, dict):
        logging.warning("config.json 中 price_thresholds 应为对象。")
        return thresholds

    for symbol, rule in raw_thresholds.items():
        if not isinstance(rule, dict):
            continue

        normalized_rule: dict[str, float] = {}
        for direction in ("above", "below"):
            if direction not in rule:
                continue
            try:
                normalized_rule[direction] = float(rule[direction])
            except (TypeError, ValueError):
                logging.warning("价格阈值无效：%s.%s", symbol, direction)

        if normalized_rule:
            thresholds[str(symbol).strip()] = normalized_rule

    return thresholds


def fetch_yahoo_price(symbol: str, timeout: int) -> float | None:
    encoded_symbol = quote(symbol, safe="")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded_symbol}"
    params = {"range": "1d", "interval": "1m"}

    try:
        response = requests.get(url, params=params, timeout=timeout, headers=HTTP_HEADERS)
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        logging.error("价格抓取失败：%s (%s)", symbol, exc.__class__.__name__)
        return None

    try:
        result = data["chart"]["result"][0]
        meta = result["meta"]
    except (KeyError, IndexError, TypeError):
        logging.error("价格数据格式异常：%s", symbol)
        return None

    price = meta.get("regularMarketPrice") or meta.get("previousClose")
    try:
        return float(price)
    except (TypeError, ValueError):
        logging.error("价格数据为空：%s", symbol)
        return None


def threshold_key(symbol: str, direction: str, target: float) -> str:
    raw = f"{symbol}:{direction}:{target}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_price_message(symbol: str, price: float, direction: str, target: float) -> str:
    direction_text = "高于" if direction == "above" else "低于"
    return "\n".join(
        [
            "投资价格阈值提醒",
            f"标的：{symbol}",
            f"当前价格：{price}",
            f"触发条件：{direction_text} {target}",
            "",
            DISCLAIMER,
        ]
    )


def scan_price_thresholds(config: dict[str, Any], state: dict[str, Any], timeout: int) -> int:
    thresholds = normalize_price_thresholds(config)
    price_alerts = state.setdefault("price_alerts", {})
    sent_count = 0

    if not thresholds:
        logging.info("未配置价格阈值，跳过价格监控。")
        return sent_count

    for symbol, rule in thresholds.items():
        price = fetch_yahoo_price(symbol, timeout)
        if price is None:
            continue

        logging.info("当前价格：%s = %s", symbol, price)

        for direction, target in rule.items():
            crossed = price >= target if direction == "above" else price <= target
            key = threshold_key(symbol, direction, target)
            alert_state = price_alerts.get(key, {})
            was_active = bool(alert_state.get("active"))

            if crossed and not was_active:
                message = build_price_message(symbol, price, direction, target)
                sent_channels = send_notifications(message, timeout)
                if sent_channels:
                    price_alerts[key] = {
                        "symbol": symbol,
                        "direction": direction,
                        "target": target,
                        "active": True,
                        "last_price": price,
                        "sent_channels": sent_channels,
                        "notified_at": utc_now_iso(),
                    }
                    sent_count += 1
            elif not crossed and was_active:
                alert_state["active"] = False
                alert_state["last_price"] = price
                alert_state["reset_at"] = utc_now_iso()
                price_alerts[key] = alert_state

    return sent_count


def main() -> int:
    setup_logging()
    load_dotenv(ROOT_DIR / ".env")

    logging.info("InvestMonitor 开始运行。")
    if not CONFIG_PATH.exists():
        logging.error("未找到 config.json。")
        return 2

    config = load_json_file(CONFIG_PATH, {})
    state = load_json_file(STATE_PATH, default_state())
    timeout = int(config.get("request_timeout_seconds", 15))

    rss_sent = scan_rss(config, state, timeout)
    price_sent = scan_price_thresholds(config, state, timeout)
    save_json_file(STATE_PATH, state)

    logging.info("运行结束。RSS 通知 %s 条，价格通知 %s 条。", rss_sent, price_sent)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
