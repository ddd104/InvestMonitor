from __future__ import annotations

import argparse
import csv
import json
import logging
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from common import DB_PATH, DISCLAIMER, ROOT_DIR, json_loads, normalize_space, utc_now_iso
from risk_review_agent import build_risk_review
from schemas import SCHEMA_VERSION, assert_valid_agent_output, collect_pushable_items, sanitize_trading_language


LOGGER = logging.getLogger("analysis_agent")

DOMESTIC_EXCHANGES = {
    "SSE",
    "SHSE",
    "SZSE",
    "BSE",
    "BJSE",
    "STAR",
    "上交所",
    "深交所",
    "北交所",
    "科创板",
    "创业板",
    "A股",
    "A-SHARE",
}

DEFAULT_SOURCE_RANK: dict[str, Any] = {
    "default_rank": 55,
    "official_domains": [
        "cninfo.com.cn",
        "sse.com.cn",
        "szse.cn",
        "bse.cn",
        "hkexnews.hk",
        "sec.gov",
    ],
    "trusted_domains": {
        "reuters.com": 90,
        "apnews.com": 86,
        "bbc.co.uk": 82,
        "bloomberg.com": 88,
        "wsj.com": 86,
        "ft.com": 86,
    },
}

EVENT_THEME_FALLBACKS: dict[str, list[str]] = {
    "export_control": ["semiconductor_equipment", "ai_infrastructure"],
    "technology_breakthrough": ["ai_infrastructure", "software_platforms"],
    "supply_chain_shortage": ["supply_chain"],
    "energy_shock": ["energy"],
    "defense_contract": ["defense"],
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="受限制的本地分析 Agent，输出结构化 JSON")
    parser.add_argument("--db", default=str(DB_PATH), help="只读 SQLite 路径")
    parser.add_argument("--universe", default=str(ROOT_DIR / "universe.csv"), help="只读股票池 CSV")
    parser.add_argument("--theme-map", default=str(ROOT_DIR / "theme_map.json"), help="只读主题映射 JSON")
    parser.add_argument("--source-rank", default=str(ROOT_DIR / "source_rank.json"), help="只读来源评级 JSON")
    parser.add_argument("--hours", type=int, default=24, help="回看最近 N 小时事件")
    parser.add_argument("--limit", type=int, default=200, help="最多读取事件数")
    parser.add_argument("--output", default="", help="可选：把 JSON 结果写入指定文件")
    parser.add_argument("--send", action="store_true", help="发送 high/medium priority 的 JSON 摘要")
    return parser.parse_args()


def load_json_object(path: str | Path, default: dict[str, Any]) -> dict[str, Any]:
    resolved = Path(path)
    if not resolved.exists():
        return dict(default)
    try:
        with resolved.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, json.JSONDecodeError) as exc:
        LOGGER.warning("无法读取 JSON：%s (%s)", resolved, exc.__class__.__name__)
        return dict(default)
    return data if isinstance(data, dict) else dict(default)


def split_multi(value: str) -> list[str]:
    items = [value or ""]
    for separator in (";", "|", "，", ","):
        items = [part for item in items for part in item.split(separator)]
    return [item.strip() for item in items if item.strip()]


def load_universe(path: str | Path) -> dict[str, dict[str, Any]]:
    resolved = Path(path)
    if not resolved.exists():
        return {}

    tickers: dict[str, dict[str, Any]] = {}
    last_error: UnicodeDecodeError | None = None
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            with resolved.open("r", encoding=encoding, newline="") as file:
                reader = csv.DictReader(file)
                for row in reader:
                    symbol = str(row.get("symbol", "")).strip()
                    if not symbol:
                        continue
                    exchange = str(row.get("exchange", "")).strip()
                    ticker = {
                        "symbol": symbol,
                        "name": str(row.get("name", "")).strip(),
                        "exchange": exchange,
                        "industry": str(row.get("industry", "")).strip(),
                        "theme": str(row.get("theme", "")).strip(),
                        "themes": split_multi(str(row.get("theme", ""))),
                        "aliases": split_multi(str(row.get("aliases", ""))),
                        "keywords": split_multi(str(row.get("keywords", ""))),
                        "is_domestic": is_domestic_ticker(symbol, exchange),
                    }
                    tickers[symbol] = ticker
            return tickers
        except UnicodeDecodeError as exc:
            last_error = exc
            tickers.clear()
    if last_error:
        raise last_error
    return tickers


