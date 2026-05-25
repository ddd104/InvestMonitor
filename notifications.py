from __future__ import annotations

import base64
import hmac
import logging
import os
from datetime import datetime
from datetime import timezone
from typing import Any
from urllib.parse import quote, urlencode

import requests

from common import DISCLAIMER, HTTP_HEADERS, clip_text, ensure_disclaimer, json_loads, load_state


NO_CHANNELS_WARNED = False


def notifications_are_paused() -> tuple[bool, str]:
    state = load_state()
    controller_state = state.get("telegram_controller", {})
    paused_until = str(controller_state.get("paused_until") or "")
    if not paused_until:
        return False, ""
    try:
        dt = datetime.fromisoformat(paused_until)
    except ValueError:
        return False, ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    if dt > datetime.now(timezone.utc):
        return True, paused_until
    return False, ""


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
        "text": ensure_disclaimer(message),
        "disable_web_page_preview": True,
    }
    return post_json("Telegram", url, payload, timeout)


def feishu_sign(secret: str, timestamp: str) -> str:
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"), b"", digestmod="sha256").digest()
    return base64.b64encode(digest).decode("utf-8")


def send_feishu(message: str, timeout: int) -> bool:
    webhook_url = os.getenv("FEISHU_WEBHOOK_URL", "").strip()
    if not webhook_url:
        logging.warning("飞书未配置 FEISHU_WEBHOOK_URL。")
        return False

    payload: dict[str, Any] = {
        "msg_type": "text",
        "content": {"text": ensure_disclaimer(message)},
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
    digest = hmac.new(secret.encode("utf-8"), string_to_sign.encode("utf-8"), digestmod="sha256").digest()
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
        "text": {"content": ensure_disclaimer(message)},
    }
    return post_json("钉钉", url, payload, timeout)


def send_notifications(message: str, timeout: int = 15) -> list[str]:
    global NO_CHANNELS_WARNED

    paused, paused_until = notifications_are_paused()
    if paused:
        logging.info("通知已暂停至 %s，跳过发送。%s", paused_until, DISCLAIMER)
        return []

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


def format_tickers(raw_tickers: str | list[dict[str, Any]]) -> str:
    tickers = json_loads(raw_tickers, []) if isinstance(raw_tickers, str) else raw_tickers
    if not tickers:
        return "暂无明确关联"
    parts = []
    for ticker in tickers[:8]:
        symbol = ticker.get("symbol", "")
        name = ticker.get("name", "")
        industry = ticker.get("industry", "")
        label = " / ".join(part for part in (symbol, name, industry) if part)
        if label:
            parts.append(label)
    return "；".join(parts) or "暂无明确关联"


def format_list(value: str | list[str], default: str = "暂无明确关联") -> str:
    items = json_loads(value, []) if isinstance(value, str) else value
    if not items:
        return default
    return "、".join(str(item) for item in items[:10])


def format_news_time(event: dict[str, Any]) -> str:
    return (
        str(event.get("published_at") or "")
        or str(event.get("last_seen_at") or "")
        or str(event.get("first_seen_at") or "")
        or "暂无明确时间"
    )


def fallback_analysis_conclusion(event: dict[str, Any]) -> str:
    industries = format_list(event.get("related_industries", []), "相关产业链")
    event_type = str(event.get("event_type") or "unknown")
    if event_type in {"technology_breakthrough", "export_control", "supply_chain_shortage"}:
        return f"未来几天重点观察 {industries} 的订单、供给和政策反馈，先做信息跟踪，不形成交易指令。"
    if event_type in {"energy_shock", "commodity_move", "inflation", "rate_cut"}:
        return f"未来几天重点观察宏观数据、成本传导和资金风险偏好，先做信息跟踪，不形成交易指令。"
    return f"未来几天重点观察 {industries} 的权威披露和多来源验证，先做信息跟踪，不形成交易指令。"


def format_analysis_conclusion(event: dict[str, Any]) -> str:
    return str(event.get("analysis_conclusion") or fallback_analysis_conclusion(event))


def format_event_notification(event: dict[str, Any], title: str | None = None) -> str:
    source_urls = json_loads(event.get("source_urls"), []) if isinstance(event.get("source_urls"), str) else event.get("source_urls", [])
    links = "\n".join(f"- {url}" for url in source_urls[:5]) or "- 暂无来源链接"
    headline = title or event.get("title") or "投资信息事件提醒"

    lines = [
        "高优先级投资信息提醒",
        f"标题：{headline}",
        f"新闻时间：{format_news_time(event)}",
        f"事件类型：{event.get('event_type', 'unknown')}",
        f"优先级：{event.get('priority', 'unknown')}，评分：{event.get('score', 0)}",
        f"简介：{clip_text(str(event.get('summary') or headline), 220)}",
        f"分析结论：{format_analysis_conclusion(event)}",
        f"触发原因：{event.get('trigger_reason') or '命中配置的事件关键词'}",
        f"相关行业：{format_list(event.get('related_industries', []))}",
        f"相关股票：{format_tickers(event.get('related_tickers', []))}",
        f"风险：{event.get('risks') or '仍需人工核验事实、时间和影响范围'}",
        "来源链接：",
        links,
        "",
        DISCLAIMER,
    ]
    return "\n".join(lines)


def format_digest_notification(events: list[dict[str, Any]], report_path: str | None = None) -> str:
    lines = ["中优先级事件汇总"]
    for event in events[:12]:
        lines.extend(
            [
                "",
                f"标题：{clip_text(str(event.get('title', '无标题')), 120)}",
                f"新闻时间：{format_news_time(event)}",
                f"事件类型：{event.get('event_type')}",
                f"简介：{clip_text(str(event.get('summary') or event.get('title') or '无摘要'), 180)}",
                f"分析结论：{format_analysis_conclusion(event)}",
                f"触发原因：{clip_text(str(event.get('trigger_reason') or '命中配置的事件关键词'), 160)}",
                f"相关行业：{format_list(event.get('related_industries', []))}",
                f"相关股票：{format_tickers(event.get('related_tickers', []))}",
                f"风险：{event.get('risks') or '仍需人工核验事实、时间和影响范围'}",
            ]
        )
        source_urls = json_loads(event.get("source_urls"), [])
        if source_urls:
            lines.append(f"来源链接：{source_urls[0]}")

    if report_path:
        lines.extend(["", f"本地报告：{report_path}"])
    lines.extend(["", DISCLAIMER])
    return "\n".join(lines)
