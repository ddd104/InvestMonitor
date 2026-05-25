from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from common import json_loads, normalize_space


DEFAULT_SCORING: dict[str, Any] = {
    "priority_thresholds": {"high": 75, "medium": 45},
    "event_importance": {
        "mega_order": 88,
        "government_policy": 82,
        "export_control": 86,
        "rate_cut": 80,
        "inflation": 78,
        "earnings": 70,
        "merger_acquisition": 76,
        "regulatory_risk": 82,
        "technology_breakthrough": 72,
        "supply_chain_shortage": 74,
        "defense_contract": 80,
        "energy_shock": 84,
        "commodity_move": 68,
    },
    "source_credibility": {
        "sec.gov": 100,
        "hkexnews.hk": 95,
        "cninfo.com.cn": 92,
        "reuters.com": 90,
        "apnews.com": 86,
        "bbc.co.uk": 82,
        "bloomberg.com": 88,
        "wsj.com": 86,
        "ft.com": 86,
    },
    "weights": {
        "event_importance": 0.30,
        "source_credibility": 0.18,
        "company_relevance": 0.18,
        "impact": 0.12,
        "freshness": 0.10,
        "multi_source": 0.08,
        "penalties": 0.04,
    },
    "amount_keywords": ["billion", "million", "contract", "order", "亿美元", "亿元", "重大合同", "中标"],
    "uncertainty_keywords": ["rumor", "unconfirmed", "could", "may", "可能", "或将", "传闻"],
}


def merged_scoring(config: dict[str, Any]) -> dict[str, Any]:
    scoring = dict(DEFAULT_SCORING)
    configured = config.get("scoring", {})
    if not isinstance(configured, dict):
        return scoring
    for key, value in configured.items():
        if isinstance(value, dict) and isinstance(scoring.get(key), dict):
            merged = dict(scoring[key])
            merged.update(value)
            scoring[key] = merged
        else:
            scoring[key] = value
    return scoring


def source_score(source: str, urls: list[str], scoring: dict[str, Any]) -> float:
    source_text = source.casefold()
    domains = [urlparse(url).netloc.casefold() for url in urls if url]
    candidates = [source_text, *domains]
    for domain, score in scoring.get("source_credibility", {}).items():
        if any(domain.casefold() in candidate for candidate in candidates):
            return float(score)
    return 55.0


def freshness_score(published_at: str | None) -> float:
    if not published_at:
        return 50.0
    value = published_at.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return 55.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    hours = max((datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds() / 3600, 0)
    if hours <= 4:
        return 100.0
    if hours <= 24:
        return 82.0
    if hours <= 72:
        return 60.0
    return 35.0


def impact_score(text: str, scoring: dict[str, Any]) -> float:
    folded = normalize_space(text).casefold()
    amount_hit = any(str(keyword).casefold() in folded for keyword in scoring.get("amount_keywords", []))
    if amount_hit:
        return 82.0
    if any(token in folded for token in ["exclusive", "first", "record", "重大", "首次"]):
        return 68.0
    return 45.0


def penalty_score(text: str, article_count: int, scoring: dict[str, Any]) -> float:
    folded = normalize_space(text).casefold()
    uncertainty_hit = any(str(keyword).casefold() in folded for keyword in scoring.get("uncertainty_keywords", []))
    uncertainty_penalty = 16.0 if uncertainty_hit else 0.0
    repeat_penalty = 8.0 if article_count >= 6 else 0.0
    return min(100.0, uncertainty_penalty + repeat_penalty)


def score_event(event: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    scoring = merged_scoring(config)
    weights = scoring.get("weights", {})
    event_type = event.get("event_type", "")
    urls = event.get("source_urls", [])
    if isinstance(urls, str):
        urls = json_loads(urls, [])

    related_tickers = event.get("related_tickers", [])
    if isinstance(related_tickers, str):
        related_tickers = json_loads(related_tickers, [])
    related_industries = event.get("related_industries", [])
    if isinstance(related_industries, str):
        related_industries = json_loads(related_industries, [])

    article_count = int(event.get("article_count") or 1)
    text = " ".join(str(event.get(field, "")) for field in ("title", "summary", "raw_text", "trigger_reason"))

    event_component = float(scoring.get("event_importance", {}).get(event_type, 50))
    source_component = source_score(str(event.get("source", "")), urls, scoring)
    relation_component = 90.0 if related_tickers else 64.0 if related_industries else 40.0
    impact_component = impact_score(text, scoring)
    freshness_component = freshness_score(event.get("published_at"))
    multi_source_component = min(100.0, 45.0 + max(len(urls), article_count) * 15.0)
    penalties = penalty_score(text, article_count, scoring)

    score = (
        event_component * float(weights.get("event_importance", 0.30))
        + source_component * float(weights.get("source_credibility", 0.18))
        + relation_component * float(weights.get("company_relevance", 0.18))
        + impact_component * float(weights.get("impact", 0.12))
        + freshness_component * float(weights.get("freshness", 0.10))
        + multi_source_component * float(weights.get("multi_source", 0.08))
        - penalties * float(weights.get("penalties", 0.04))
    )
    score = max(0.0, min(100.0, round(score, 1)))

    thresholds = scoring.get("priority_thresholds", {})
    if score >= float(thresholds.get("high", 75)):
        priority = "high"
    elif score >= float(thresholds.get("medium", 45)):
        priority = "medium"
    else:
        priority = "low"

    return {
        **event,
        "score": score,
        "priority": priority,
        "score_factors": {
            "event_importance": event_component,
            "source_credibility": source_component,
            "company_relevance": relation_component,
            "impact": impact_component,
            "freshness": freshness_component,
            "multi_source": multi_source_component,
            "penalties": penalties,
        },
    }