def is_domestic_ticker(symbol: str, exchange: str) -> bool:
    exchange_folded = exchange.strip().upper()
    if exchange_folded in DOMESTIC_EXCHANGES:
        return True
    compact_symbol = symbol.split(".")[0]
    return compact_symbol.isdigit() and len(compact_symbol) == 6


def connect_readonly(db_path: str | Path) -> sqlite3.Connection | None:
    resolved = Path(db_path)
    if not resolved.exists():
        LOGGER.warning("SQLite 不存在：%s", resolved)
        return None
    uri = resolved.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def sqlite_table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def parse_json_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        parsed = json_loads(value, [])
        return parsed if isinstance(parsed, list) else []
    return []


def fetch_recent_events(conn: sqlite3.Connection, hours: int, limit: int) -> list[dict[str, Any]]:
    if not sqlite_table_exists(conn, "events"):
        return []

    rows = conn.execute(
        """
        SELECT *
        FROM events
        WHERE datetime(last_seen_at) >= datetime('now', ?)
          AND COALESCE(status, 'open') != 'closed'
        ORDER BY score DESC, last_seen_at DESC
        LIMIT ?
        """,
        (f"-{hours} hours", limit),
    ).fetchall()
    return [row_to_dict(row) or {} for row in rows]


def fetch_articles_for_event(conn: sqlite3.Connection, event: dict[str, Any]) -> list[dict[str, Any]]:
    if not sqlite_table_exists(conn, "articles"):
        return []

    article_ids = [int(item) for item in parse_json_list(event.get("article_ids")) if str(item).isdigit()]
    if not article_ids:
        return []
    placeholders = ",".join("?" for _ in article_ids[:30])
    rows = conn.execute(
        f"SELECT * FROM articles WHERE id IN ({placeholders}) ORDER BY published_at DESC",
        article_ids[:30],
    ).fetchall()
    return [row_to_dict(row) or {} for row in rows]


def domain_from_url(url: str) -> str:
    parsed = urlparse(url)
    return parsed.netloc.casefold()


def domain_matches(domain: str, pattern: str) -> bool:
    domain = domain.casefold()
    pattern = pattern.casefold()
    return domain == pattern or domain.endswith("." + pattern) or pattern in domain


def link_is_official(url: str, source: str, article_type: str, source_rank: dict[str, Any]) -> bool:
    domain = domain_from_url(url)
    official_domains = [str(item) for item in source_rank.get("official_domains", [])]
    official_sources = [str(item).casefold() for item in source_rank.get("official_sources", [])]
    if domain and any(domain_matches(domain, pattern) for pattern in official_domains):
        return True
    source_folded = source.casefold()
    if source_folded and any(item in source_folded for item in official_sources):
        return True
    return article_type == "official_announcement"


def source_rank_score(url: str, source: str, source_rank: dict[str, Any]) -> float:
    domain = domain_from_url(url)
    trusted = source_rank.get("trusted_domains", {})
    if isinstance(trusted, dict):
        for pattern, score in trusted.items():
            if domain_matches(domain, str(pattern)) or str(pattern).casefold() in source.casefold():
                try:
                    return float(score)
                except (TypeError, ValueError):
                    return float(source_rank.get("default_rank", 55))
    if link_is_official(url, source, "", source_rank):
        return 95.0
    return float(source_rank.get("default_rank", 55))


def event_themes(event: dict[str, Any], theme_map: dict[str, Any]) -> list[str]:
    themes: list[str] = []
    event_defs = theme_map.get("events", {}) if isinstance(theme_map, dict) else {}
    item = event_defs.get(str(event.get("event_type") or ""), {})
    if isinstance(item, dict):
        themes.extend(str(value) for value in item.get("themes", []) if value)
    themes.extend(EVENT_THEME_FALLBACKS.get(str(event.get("event_type") or ""), []))
    return list(dict.fromkeys(themes))


