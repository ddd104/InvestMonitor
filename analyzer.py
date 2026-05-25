from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Any

from common import ROOT_DIR, hash_text, load_json_file, normalize_space


EVENT_TYPES = [
    "mega_order",
    "government_policy",
    "export_control",
    "rate_cut",
    "inflation",
    "earnings",
    "merger_acquisition",
    "regulatory_risk",
    "technology_breakthrough",
    "supply_chain_shortage",
    "defense_contract",
    "energy_shock",
    "commodity_move",
]

DEFAULT_EVENT_KEYWORDS: dict[str, list[str]] = {
    "mega_order": ["major contract", "large order", "mega order", "中标", "重大合同", "订单"],
    "government_policy": ["policy", "regulation", "subsidy", "tariff", "政策", "补贴", "关税"],
    "export_control": ["export control", "sanction", "blacklist", "entity list", "出口管制", "制裁"],
    "rate_cut": ["rate cut", "lower rates", "降息"],
    "inflation": ["inflation", "cpi", "ppi", "通胀", "消费者价格"],
    "earnings": ["earnings", "revenue", "profit", "guidance", "业绩", "财报", "预告"],
    "merger_acquisition": ["merger", "acquisition", "takeover", "并购", "收购", "重组"],
    "regulatory_risk": ["probe", "investigation", "fine", "penalty", "lawsuit", "监管", "处罚", "诉讼"],
    "technology_breakthrough": ["breakthrough", "launches", "new chip", "ai model", "突破", "发布", "新技术"],
    "supply_chain_shortage": ["shortage", "supply chain", "disruption", "短缺", "供应链"],
    "defense_contract": ["defense contract", "pentagon", "military contract", "国防", "军工"],
    "energy_shock": ["oil shock", "gas price", "crude", "opec", "能源", "原油", "天然气"],
    "commodity_move": ["copper", "lithium", "gold", "commodity", "大宗商品", "铜", "锂", "黄金"],
}

RISK_KEYWORDS = [
    "rumor",
    "unconfirmed",
    "could",
    "may",
    "expected",
    "可能",
    "或将",
    "传闻",
    "未经证实",
]


def resolve_project_path(value: str | None, default_name: str) -> Path:
    if not value:
        return ROOT_DIR / default_name
    path = Path(value)
    if not path.is_absolute():
        path = ROOT_DIR / path
    return path


def load_theme_map(path_value: str | None) -> dict[str, Any]:
    return load_json_file(resolve_project_path(path_value, "theme_map.json"), {})


def split_multi(value: str) -> list[str]:
    separators = [";", "|", "，", ","]
    items = [value]
    for separator in separators:
        items = [part for item in items for part in item.split(separator)]
    return [item.strip() for item in items if item.strip()]


def keyword_matches(text: str, keyword: str) -> bool:
    folded_text = normalize_space(text).casefold()
    folded_keyword = normalize_space(keyword).casefold()
    if not folded_keyword:
        return False
    if any(ord(char) > 127 for char in folded_keyword):
        return folded_keyword in folded_text
    if re.fullmatch(r"[a-z0-9][a-z0-9\s.+&/-]*", folded_keyword):
        pattern = r"(?<![a-z0-9])" + re.escape(folded_keyword).replace(r"\ ", r"\s+") + r"(?![a-z0-9])"
        return re.search(pattern, folded_text) is not None
    return folded_keyword in folded_text


def load_universe(path_value: str | None) -> list[dict[str, Any]]:
    path = resolve_project_path(path_value, "universe.csv")
    if not path.exists():
        return []

    last_error: UnicodeDecodeError | None = None
    for encoding in ("utf-8-sig", "gb18030"):
        tickers: list[dict[str, Any]] = []
        try:
            with path.open("r", encoding=encoding, newline="") as file:
                reader = csv.DictReader(file)
                for row in reader:
                    tickers.append(
                        {
                            "symbol": row.get("symbol", "").strip(),
                            "name": row.get("name", "").strip(),
                            "exchange": row.get("exchange", "").strip(),
                            "industry": row.get("industry", "").strip(),
                            "theme": row.get("theme", "").strip(),
                            "aliases": split_multi(row.get("aliases", "")),
                            "keywords": split_multi(row.get("keywords", "")),
                        }
                    )
            return tickers
        except UnicodeDecodeError as exc:
            last_error = exc
    if last_error:
        raise last_error
    return []


