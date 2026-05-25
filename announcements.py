from __future__ import annotations

import logging
import os
from typing import Any
from urllib.parse import quote

import feedparser
import requests
from dotenv import load_dotenv

import db
from analyzer import analyze_article, load_universe_for_db
from common import (
    CONFIG_PATH,
    DISCLAIMER,
    HTTP_HEADERS,
    ROOT_DIR,
    clip_text,
    hash_text,
    load_config,
    load_state,
    normalize_space,
    save_state,
    setup_logging,
    utc_now_iso,
)
from notifications import format_event_notification, send_notifications
from scoring import score_event


LOGGER = logging.getLogger("announcements")


ANNOUNCEMENT_KEYWORDS = [
    "重大合同",
    "中标",
    "订单",
    "回购",
    "减持",
    "业绩预告",
    "并购",
    "收购",
    "诉讼",
    "监管处罚",
    "major contract",
    "award",
    "repurchase",
    "buyback",
    "guidance",
    "merger",
    "acquisition",
    "lawsuit",
    "penalty",
]


def normalize_sources(config: dict[str, Any]) -> list[dict[str, str]]:
    raw_sources = config.get("announcement_sources", [])
    if not isinstance(raw_sources, list):
        LOGGER.warning("config.json 中 announcement_sources 应为数组。")
        return []

    sources: list[dict[str, str]] = []
    for item in raw_sources:
        if isinstance(item, str):
            url = item.strip()
            name = url
        elif isinstance(item, dict):
            url = str(item.get("url", "")).strip()
            name = str(item.get("name") or url).strip()
        else:
            continue
        if url:
            sources.append({"name": name or url, "url": url})
    return sources


def entry_summary(entry: Any) -> str:
    parts = [str(entry.get("summary", "")), str(entry.get("description", ""))]
    content = entry.get("content", [])
    if isinstance(content, list):
        parts.extend(str(item.get("value", "")) for item in content if isinstance(item, dict))
    return clip_text(" ".join(parts), 700)


def fetch_announcement_rss(config: dict[str, Any], timeout: int) -> list[dict[str, Any]]:
    articles: list[dict[str, Any]] = []
    max_items = int(config.get("max_items_per_source", 30))
    for source in normalize_sources(config):
        try:
            response = requests.get(source["url"], timeout=timeout, headers=HTTP_HEADERS)
            response.raise_for_status()
        except requests.RequestException as exc:
            LOGGER.error("公告 RSS 抓取失败：%s (%s)", source["name"], exc.__class__.__name__)
            continue

        parsed = feedparser.parse(response.content)
        for entry in list(parsed.entries)[:max_items]:
            title = normalize_space(str(entry.get("title", "")))
            summary = entry_summary(entry)
            text = f"{title} {summary}"
            if not any(keyword.casefold() in text.casefold() for keyword in ANNOUNCEMENT_KEYWORDS):
                continue
            url = str(entry.get("link") or entry.get("id") or "").strip()
            articles.append(
                {
                    "title": title,
                    "url": url or f"urn:announcement:{quote(source['name'])}:{hash_text(title)}",
                    "source": source["name"],
                    "published_at": str(entry.get("published") or entry.get("updated") or ""),
                    "query": "company_announcement",
                    "summary": summary,
                    "article_type": "announcement",
                    "raw": dict(entry),
                }
            )
    return articles


def fetch_sec_edgar(config: dict[str, Any], timeout: int) -> list[dict[str, Any]]:
    sec_config = config.get("sec_edgar", {})
    if not isinstance(sec_config, dict) or not sec_config.get("enabled", False):
        return []
    user_agent = os.getenv("SEC_USER_AGENT", "").strip()
    if not user_agent:
        LOGGER.warning("SEC EDGAR 预留接口已启用，但 .env 未配置 SEC_USER_AGENT。")
        return []
    LOGGER.info("SEC EDGAR 接口已预留；当前版本未启用公司 CIK 拉取逻辑。")
    return []


def fetch_cninfo(config: dict[str, Any], timeout: int) -> list[dict[str, Any]]:
    cninfo_config = config.get("cninfo", {})
    if isinstance(cninfo_config, dict) and cninfo_config.get("enabled", False):
        LOGGER.info("巨潮资讯接口已预留；如需正式接入，请在后续版本添加查询参数和频率控制。")
    return []


def fetch_tushare(config: dict[str, Any], timeout: int) -> list[dict[str, Any]]:
    tushare_config = config.get("tushare", {})
    if not isinstance(tushare_config, dict) or not tushare_config.get("enabled", False):
        return []
    if not os.getenv("TUSHARE_TOKEN", "").strip():
        LOGGER.warning("Tushare 预留接口已启用，但 .env 未配置 TUSHARE_TOKEN。")
        return []
    LOGGER.info("Tushare 公告接口已预留；当前版本仅检查凭据，不发起正式查询。")
    return []


def fetch_hkex(config: dict[str, Any], timeout: int) -> list[dict[str, Any]]:
    hkex_config = config.get("hkexnews", {})
    if isinstance(hkex_config, dict) and hkex_config.get("enabled", False):
        LOGGER.info("港交所披露易接口已预留；当前版本未启用正式查询。")
    return []


def process_announcement(conn: Any, config: dict[str, Any], state: dict[str, Any], article: dict[str, Any]) -> str:
    article_id, created = db.upsert_article(conn, article)
    state.setdefault("processed_urls", {})[str(article.get("url", ""))] = utc_now_iso()
    state.setdefault("title_hashes", {})[hash_text(str(article.get("title", "")))] = utc_now_iso()

    if not created:
        return "duplicate"

    event = analyze_article(article, config)
    if not event:
        LOGGER.info("公告已记录但未形成事件：%s", article.get("title"))
        return "article_only"

    scored = score_event(event, config)
    event_id, created_event, stored_event = db.upsert_event(conn, scored, article_id)
    state.setdefault("event_hashes", {})[scored["event_hash"]] = utc_now_iso()

    priority = stored_event.get("priority", scored["priority"])
    if priority == "high" and not db.has_alert(conn, event_id, "high", "immediate"):
        message = format_event_notification(stored_event)
        sent_channels = send_notifications(message, int(config.get("request_timeout_seconds", 15)))
        if sent_channels:
            db.record_alert(conn, event_id, "high", "immediate", ",".join(sent_channels), message)
        return "high"
    if priority == "medium":
        return "medium"
    return "low"


def main() -> int:
    setup_logging("announcements")
    load_dotenv(ROOT_DIR / ".env")
    LOGGER.info("公司公告监控开始运行。%s", DISCLAIMER)

    if not CONFIG_PATH.exists():
        LOGGER.error("未找到 config.json。")
        return 2

    config = load_config()
    timeout = int(config.get("request_timeout_seconds", 15))
    state = load_state()

    conn = db.connect()
    db.init_db(conn)
    db.upsert_tickers(conn, load_universe_for_db(config))

    articles = []
    articles.extend(fetch_announcement_rss(config, timeout))
    articles.extend(fetch_sec_edgar(config, timeout))
    articles.extend(fetch_cninfo(config, timeout))
    articles.extend(fetch_tushare(config, timeout))
    articles.extend(fetch_hkex(config, timeout))

    counters: dict[str, int] = {}
    for article in articles:
        status = process_announcement(conn, config, state, article)
        counters[status] = counters.get(status, 0) + 1

    save_state(state)
    conn.close()
    LOGGER.info("公司公告监控结束：%s", counters)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