def normalize_event(
    conn: sqlite3.Connection,
    event: dict[str, Any],
    theme_map: dict[str, Any],
    source_rank: dict[str, Any],
) -> dict[str, Any]:
    articles = fetch_articles_for_event(conn, event)
    source_urls = [str(item) for item in parse_json_list(event.get("source_urls")) if item]
    evidence_links: list[dict[str, Any]] = []

    for url in source_urls:
        evidence_links.append(
            {
                "url": url,
                "source": str(event.get("source") or ""),
                "title": str(event.get("title") or ""),
                "published_at": str(event.get("published_at") or ""),
                "article_type": "",
                "is_official": link_is_official(url, str(event.get("source") or ""), "", source_rank),
            }
        )

    for article in articles:
        url = str(article.get("url") or "")
        if not url:
            continue
        evidence_links.append(
            {
                "url": url,
                "source": str(article.get("source") or event.get("source") or ""),
                "title": str(article.get("title") or event.get("title") or ""),
                "published_at": str(article.get("published_at") or ""),
                "article_type": str(article.get("article_type") or ""),
                "is_official": link_is_official(
                    url,
                    str(article.get("source") or ""),
                    str(article.get("article_type") or ""),
                    source_rank,
                ),
            }
        )

    if not evidence_links:
        evidence_links.append(
            {
                "url": f"sqlite://events/{event.get('id')}",
                "source": "local_sqlite",
                "title": str(event.get("title") or ""),
                "published_at": str(event.get("published_at") or event.get("last_seen_at") or ""),
                "article_type": "local_event",
                "is_official": False,
            }
        )

    deduped_links: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for link in evidence_links:
        url = str(link.get("url") or "")
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        deduped_links.append(link)

    domains = {domain_from_url(str(link.get("url") or "")) for link in deduped_links}
    domains.discard("")
    sources = {str(link.get("source") or "").casefold() for link in deduped_links if link.get("source")}
    has_multi_source = len(domains) >= 2 or len(sources) >= 2 or int(event.get("article_count") or 0) >= 2
    has_official = any(bool(link.get("is_official")) for link in deduped_links)
    best_source_rank = max(
        (
            source_rank_score(str(link.get("url") or ""), str(link.get("source") or ""), source_rank)
            for link in deduped_links
        ),
        default=float(source_rank.get("default_rank", 55)),
    )

    return {
        **event,
        "source_urls": source_urls,
        "related_industries": [str(item) for item in parse_json_list(event.get("related_industries")) if item],
        "related_tickers": [item for item in parse_json_list(event.get("related_tickers")) if isinstance(item, dict)],
        "related_themes": event_themes(event, theme_map),
        "evidence_links": deduped_links,
        "has_multi_source": has_multi_source,
        "has_official_announcement": has_official,
        "best_source_rank": best_source_rank,
        "score": float(event.get("score") or 0),
    }


def priority_from_score(score: float, verified: bool) -> str:
    if score >= 75 and verified:
        return "high"
    if score >= 45:
        return "medium"
    return "low"


def confidence_from_evidence(verified: bool, evidence_count: int, event_count: int, source_rank: float) -> str:
    if not verified or evidence_count == 0:
        return "low"
    if event_count >= 2 and source_rank >= 85:
        return "high"
    return "medium"


def recommendation_level(priority: str) -> str:
    return {
        "high": "watch_high",
        "medium": "watch_medium",
        "low": "watch_low",
    }.get(priority, "watch_low")


def merge_evidence(events: list[dict[str, Any]], limit: int = 8) -> list[dict[str, Any]]:
    links: list[dict[str, Any]] = []
    seen: set[str] = set()
    for event in events:
        for link in event.get("evidence_links", []):
            url = str(link.get("url") or "")
            if not url or url in seen:
                continue
            seen.add(url)
            links.append(link)
            if len(links) >= limit:
                return links
    return links


def unique_text(values: list[str], default: str | None = None, limit: int = 8) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = normalize_space(str(value or ""))
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        result.append(normalized)
        if len(result) >= limit:
            break
    if not result and default:
        result.append(default)
    return result


def theme_risks(theme_map: dict[str, Any], event_types: set[str], themes: set[str]) -> list[str]:
    risks: list[str] = []
    events = theme_map.get("events", {}) if isinstance(theme_map, dict) else {}
    for event_type in event_types:
        item = events.get(event_type, {})
        if isinstance(item, dict) and item.get("risk"):
            risks.append(str(item["risk"]))

    theme_defs = theme_map.get("themes", {}) if isinstance(theme_map, dict) else {}
    for theme in themes:
        item = theme_defs.get(theme, {})
        if isinstance(item, dict) and item.get("risk"):
            risks.append(str(item["risk"]))
    return unique_text(risks, limit=6)