def merged_event_keywords(config: dict[str, Any]) -> dict[str, list[str]]:
    merged = {event_type: list(words) for event_type, words in DEFAULT_EVENT_KEYWORDS.items()}
    configured = config.get("event_keywords", {})
    if isinstance(configured, dict):
        for event_type, words in configured.items():
            if event_type not in EVENT_TYPES or not isinstance(words, list):
                continue
            merged[event_type] = list(dict.fromkeys(merged.get(event_type, []) + [str(word) for word in words]))
    return merged


def classify_events(text: str, config: dict[str, Any]) -> tuple[list[str], dict[str, list[str]]]:
    keywords = merged_event_keywords(config)
    matched_by_type: dict[str, list[str]] = {}
    for event_type in EVENT_TYPES:
        matches = [word for word in keywords.get(event_type, []) if keyword_matches(text, str(word))]
        if matches:
            matched_by_type[event_type] = matches
    return list(matched_by_type.keys()), matched_by_type


def industries_from_theme_map(
    event_types: list[str],
    text: str,
    theme_map: dict[str, Any],
) -> tuple[list[str], list[str], list[str]]:
    industries: list[str] = []
    themes: list[str] = []
    risks: list[str] = []

    event_map = theme_map.get("events", {}) if isinstance(theme_map, dict) else {}
    for event_type in event_types:
        item = event_map.get(event_type, {})
        if not isinstance(item, dict):
            continue
        industries.extend(str(value) for value in item.get("industries", []) if value)
        themes.extend(str(value) for value in item.get("themes", []) if value)
        if item.get("risk"):
            risks.append(str(item["risk"]))

    theme_defs = theme_map.get("themes", {}) if isinstance(theme_map, dict) else {}
    for theme_name, item in theme_defs.items():
        if not isinstance(item, dict):
            continue
        keywords = [str(value) for value in item.get("keywords", [])]
        if any(keyword_matches(text, keyword) for keyword in keywords):
            themes.append(str(theme_name))
            industries.extend(str(value) for value in item.get("industries", []) if value)
            if item.get("risk"):
                risks.append(str(item["risk"]))

    return (
        list(dict.fromkeys(industries)),
        list(dict.fromkeys(themes)),
        list(dict.fromkeys(risks)),
    )


def related_tickers(
    text: str,
    industries: list[str],
    themes: list[str],
    universe: list[dict[str, Any]],
    max_count: int = 12,
) -> list[dict[str, Any]]:
    industry_set = {item.casefold() for item in industries}
    theme_set = {item.casefold() for item in themes}
    matches: list[dict[str, Any]] = []

    for ticker in universe:
        terms = [
            ticker.get("symbol", ""),
            ticker.get("name", ""),
            *ticker.get("aliases", []),
            *ticker.get("keywords", []),
        ]
        direct_match = any(term and keyword_matches(text, str(term)) for term in terms)
        industry_match = str(ticker.get("industry", "")).casefold() in industry_set
        theme_match = any(part.casefold() in theme_set for part in split_multi(str(ticker.get("theme", ""))))
        if not (direct_match or industry_match or theme_match):
            continue

        reason = "文本直接命中" if direct_match else "产业链映射命中"
        matches.append(
            {
                "symbol": ticker.get("symbol", ""),
                "name": ticker.get("name", ""),
                "exchange": ticker.get("exchange", ""),
                "industry": ticker.get("industry", ""),
                "theme": ticker.get("theme", ""),
                "reason": reason,
            }
        )

    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for ticker in matches:
        symbol = str(ticker.get("symbol", ""))
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        unique.append(ticker)
    return unique[:max_count]


def choose_primary_event(event_types: list[str], config: dict[str, Any]) -> str | None:
    if not event_types:
        return None
    scoring = config.get("scoring", {})
    importance = scoring.get("event_importance", {}) if isinstance(scoring, dict) else {}
    return max(event_types, key=lambda event_type: float(importance.get(event_type, 50)))


def risk_text(text: str, event_risks: list[str]) -> str:
    risks = list(event_risks)
    folded = normalize_space(text).casefold()
    if any(keyword.casefold() in folded for keyword in RISK_KEYWORDS):
        risks.append("信息中存在不确定措辞，需要等待权威来源或公司公告确认")
    risks.append("事件影响方向和持续时间不确定，需要结合后续披露核验")
    return "；".join(list(dict.fromkeys(risks)))


