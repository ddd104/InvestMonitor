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


LOGGER = logging.getLogger("news_scout")
GDELT_DOC_ENDPOINTS = [
    "https://api.gdeltproject.org/api/v2/doc/doc",
    "http://api.gdeltproject.org/api/v2/doc/doc",
]


def normalize_queries(config: dict[str, Any]) -> list[dict[str, Any]]:
    raw_queries = config.get("global_news_queries", [])
    queries: list[dict[str, Any]] = []
    if not isinstance(raw_queries, list):
        LOGGER.warning("config.json 中 global_news_queries 应为数组。")
        return queries

    default_max = int(config.get("gdelt", {}).get("max_records", 20)) if isinstance(config.get("gdelt"), dict) else 20
    default_timespan = str(config.get("gdelt", {}).get("timespan", "24h")) if isinstance(config.get("gdelt"), dict) else "24h"
    for item in raw_queries:
        if isinstance(item, str):
            query = item.strip()
            name = query
            max_records = default_max
            timespan = default_timespan
        elif isinstance(item, dict):
            query = str(item.get("query", "")).strip()
            name = str(item.get("name") or query).strip()
            max_records = int(item.get("max_records", default_max))
            timespan = str(item.get("timespan", default_timespan))
        else:
            continue
        if query:
            queries.append({"name": name, "query": query, "max_records": max_records, "timespan": timespan})
    return queries


def fetch_gdelt_articles(query: dict[str, Any], timeout: int) -> list[dict[str, Any]]:
    params = {
        "query": query["query"],
        "mode": "ArtList",
        "format": "json",
        "maxrecords": query.get("max_records", 20),
        "sort": "HybridRel",
    }
    if query.get("timespan"):
        params["timespan"] = query["timespan"]

    payload: dict[str, Any] | None = None
    last_error = ""
    for endpoint in GDELT_DOC_ENDPOINTS:
        try:
            response = requests.get(endpoint, params=params, timeout=timeout, headers=HTTP_HEADERS)
            response.raise_for_status()
            payload = response.json()
            break
        except (requests.RequestException, ValueError) as exc:
            last_error = exc.__class__.__name__
            continue

    if payload is None:
        LOGGER.error("GDELT 查询失败：%s (%s)", query["name"], last_error or "UnknownError")
        return []

    articles = []
    for item in payload.get("articles", []):
        title = normalize_space(str(item.get("title", "")))
        url = str(item.get("url", "")).strip()
        if not title or not url:
            continue
        articles.append(
            {
                "title": title,
                "url": url,
                "source": item.get("domain") or item.get("sourceCountry") or "GDELT",
                "published_at": item.get("seendate"),
                "query": query["name"],
                "summary": clip_text(str(item.get("title", "")), 500),
                "article_type": "news",
                "raw": item,
            }
        )
    return articles


def normalize_rss_sources(config: dict[str, Any]) -> list[dict[str, str]]:
    raw_sources = []
    for key in ("global_news_rss_sources", "rss_sources"):
        value = config.get(key, [])
        if isinstance(value, list):
            raw_sources.extend(value)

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


def feed_entry_summary(entry: Any) -> str:
    parts = [
        str(entry.get("summary", "")),
        str(entry.get("description", "")),
    ]
    content = entry.get("content", [])
    if isinstance(content, list):
        parts.extend(str(item.get("value", "")) for item in content if isinstance(item, dict))
    return clip_text(" ".join(parts), 700)


def fetch_rss_articles(config: dict[str, Any], timeout: int) -> list[dict[str, Any]]:
    articles: list[dict[str, Any]] = []
    max_items = int(config.get("max_items_per_source", 30))
    for source in normalize_rss_sources(config):
        try:
            response = requests.get(source["url"], timeout=timeout, headers=HTTP_HEADERS)
            response.raise_for_status()
        except requests.RequestException as exc:
            LOGGER.error("RSS 抓取失败：%s (%s)", source["name"], exc.__class__.__name__)
            continue

        parsed = feedparser.parse(response.content)
        for entry in list(parsed.entries)[:max_items]:
            title = normalize_space(str(entry.get("title", "")))
            url = str(entry.get("link") or entry.get("id") or "").strip()
            if not title:
                continue
            articles.append(
                {
                    "title": title,
                    "url": url or f"urn:rss:{quote(source['name'])}:{hash_text(title)}",
                    "source": source["name"],
                    "published_at": str(entry.get("published") or entry.get("updated") or ""),
                    "query": "RSS",
                    "summary": feed_entry_summary(entry),
                    "article_type": "news",
                    "raw": dict(entry),
                }
            )
    return articles