def build_industry_items(events: list[dict[str, Any]], theme_map: dict[str, Any]) -> list[dict[str, Any]]:
    contexts: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        for industry in event.get("related_industries", []):
            contexts[str(industry)].append(event)

    items: list[dict[str, Any]] = []
    for industry, related_events in contexts.items():
        verified = any(event["has_official_announcement"] or event["has_multi_source"] for event in related_events)
        max_score = max((event["score"] for event in related_events), default=0.0)
        source_score = max((event["best_source_rank"] for event in related_events), default=0.0)
        priority = priority_from_score(max_score, verified)
        event_types = {str(event.get("event_type") or "") for event in related_events}
        themes = {theme for event in related_events for theme in event.get("related_themes", [])}
        items.append(
            {
                "industry": industry,
                "priority": priority,
                "confidence": confidence_from_evidence(verified, len(merge_evidence(related_events)), len(related_events), source_score),
                "reason": "；".join(unique_text([str(event.get("trigger_reason") or event.get("title") or "") for event in related_events], limit=3)),
                "matched_event_ids": [event.get("id") for event in related_events if event.get("id") is not None],
                "evidence_links": merge_evidence(related_events),
                "risks": unique_text(
                    [str(event.get("risks") or "") for event in related_events] + theme_risks(theme_map, event_types, themes),
                    default="行业影响方向仍需结合后续披露和多来源验证。",
                    limit=6,
                ),
                "manual_checks": [
                    "核对是否已有官方公告、监管披露或权威来源更新。",
                    "核对事件影响的是需求、供给、成本还是估值预期。",
                    "核对同一行业内公司受影响程度是否存在差异。",
                ],
                "verification": {
                    "has_official_announcement": any(bool(event["has_official_announcement"]) for event in related_events),
                    "has_multi_source": any(bool(event["has_multi_source"]) for event in related_events),
                },
            }
        )

    priority_order = {"high": 0, "medium": 1, "low": 2}
    items.sort(key=lambda item: (priority_order.get(item["priority"], 9), -len(item["matched_event_ids"]), item["industry"]))
    return items


def ticker_matches_event(ticker: dict[str, Any], event: dict[str, Any]) -> tuple[bool, str]:
    event_symbols = {str(item.get("symbol") or "") for item in event.get("related_tickers", [])}
    if ticker["symbol"] in event_symbols:
        return True, "事件文本或规则过滤结果直接映射到该股票。"

    event_industries = {str(item).casefold() for item in event.get("related_industries", [])}
    if ticker.get("industry", "").casefold() in event_industries:
        return True, "股票所属行业与事件影响行业匹配。"

    event_themes = {str(item).casefold() for item in event.get("related_themes", [])}
    ticker_themes = {str(item).casefold() for item in ticker.get("themes", [])}
    if ticker_themes & event_themes:
        return True, "股票主题标签与事件主题映射匹配。"

    return False, ""


