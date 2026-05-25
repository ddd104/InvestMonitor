from __future__ import annotations

import argparse
import csv
import json
import logging
import sqlite3
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv

from agent_schemas import (
    PUSH_PRIORITIES,
    SCHEMA_VERSION,
    assert_valid_analysis_payload,
    sanitize_payload,
)
from common import DB_PATH, DISCLAIMER, ROOT_DIR, json_loads, normalize_space, utc_now_iso
from llm_client import LLMClientError, chat_json, load_llm_config
from risk_review_agent import review_payload


LOGGER = logging.getLogger("analysis_agent")
LATEST_ALERTS_PATH = ROOT_DIR / "latest_news_alerts.json"
OFFICIAL_DOMAINS = ("cninfo.com.cn", "sse.com.cn", "szse.cn", "bse.cn", "hkexnews.hk", "sec.gov")
OFFICIAL_SOURCE_KEYWORDS = ("公告", "交易所", "巨潮", "披露", "SEC", "HKEX")
DOMESTIC_EXCHANGES = {"SSE", "SHSE", "SZSE", "BSE", "BJSE", "STAR", "上交所", "深交所", "北交所", "科创板", "创业板", "A股", "A-SHARE"}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="受限制的本地分析 Agent，只输出 JSON，不执行交易。")
    parser.add_argument("--db", default=str(DB_PATH))
    parser.add_argument("--alerts", default=str(LATEST_ALERTS_PATH))
    parser.add_argument("--universe", default=str(ROOT_DIR / "universe.csv"))
    parser.add_argument("--theme-map", default=str(ROOT_DIR / "theme_map.json"))
    parser.add_argument("--event-id", type=int, default=None)
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--output", default="")
    parser.add_argument("--llm", action="store_true", help="本次运行强制启用 LLM 增强分析")
    parser.add_argument("--no-llm", action="store_true", help="本次运行禁用 LLM 增强分析")
    parser.add_argument("--source-rank", default="", help=argparse.SUPPRESS)
    parser.add_argument("--send", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args()


def load_json_object(path: str | Path, default: dict[str, Any]) -> dict[str, Any]:
    resolved = Path(path)
    if not resolved.exists():
        return dict(default)
    try:
        data = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return dict(default)
    return data if isinstance(data, dict) else dict(default)


def split_multi(value: str) -> list[str]:
    items = [value or ""]
    for separator in (";", "|", ",", "，"):
        items = [part for item in items for part in item.split(separator)]
    return [item.strip() for item in items if item.strip()]


def is_domestic_ticker(symbol: str, exchange: str) -> bool:
    if exchange.strip().upper() in DOMESTIC_EXCHANGES:
        return True
    compact = symbol.split(".", 1)[0]
    return compact.isdigit() and len(compact) == 6


def load_universe(path: str | Path) -> dict[str, dict[str, Any]]:
    resolved = Path(path)
    if not resolved.exists():
        return {}

    last_error: UnicodeDecodeError | None = None
    for encoding in ("utf-8-sig", "gb18030"):
        tickers: dict[str, dict[str, Any]] = {}
        try:
            with resolved.open("r", encoding=encoding, newline="") as file:
                reader = csv.DictReader(file)
                for row in reader:
                    symbol = str(row.get("symbol", "")).strip()
                    if not symbol:
                        continue
                    exchange = str(row.get("exchange", "")).strip()
                    tickers[symbol] = {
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
            return tickers
        except UnicodeDecodeError as exc:
            last_error = exc
    if last_error:
        raise last_error
    return {}


def connect_readonly(db_path: str | Path) -> sqlite3.Connection | None:
    resolved = Path(db_path)
    if not resolved.exists():
        return None
    conn = sqlite3.connect(resolved.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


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


def load_latest_alerts(path: str | Path) -> dict[str, Any]:
    data = load_json_object(path, {"alerts": []})
    if not isinstance(data.get("alerts"), list):
        data["alerts"] = []
    return data


def candidate_event_ids(alerts: dict[str, Any], event_id: int | None, limit: int) -> list[int]:
    if event_id is not None:
        return [event_id]
    ids: list[int] = []
    for alert in alerts.get("alerts", []):
        if not isinstance(alert, dict):
            continue
        if str(alert.get("priority", "")).casefold() not in PUSH_PRIORITIES:
            continue
        if str(alert.get("status", "")).casefold() == "ignored":
            continue
        value = alert.get("event_id")
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            continue
        if parsed not in ids:
            ids.append(parsed)
        if len(ids) >= limit:
            break
    return ids


def fetch_event(conn: sqlite3.Connection, event_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    return row_to_dict(row)


def fetch_recent_priority_events(conn: sqlite3.Connection, hours: int, limit: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT *
        FROM events
        WHERE priority IN ('high', 'medium')
          AND datetime(last_seen_at) >= datetime('now', ?)
          AND COALESCE(status, 'open') != 'closed'
        ORDER BY score DESC, last_seen_at DESC
        LIMIT ?
        """,
        (f"-{hours} hours", limit),
    ).fetchall()
    return [row_to_dict(row) or {} for row in rows]


def fetch_articles(conn: sqlite3.Connection, event: dict[str, Any]) -> list[dict[str, Any]]:
    article_ids = [int(item) for item in parse_json_list(event.get("article_ids")) if str(item).isdigit()]
    if not article_ids:
        return []
    placeholders = ",".join("?" for _ in article_ids[:30])
    rows = conn.execute(f"SELECT * FROM articles WHERE id IN ({placeholders})", article_ids[:30]).fetchall()
    return [row_to_dict(row) or {} for row in rows]


def domain_from_url(url: str) -> str:
    return urlparse(url).netloc.casefold()


def is_official_evidence(url: str, source: str, article_type: str) -> bool:
    domain = domain_from_url(url)
    if any(domain == official or domain.endswith("." + official) or official in domain for official in OFFICIAL_DOMAINS):
        return True
    if article_type == "announcement":
        return True
    return any(keyword.casefold() in source.casefold() for keyword in OFFICIAL_SOURCE_KEYWORDS)


def evidence_for_event(conn: sqlite3.Connection, event: dict[str, Any]) -> tuple[list[dict[str, Any]], bool, bool]:
    sources: list[dict[str, Any]] = []
    for url in parse_json_list(event.get("source_urls")):
        source = str(event.get("source") or "")
        sources.append(
            {
                "url": str(url),
                "source": source,
                "title": str(event.get("title") or ""),
                "is_official": is_official_evidence(str(url), source, ""),
            }
        )
    for article in fetch_articles(conn, event):
        url = str(article.get("url") or "")
        source = str(article.get("source") or event.get("source") or "")
        article_type = str(article.get("article_type") or "")
        if not url:
            continue
        sources.append(
            {
                "url": url,
                "source": source,
                "title": str(article.get("title") or event.get("title") or ""),
                "is_official": is_official_evidence(url, source, article_type),
            }
        )
    if not sources:
        sources.append({"url": f"sqlite://events/{event.get('id')}", "source": "local_sqlite", "title": str(event.get("title") or ""), "is_official": False})

    deduped: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for item in sources:
        url = str(item.get("url") or "")
        if url in seen_urls:
            continue
        seen_urls.add(url)
        deduped.append(item)

    domains = {domain_from_url(str(item.get("url") or "")) for item in deduped}
    domains.discard("")
    source_names = {str(item.get("source") or "").casefold() for item in deduped if item.get("source")}
    has_multi_source = len(domains) >= 2 or len(source_names) >= 2 or int(event.get("article_count") or 0) >= 2
    has_official = any(bool(item.get("is_official")) for item in deduped)
    return deduped, has_official, has_multi_source


def event_themes(event: dict[str, Any], theme_map: dict[str, Any]) -> list[str]:
    themes: list[str] = []
    event_defs = theme_map.get("events", {}) if isinstance(theme_map.get("events"), dict) else {}
    item = event_defs.get(str(event.get("event_type") or ""), {})
    if isinstance(item, dict):
        themes.extend(str(value) for value in item.get("themes", []) if value)
    return list(dict.fromkeys(themes))


def event_industries(event: dict[str, Any], theme_map: dict[str, Any]) -> list[str]:
    industries = [str(item) for item in parse_json_list(event.get("related_industries")) if item]
    event_defs = theme_map.get("events", {}) if isinstance(theme_map.get("events"), dict) else {}
    item = event_defs.get(str(event.get("event_type") or ""), {})
    if isinstance(item, dict):
        industries.extend(str(value) for value in item.get("industries", []) if value)
    return list(dict.fromkeys(industries))


def risk_hints(event: dict[str, Any], theme_map: dict[str, Any], themes: list[str]) -> list[str]:
    risks = [str(event.get("risks") or "")] if event.get("risks") else []
    event_defs = theme_map.get("events", {}) if isinstance(theme_map.get("events"), dict) else {}
    event_item = event_defs.get(str(event.get("event_type") or ""), {})
    if isinstance(event_item, dict) and event_item.get("risk"):
        risks.append(str(event_item["risk"]))
    theme_defs = theme_map.get("themes", {}) if isinstance(theme_map.get("themes"), dict) else {}
    for theme in themes:
        item = theme_defs.get(theme, {})
        if isinstance(item, dict) and item.get("risk"):
            risks.append(str(item["risk"]))
    return unique(risks, default="事件影响方向和持续时间仍需人工核查。", limit=5)


def unique(values: list[str], default: str | None = None, limit: int = 8) -> list[str]:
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


def ticker_match_reason(ticker: dict[str, Any], event: dict[str, Any], industries: list[str], themes: list[str]) -> str:
    event_symbols = {str(item.get("symbol") or "") for item in parse_json_list(event.get("related_tickers")) if isinstance(item, dict)}
    if ticker["symbol"] in event_symbols:
        return "事件规则过滤结果直接关联到该股票。"
    if ticker.get("industry", "").casefold() in {item.casefold() for item in industries}:
        return "股票所属行业与事件影响行业匹配。"
    if {item.casefold() for item in ticker.get("themes", [])} & {item.casefold() for item in themes}:
        return "股票主题标签与事件主题映射匹配。"
    terms = [ticker.get("symbol", ""), ticker.get("name", ""), *ticker.get("aliases", []), *ticker.get("keywords", [])]
    text = " ".join(str(event.get(field, "")) for field in ("title", "summary", "trigger_reason")).casefold()
    if any(term and str(term).casefold() in text for term in terms):
        return "事件文本命中股票代码、名称、别名或关键词。"
    return ""


def confidence(has_official: bool, has_multi_source: bool, evidence_count: int) -> str:
    if not (has_official or has_multi_source):
        return "low"
    if has_official and has_multi_source and evidence_count >= 2:
        return "high"
    return "medium"


def priority_from_event(event: dict[str, Any], has_official: bool, has_multi_source: bool) -> str:
    priority = str(event.get("priority") or "low").casefold()
    if priority == "high" and not (has_official or has_multi_source):
        return "medium"
    return priority if priority in {"high", "medium", "low"} else "low"


def build_payload(events: list[dict[str, Any]], evidence_map: dict[int, tuple[list[dict[str, Any]], bool, bool]], universe: dict[str, dict[str, Any]], theme_map: dict[str, Any], hours: int) -> dict[str, Any]:
    industries_out: dict[str, dict[str, Any]] = {}
    stocks_out: dict[str, dict[str, Any]] = {}

    for event in events:
        event_id = int(event.get("id"))
        evidence, has_official, has_multi_source = evidence_map[event_id]
        themes = event_themes(event, theme_map)
        industries = event_industries(event, theme_map)
        event_priority = priority_from_event(event, has_official, has_multi_source)
        event_confidence = confidence(has_official, has_multi_source, len(evidence))
        risks = risk_hints(event, theme_map, themes)

        for industry in industries:
            current = industries_out.setdefault(
                industry,
                {
                    "industry": industry,
                    "priority": event_priority,
                    "confidence": event_confidence,
                    "reason": str(event.get("trigger_reason") or event.get("title") or ""),
                    "matched_event_ids": [],
                    "evidence_sources": [],
                    "risks": [],
                    "manual_checks": ["核对官方公告或权威媒体是否有后续更新。", "核对事件影响的是需求、成本、供给还是估值预期。"],
                    "verification": {"has_official_announcement": False, "has_multi_source": False},
                },
            )
            current["matched_event_ids"].append(event_id)
            current["evidence_sources"].extend(evidence)
            current["risks"].extend(risks)
            current["verification"]["has_official_announcement"] = current["verification"]["has_official_announcement"] or has_official
            current["verification"]["has_multi_source"] = current["verification"]["has_multi_source"] or has_multi_source
            if current["priority"] != "high":
                current["priority"] = event_priority

        for ticker in universe.values():
            if not ticker.get("is_domestic"):
                continue
            reason = ticker_match_reason(ticker, event, industries, themes)
            if not reason:
                continue
            current = stocks_out.setdefault(
                ticker["symbol"],
                {
                    "symbol": ticker["symbol"],
                    "name": ticker.get("name", ""),
                    "exchange": ticker.get("exchange", ""),
                    "industry": ticker.get("industry", ""),
                    "priority": event_priority,
                    "confidence": event_confidence,
                    "match_reason": reason,
                    "related_reason": reason,
                    "matched_event_ids": [],
                    "evidence_sources": [],
                    "risks": [],
                    "manual_checks": [
                        "核对该公司是否直接出现在公告、新闻正文或权威来源中。",
                        "核对主营业务、客户结构、供应链与事件主题是否确有关系。",
                        "核对是否已有官方公告或两家以上独立来源交叉验证。",
                    ],
                    "verification": {"has_official_announcement": False, "has_multi_source": False},
                },
            )
            current["matched_event_ids"].append(event_id)
            current["evidence_sources"].extend(evidence)
            current["risks"].extend(risks)
            current["verification"]["has_official_announcement"] = current["verification"]["has_official_announcement"] or has_official
            current["verification"]["has_multi_source"] = current["verification"]["has_multi_source"] or has_multi_source
            if current["priority"] != "high":
                current["priority"] = event_priority

    for item in list(industries_out.values()) + list(stocks_out.values()):
        item["matched_event_ids"] = list(dict.fromkeys(item["matched_event_ids"]))
        item["evidence_sources"] = dedupe_evidence(item["evidence_sources"])
        item["risks"] = unique(item["risks"], default="证据仍需人工核查。", limit=6)
        verified = item["verification"]["has_official_announcement"] or item["verification"]["has_multi_source"]
        item["confidence"] = confidence(item["verification"]["has_official_announcement"], item["verification"]["has_multi_source"], len(item["evidence_sources"]))
        if item["priority"] == "high" and not verified:
            item["priority"] = "medium"

    payload = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": utc_now_iso(),
        "disclaimer": DISCLAIMER,
        "source_limits": {
            "allowed_reads": ["local SQLite", "latest_news_alerts.json", "universe.csv", "theme_map.json"],
            "brokerage_access": False,
            "auto_trading": False,
            "llm_optional": True,
        },
        "time_window_hours": hours,
        "analyzed_event_ids": [int(event.get("id")) for event in events],
        "market_research": {
            "summary": f"基于本地规则过滤和打分后的 {len(events)} 个中高优先级事件生成。",
            "industries": sorted(industries_out.values(), key=lambda item: (item["priority"] != "high", item["industry"])),
            "stocks": sorted(stocks_out.values(), key=lambda item: (item["priority"] != "high", item["symbol"])),
        },
        "notification": {
            "push_priority_filter": ["high", "medium"],
            "pushable_count": sum(1 for item in list(industries_out.values()) + list(stocks_out.values()) if item.get("priority") in PUSH_PRIORITIES),
            "sent_channels": [],
        },
    }
    payload = sanitize_payload(payload)
    payload["risk_review"] = review_payload(payload)
    return payload


def dedupe_evidence(evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in evidence:
        url = str(item.get("url") or "")
        if not url or url in seen:
            continue
        seen.add(url)
        result.append(item)
        if len(result) >= 8:
            break
    return result


def compact_events_for_llm(events: list[dict[str, Any]], evidence_map: dict[int, tuple[list[dict[str, Any]], bool, bool]]) -> list[dict[str, Any]]:
    compact: list[dict[str, Any]] = []
    for event in events[:20]:
        event_id = int(event.get("id"))
        evidence, has_official, has_multi_source = evidence_map[event_id]
        compact.append(
            {
                "id": event_id,
                "event_type": event.get("event_type"),
                "priority": event.get("priority"),
                "score": event.get("score"),
                "title": event.get("title"),
                "summary": event.get("summary"),
                "trigger_reason": event.get("trigger_reason"),
                "risks": event.get("risks"),
                "related_industries": parse_json_list(event.get("related_industries")),
                "related_tickers": parse_json_list(event.get("related_tickers")),
                "evidence_sources": evidence[:6],
                "verification": {
                    "has_official_announcement": has_official,
                    "has_multi_source": has_multi_source,
                },
            }
        )
    return compact


def llm_system_prompt() -> str:
    prompt_path = ROOT_DIR / "prompts" / "market_research_agent.md"
    try:
        base_prompt = prompt_path.read_text(encoding="utf-8")
    except OSError:
        base_prompt = "你是受限制的投资信息研究 Agent。"
    return (
        base_prompt
        + "\n\n"
        + "你现在是可选 LLM 增强层，只能基于用户提供的 JSON 上下文分析。"
        + "不要联网，不要补充未提供的信息，不要新增股票。"
        + "必须返回 JSON 对象，格式为："
        + '{"summary":"...","industries":[{"industry":"...","reason":"...","risks":["..."],"manual_checks":["..."]}],'
        + '"stocks":[{"symbol":"...","match_reason":"...","risks":["..."],"manual_checks":["..."],"confidence":"low|medium|high"}]}'
        + "。如果证据不足必须 confidence=low；没有官方公告或多来源验证不能 high confidence。"
    )


def llm_user_payload(
    payload: dict[str, Any],
    events: list[dict[str, Any]],
    evidence_map: dict[int, tuple[list[dict[str, Any]], bool, bool]],
    universe: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    candidate_symbols = [stock.get("symbol") for stock in payload.get("market_research", {}).get("stocks", []) if isinstance(stock, dict)]
    return {
        "task": "refine_market_research_json_without_adding_symbols",
        "disclaimer": DISCLAIMER,
        "candidate_symbols": candidate_symbols,
        "candidate_universe_rows": [
            {
                "symbol": ticker["symbol"],
                "name": ticker.get("name", ""),
                "exchange": ticker.get("exchange", ""),
                "industry": ticker.get("industry", ""),
                "theme": ticker.get("theme", ""),
            }
            for ticker in universe.values()
            if ticker.get("symbol") in candidate_symbols
        ],
        "events": compact_events_for_llm(events, evidence_map),
        "rule_payload": {
            "summary": payload.get("market_research", {}).get("summary", ""),
            "industries": payload.get("market_research", {}).get("industries", [])[:10],
            "stocks": payload.get("market_research", {}).get("stocks", [])[:20],
        },
    }


def merge_llm_result(payload: dict[str, Any], llm_result: dict[str, Any]) -> dict[str, Any]:
    market = payload.setdefault("market_research", {})
    if isinstance(llm_result.get("summary"), str) and llm_result["summary"].strip():
        market["summary"] = llm_result["summary"].strip()

    industries_by_name = {
        str(item.get("industry")): item
        for item in market.get("industries", [])
        if isinstance(item, dict) and item.get("industry")
    }
    for item in llm_result.get("industries", []):
        if not isinstance(item, dict):
            continue
        target = industries_by_name.get(str(item.get("industry")))
        if not target:
            continue
        if isinstance(item.get("reason"), str) and item["reason"].strip():
            target["reason"] = item["reason"].strip()
        if isinstance(item.get("risks"), list) and item["risks"]:
            target["risks"] = unique([*target.get("risks", []), *[str(value) for value in item["risks"]]], limit=6)
        if isinstance(item.get("manual_checks"), list) and item["manual_checks"]:
            target["manual_checks"] = unique([*target.get("manual_checks", []), *[str(value) for value in item["manual_checks"]]], limit=6)

    stocks_by_symbol = {
        str(item.get("symbol")): item
        for item in market.get("stocks", [])
        if isinstance(item, dict) and item.get("symbol")
    }
    for item in llm_result.get("stocks", []):
        if not isinstance(item, dict):
            continue
        target = stocks_by_symbol.get(str(item.get("symbol")))
        if not target:
            continue
        if isinstance(item.get("match_reason"), str) and item["match_reason"].strip():
            target["match_reason"] = item["match_reason"].strip()
            target["related_reason"] = item["match_reason"].strip()
        if isinstance(item.get("risks"), list) and item["risks"]:
            target["risks"] = unique([*target.get("risks", []), *[str(value) for value in item["risks"]]], limit=6)
        if isinstance(item.get("manual_checks"), list) and item["manual_checks"]:
            target["manual_checks"] = unique([*target.get("manual_checks", []), *[str(value) for value in item["manual_checks"]]], limit=6)
        requested_confidence = str(item.get("confidence") or "").casefold()
        verification = target.get("verification", {})
        verified = isinstance(verification, dict) and (
            verification.get("has_official_announcement") or verification.get("has_multi_source")
        )
        if requested_confidence in {"low", "medium", "high"}:
            target["confidence"] = "medium" if requested_confidence == "high" and not verified else requested_confidence
    return payload


def maybe_apply_llm_enhancement(
    payload: dict[str, Any],
    events: list[dict[str, Any]],
    evidence_map: dict[int, tuple[list[dict[str, Any]], bool, bool]],
    universe: dict[str, dict[str, Any]],
    use_llm: bool | None,
) -> dict[str, Any]:
    config = load_llm_config()
    enabled = config.enabled if use_llm is None else use_llm
    payload["llm_analysis"] = {
        "enabled": bool(enabled),
        "model": config.model if enabled else "",
        "status": "disabled",
        "error": "",
    }
    if not enabled:
        return payload
    try:
        llm_result = chat_json(llm_system_prompt(), llm_user_payload(payload, events, evidence_map, universe), config)
        payload = merge_llm_result(payload, llm_result)
        payload["llm_analysis"]["status"] = "used"
    except LLMClientError as exc:
        payload["llm_analysis"]["status"] = "failed"
        payload["llm_analysis"]["error"] = str(exc)[:300]
    return payload


def build_empty_payload(reason: str, hours: int) -> dict[str, Any]:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": utc_now_iso(),
        "disclaimer": DISCLAIMER,
        "source_limits": {
            "allowed_reads": ["local SQLite", "latest_news_alerts.json", "universe.csv", "theme_map.json"],
            "brokerage_access": False,
            "auto_trading": False,
            "llm_optional": True,
        },
        "time_window_hours": hours,
        "analyzed_event_ids": [],
        "market_research": {"summary": reason, "industries": [], "stocks": []},
        "notification": {"push_priority_filter": ["high", "medium"], "pushable_count": 0, "sent_channels": []},
        "llm_analysis": {"enabled": False, "model": "", "status": "disabled", "error": ""},
    }
    payload["risk_review"] = review_payload(payload)
    return payload


def run_analysis(
    db_path: str | Path = DB_PATH,
    alerts_path: str | Path = LATEST_ALERTS_PATH,
    universe_path: str | Path = ROOT_DIR / "universe.csv",
    theme_map_path: str | Path = ROOT_DIR / "theme_map.json",
    event_id: int | None = None,
    hours: int = 24,
    limit: int = 50,
    source_rank_path: str | Path | None = None,
    send: bool = False,
    use_llm: bool | None = None,
) -> dict[str, Any]:
    del source_rank_path, send
    universe = load_universe(universe_path)
    theme_map = load_json_object(theme_map_path, {})
    alerts = load_latest_alerts(alerts_path)

    conn = connect_readonly(db_path)
    if conn is None:
        return build_empty_payload("SQLite 数据库不存在，无法分析。", hours)

    try:
        ids = candidate_event_ids(alerts, event_id, limit)
        events = [event for event_id_value in ids if (event := fetch_event(conn, event_id_value))]
        if not events and event_id is None:
            events = fetch_recent_priority_events(conn, hours, limit)
        if not events:
            return build_empty_payload("没有可分析的中高优先级事件。", hours)
        evidence_map = {int(event["id"]): evidence_for_event(conn, event) for event in events}
        payload = build_payload(events, evidence_map, universe, theme_map, hours)
        payload = maybe_apply_llm_enhancement(payload, events, evidence_map, universe, use_llm)
        payload = sanitize_payload(payload)
        payload["risk_review"] = review_payload(payload)
    finally:
        conn.close()

    assert_valid_analysis_payload(payload, set(universe))
    return payload


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    load_dotenv(ROOT_DIR / ".env")
    args = parse_args()
    use_llm: bool | None
    if args.llm and args.no_llm:
        raise SystemExit("--llm 和 --no-llm 不能同时使用")
    if args.llm:
        use_llm = True
    elif args.no_llm:
        use_llm = False
    else:
        use_llm = None
    payload = run_analysis(
        db_path=args.db,
        alerts_path=args.alerts,
        universe_path=args.universe,
        theme_map_path=args.theme_map,
        event_id=args.event_id,
        hours=args.hours,
        limit=args.limit,
        source_rank_path=args.source_rank,
        send=args.send,
        use_llm=use_llm,
    )
    output = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(output + "\n", encoding="utf-8")
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