def fetch_newsapi_placeholder(config: dict[str, Any], timeout: int) -> list[dict[str, Any]]:
    provider_config = config.get("newsapi", {})
    if not isinstance(provider_config, dict) or not provider_config.get("enabled", False):
        return []
    if not os.getenv("NEWSAPI_KEY", "").strip():
        LOGGER.warning("NewsAPI 扩展已启用，但 .env 未配置 NEWSAPI_KEY。")
        return []
    LOGGER.info("NewsAPI 扩展接口已预留；当前版本不发起正式查询。")
    return []


def fetch_finnhub_placeholder(config: dict[str, Any], timeout: int) -> list[dict[str, Any]]:
    provider_config = config.get("finnhub", {})
    if not isinstance(provider_config, dict) or not provider_config.get("enabled", False):
        return []
    if not os.getenv("FINNHUB_API_KEY", "").strip():
        LOGGER.warning("Finnhub 扩展已启用，但 .env 未配置 FINNHUB_API_KEY。")
        return []
    LOGGER.info("Finnhub 扩展接口已预留；当前版本不发起正式查询。")
    return []


def fetch_alpha_vantage_placeholder(config: dict[str, Any], timeout: int) -> list[dict[str, Any]]:
    provider_config = config.get("alpha_vantage", {})
    if not isinstance(provider_config, dict) or not provider_config.get("enabled", False):
        return []
    if not os.getenv("ALPHAVANTAGE_API_KEY", "").strip():
        LOGGER.warning("Alpha Vantage 扩展已启用，但 .env 未配置 ALPHAVANTAGE_API_KEY。")
        return []
    LOGGER.info("Alpha Vantage 扩展接口已预留；当前版本不发起正式查询。")
    return []


def process_article(conn: Any, config: dict[str, Any], state: dict[str, Any], article: dict[str, Any]) -> str:
    article_id, created = db.upsert_article(conn, article)
    url = str(article.get("url", ""))
    title_hash = hash_text(str(article.get("title", "")))
    state.setdefault("processed_urls", {})[url] = utc_now_iso()
    state.setdefault("title_hashes", {})[title_hash] = utc_now_iso()

    if not created:
        return "duplicate"

    event = analyze_article(article, config)
    if not event:
        LOGGER.info("新闻已记录但未形成事件：%s", article.get("title"))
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
        LOGGER.info("高优先级事件：%s | %s", stored_event.get("event_type"), stored_event.get("title"))
        return "high"

    if priority == "medium":
        LOGGER.info("中优先级事件已记录，等待汇总：%s", stored_event.get("title"))
        return "medium"

    LOGGER.info("低优先级事件仅记录：%s", stored_event.get("title"))
    return "low"


def main() -> int:
    setup_logging("news_scout")
    load_dotenv(ROOT_DIR / ".env")
    LOGGER.info("全球新闻雷达开始运行。%s", DISCLAIMER)

    if not CONFIG_PATH.exists():
        LOGGER.error("未找到 config.json。")
        return 2

    config = load_config()
    state = load_state()
    timeout = int(config.get("request_timeout_seconds", 15))

    conn = db.connect()
    db.init_db(conn)
    db.upsert_tickers(conn, load_universe_for_db(config))

    articles: list[dict[str, Any]] = []
    if config.get("gdelt", {}).get("enabled", True) if isinstance(config.get("gdelt"), dict) else True:
        for query in normalize_queries(config):
            fetched = fetch_gdelt_articles(query, timeout)
            LOGGER.info("GDELT 查询 %s 获取到 %s 条。", query["name"], len(fetched))
            articles.extend(fetched)

    rss_articles = fetch_rss_articles(config, timeout)
    LOGGER.info("RSS 获取到 %s 条。", len(rss_articles))
    articles.extend(rss_articles)
    articles.extend(fetch_newsapi_placeholder(config, timeout))
    articles.extend(fetch_finnhub_placeholder(config, timeout))
    articles.extend(fetch_alpha_vantage_placeholder(config, timeout))

    counters: dict[str, int] = {}
    for article in articles:
        status = process_article(conn, config, state, article)
        counters[status] = counters.get(status, 0) + 1

    save_state(state)
    conn.close()
    LOGGER.info("全球新闻雷达结束：%s", counters)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