def build_stock_items(
    events: list[dict[str, Any]],
    universe: dict[str, dict[str, Any]],
    theme_map: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    stock_contexts: dict[str, dict[str, Any]] = {}

    for ticker in universe.values():
        if not ticker.get("is_domestic"):
            continue

        matched_events: list[dict[str, Any]] = []
        reasons: list[str] = []
        for event in events:
            matched, reason = ticker_matches_event(ticker, event)
            if matched:
                matched_events.append(event)
                reasons.append(reason)

        if not matched_events:
            continue

        verified = any(event["has_official_announcement"] or event["has_multi_source"] for event in matched_events)
        max_score = max((event["score"] for event in matched_events), default=0.0)
        source_score = max((event["best_source_rank"] for event in matched_events), default=0.0)
        priority = priority_from_score(max_score, verified)
        event_types = {str(event.get("event_type") or "") for event in matched_events}
        themes = set(ticker.get("themes", [])) | {theme for event in matched_events for theme in event.get("related_themes", [])}
        match_reason = "；".join(unique_text(reasons, default="股票池规则映射命中。", limit=3))

        item = {
            "symbol": ticker["symbol"],
            "name": ticker.get("name", ""),
            "exchange": ticker.get("exchange", ""),
            "industry": ticker.get("industry", ""),
            "priority": priority,
            "recommendation_level": recommendation_level(priority),
            "confidence": confidence_from_evidence(verified, len(merge_evidence(matched_events)), len(matched_events), source_score),
            "match_reason": match_reason,
            "matched_event_ids": [event.get("id") for event in matched_events if event.get("id") is not None],
            "evidence_links": merge_evidence(matched_events),
            "risks": unique_text(
                [str(event.get("risks") or "") for event in matched_events] + theme_risks(theme_map, event_types, themes),
                default="证据仍需人工核查，不能据此形成交易动作。",
                limit=6,
            ),
            "manual_checks": [
                "核对该公司是否直接出现在公告、新闻正文或权威来源中。",
                "核对主营业务、客户结构、供应链与事件主题是否确有关系。",
                "核对是否已有官方公告或两家以上独立来源交叉验证。",
            ],
            "verification": {
                "has_official_announcement": any(bool(event["has_official_announcement"]) for event in matched_events),
                "has_multi_source": any(bool(event["has_multi_source"]) for event in matched_events),
            },
        }
        stock_contexts[ticker["symbol"]] = {
            "ticker": ticker,
            "events": matched_events,
            "match_reason": match_reason,
        }

        stock_contexts[ticker["symbol"]]["item"] = item

    items = [context["item"] for context in stock_contexts.values()]
    priority_order = {"high": 0, "medium": 1, "low": 2}
    items.sort(key=lambda value: (priority_order.get(value["priority"], 9), value["symbol"]))
    return items, stock_contexts


def build_empty_payload(hours: int, universe: dict[str, dict[str, Any]], reason: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": utc_now_iso(),
        "disclaimer": DISCLAIMER,
        "source_limits": {
            "allowed_reads": ["local SQLite", "universe.csv", "theme_map.json", "source_rank.json"],
            "brokerage_access": False,
            "auto_trading": False,
            "external_research_fetch": False,
        },
        "time_window_hours": hours,
        "universe_scope": {
            "total_symbols": len(universe),
            "domestic_symbols": sum(1 for ticker in universe.values() if ticker.get("is_domestic")),
            "domestic_only": True,
        },
        "market_research": {
            "summary": reason,
            "industries": [],
            "stocks": [],
        },
        "risk_review": {
            "generated_at": utc_now_iso(),
            "scope": "current_watchlist",
            "risk_stocks": [],
            "disclaimer": DISCLAIMER,
        },
        "notification": {
            "push_priority_filter": ["high", "medium"],
            "pushable_count": 0,
            "sent_channels": [],
        },
    }


def run_analysis(
    db_path: str | Path = DB_PATH,
    universe_path: str | Path = ROOT_DIR / "universe.csv",
    theme_map_path: str | Path = ROOT_DIR / "theme_map.json",
    source_rank_path: str | Path = ROOT_DIR / "source_rank.json",
    hours: int = 24,
    limit: int = 200,
    send: bool = False,
) -> dict[str, Any]:
    universe = load_universe(universe_path)
    theme_map = load_json_object(theme_map_path, {})
    source_rank = load_json_object(source_rank_path, DEFAULT_SOURCE_RANK)

    conn = connect_readonly(db_path)
    if conn is None:
        payload = build_empty_payload(hours, universe, "SQLite 数据库不存在，未生成关注清单。")
        payload = sanitize_trading_language(payload)
        assert_valid_agent_output(payload, set(universe))
        return payload

    try:
        raw_events = fetch_recent_events(conn, hours, limit)
        events = [normalize_event(conn, event, theme_map, source_rank) for event in raw_events]
    finally:
        conn.close()

    if not events:
        payload = build_empty_payload(hours, universe, "最近时间窗口内没有已过滤事件。")
        payload = sanitize_trading_language(payload)
        assert_valid_agent_output(payload, set(universe))
        return payload

    industry_items = build_industry_items(events, theme_map)
    stock_items, stock_contexts = build_stock_items(events, universe, theme_map)
    risk_review = build_risk_review(stock_contexts)

    payload = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": utc_now_iso(),
        "disclaimer": DISCLAIMER,
        "source_limits": {
            "allowed_reads": ["local SQLite", "universe.csv", "theme_map.json", "source_rank.json"],
            "brokerage_access": False,
            "auto_trading": False,
            "external_research_fetch": False,
        },
        "time_window_hours": hours,
        "universe_scope": {
            "total_symbols": len(universe),
            "domestic_symbols": sum(1 for ticker in universe.values() if ticker.get("is_domestic")),
            "domestic_only": True,
        },
        "market_research": {
            "summary": f"基于最近 {hours} 小时本地 SQLite 中的已过滤事件生成。",
            "industries": industry_items,
            "stocks": stock_items,
        },
        "risk_review": risk_review,
        "notification": {
            "push_priority_filter": ["high", "medium"],
            "pushable_count": 0,
            "sent_channels": [],
        },
    }
    payload["notification"]["pushable_count"] = len(collect_pushable_items(payload))
    payload = sanitize_trading_language(payload)

    assert_valid_agent_output(payload, set(universe))

    if send:
        from notify import send_agent_result

        payload["notification"]["sent_channels"] = send_agent_result(payload)
    return payload


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    args = parse_args()
    payload = run_analysis(
        db_path=args.db,
        universe_path=args.universe,
        theme_map_path=args.theme_map,
        source_rank_path=args.source_rank,
        hours=args.hours,
        limit=args.limit,
        send=args.send,
    )
    output = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(output + "\n", encoding="utf-8")
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