def analysis_conclusion(event_type: str, industries: list[str], tickers: list[dict[str, Any]]) -> str:
    industry_text = "、".join(industries[:4]) if industries else "相关产业链"
    ticker_text = "、".join(str(ticker.get("symbol", "")) for ticker in tickers[:5] if ticker.get("symbol"))
    ticker_suffix = f"；股票池可关注：{ticker_text}" if ticker_text else "；当前股票池暂无明确公司映射"
    templates = {
        "mega_order": "订单类事件短期更偏需求验证，未来几天重点看合同金额、交付节奏和是否有更多公司公告确认。",
        "government_policy": "政策类事件可能影响估值和订单预期，未来几天重点看细则、适用范围和执行时间表。",
        "export_control": "出口管制会强化供应链不确定性，未来几天重点看受限清单、替代供应和企业回应。",
        "rate_cut": "利率变化会影响风险偏好和融资成本，未来几天重点看央行表态、收益率曲线和通胀数据。",
        "inflation": "通胀事件会影响成本、需求和利率预期，未来几天重点看能源、工资和核心通胀分项。",
        "earnings": "业绩事件需要区分一次性因素和经营趋势，未来几天重点看指引、订单和毛利率口径。",
        "merger_acquisition": "并购事件短期重点在审批和整合风险，未来几天看交易条款、监管反馈和融资安排。",
        "regulatory_risk": "监管风险会压制确定性，未来几天重点看执法主体、处罚范围和公司澄清。",
        "technology_breakthrough": "技术突破更偏主题催化，未来几天重点看客户验证、量产路径和商业化时间表。",
        "supply_chain_shortage": "供应链短缺可能带来交付扰动和价格波动，未来几天看库存、替代供应和下游排产。",
        "defense_contract": "防务事件通常和预算、合同执行有关，未来几天看拨款节奏、主承包商和分包链条。",
        "energy_shock": "能源冲击会传导到电力、化工、运输等成本端，未来几天重点看库存、地缘风险和供给恢复。",
        "commodity_move": "商品价格波动会影响资源品和制造成本，未来几天重点看库存、美元和需求数据。",
    }
    base = templates.get(event_type, "事件影响仍需结合多来源确认，未来几天重点看权威披露和产业链反馈。")
    return f"{base} 相关方向：{industry_text}{ticker_suffix}。"


def analyze_article(article: dict[str, Any], config: dict[str, Any]) -> dict[str, Any] | None:
    text = " ".join(
        str(article.get(field, ""))
        for field in ("title", "summary", "query", "source")
    )
    event_types, matched_by_type = classify_events(text, config)
    primary_event = choose_primary_event(event_types, config)
    if not primary_event:
        return None

    theme_map = load_theme_map(config.get("theme_map_path"))
    universe = load_universe(config.get("universe_path"))
    industries, themes, event_risks = industries_from_theme_map(event_types, text, theme_map)
    tickers = related_tickers(text, industries, themes, universe)
    matched_terms = [word for words in matched_by_type.values() for word in words]
    day_key = str(article.get("published_at") or "")[:10]
    relation_key = ",".join(ticker["symbol"] for ticker in tickers[:5]) or ",".join(industries[:3])
    hash_basis = "|".join([primary_event, day_key, relation_key, normalize_space(article.get("title", ""))[:120]])

    return {
        "event_hash": hash_text(hash_basis),
        "event_type": primary_event,
        "all_event_types": event_types,
        "title": article.get("title") or "无标题",
        "summary": article.get("summary") or article.get("title") or "",
        "source_urls": [article.get("url")] if article.get("url") else [],
        "related_industries": industries,
        "related_themes": themes,
        "related_tickers": tickers,
        "trigger_reason": f"命中事件关键词：{', '.join(list(dict.fromkeys(matched_terms))[:12])}",
        "risks": risk_text(text, event_risks),
        "analysis_conclusion": analysis_conclusion(primary_event, industries, tickers),
        "published_at": article.get("published_at"),
        "source": article.get("source"),
        "query": article.get("query"),
        "raw_text": text,
    }


def load_universe_for_db(config: dict[str, Any]) -> list[dict[str, Any]]:
    return load_universe(config.get("universe_path"))
