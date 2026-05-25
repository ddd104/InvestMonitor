from __future__ import annotations

from typing import Any

from common import DISCLAIMER


SCHEMA_VERSION = "2.0"
ALLOWED_PRIORITIES = {"high", "medium", "low"}
ALLOWED_CONFIDENCE = {"high", "medium", "low"}
PUSH_PRIORITIES = {"high", "medium"}

PROHIBITED_TERMS = (
    "买入",
    "卖出",
    "下单",
    "撤单",
    "目标价",
    "仓位",
    "止盈",
    "止损",
)

OVER_INFERENCE_TERMS = (
    "必然",
    "一定",
    "确定上涨",
    "确定受益",
    "无风险",
    "翻倍",
)


class AgentSchemaError(ValueError):
    pass


def sanitize_text(value: str) -> str:
    sanitized = value
    for term in PROHIBITED_TERMS:
        sanitized = sanitized.replace(term, "[交易性措辞已屏蔽]")
    return sanitized


def sanitize_payload(value: Any) -> Any:
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, list):
        return [sanitize_payload(item) for item in value]
    if isinstance(value, dict):
        return {key: sanitize_payload(item) for key, item in value.items()}
    return value


def iter_strings(value: Any, path: str = "$") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(value, str):
        found.append((path, value))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(iter_strings(item, f"{path}[{index}]"))
    elif isinstance(value, dict):
        for key, item in value.items():
            found.extend(iter_strings(item, f"{path}.{key}"))
    return found


def contains_prohibited_terms(value: Any) -> list[str]:
    issues: list[str] = []
    for path, text in iter_strings(value):
        for term in PROHIBITED_TERMS:
            if term in text:
                issues.append(f"{path} contains prohibited term: {term}")
    return issues


def contains_over_inference(value: Any) -> list[str]:
    issues: list[str] = []
    for path, text in iter_strings(value):
        for term in OVER_INFERENCE_TERMS:
            if term in text:
                issues.append(f"{path} may be over-inferred: {term}")
    return issues


def validate_analysis_payload(payload: dict[str, Any], universe_symbols: set[str]) -> list[str]:
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["payload must be a JSON object"]
    if payload.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION}")
    if payload.get("disclaimer") != DISCLAIMER:
        errors.append("disclaimer is missing or not exact")

    errors.extend(contains_prohibited_terms(payload))

    market = payload.get("market_research", {})
    if not isinstance(market, dict):
        errors.append("market_research must be an object")
        return errors

    for index, stock in enumerate(market.get("stocks", [])):
        if not isinstance(stock, dict):
            errors.append(f"market_research.stocks[{index}] must be an object")
            continue
        symbol = str(stock.get("symbol", "")).strip()
        if symbol not in universe_symbols:
            errors.append(f"stock must come from universe.csv: {symbol}")
        for key in ("match_reason", "evidence_sources", "confidence", "risks", "manual_checks"):
            if key not in stock:
                errors.append(f"stock {symbol} missing {key}")
        if stock.get("confidence") not in ALLOWED_CONFIDENCE:
            errors.append(f"stock {symbol} has invalid confidence")
        verification = stock.get("verification", {})
        verified = isinstance(verification, dict) and (
            verification.get("has_official_announcement") or verification.get("has_multi_source")
        )
        if stock.get("confidence") == "high" and not verified:
            errors.append(f"stock {symbol} cannot have high confidence without official or multi-source evidence")
        if not stock.get("evidence_sources"):
            errors.append(f"stock {symbol} needs evidence_sources")
        if not stock.get("risks"):
            errors.append(f"stock {symbol} needs risks")
        if not stock.get("manual_checks"):
            errors.append(f"stock {symbol} needs manual_checks")
    return errors


def assert_valid_analysis_payload(payload: dict[str, Any], universe_symbols: set[str]) -> None:
    errors = validate_analysis_payload(payload, universe_symbols)
    if errors:
        raise AgentSchemaError("; ".join(errors))
