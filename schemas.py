from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from common import DISCLAIMER


SCHEMA_VERSION = "1.0"
ALLOWED_PRIORITIES = {"high", "medium", "low"}
ALLOWED_CONFIDENCE = {"high", "medium", "low"}
ALLOWED_RISK_LEVELS = {"high", "medium", "low"}
PUSH_PRIORITIES = {"high", "medium"}

PROHIBITED_OUTPUT_TERMS = (
    "买入",
    "卖出",
    "目标价",
    "仓位",
    "止盈",
    "止损",
    "下单",
)

AGENT_OUTPUT_SCHEMA: dict[str, Any] = {
    "schema_version": SCHEMA_VERSION,
    "required_top_level_fields": [
        "schema_version",
        "generated_at",
        "disclaimer",
        "market_research",
        "risk_review",
        "notification",
    ],
    "priority_values": sorted(ALLOWED_PRIORITIES),
    "confidence_values": sorted(ALLOWED_CONFIDENCE),
    "risk_level_values": sorted(ALLOWED_RISK_LEVELS),
    "push_priority_values": sorted(PUSH_PRIORITIES),
}


class SchemaValidationError(ValueError):
    """Raised when an agent payload violates the restricted JSON contract."""


def priority_is_pushable(priority: str | None) -> bool:
    return str(priority or "").casefold() in PUSH_PRIORITIES


def _iter_strings(value: Any, path: str = "$") -> Iterable[tuple[str, str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _iter_strings(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _iter_strings(item, f"{path}[{index}]")


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def sanitize_trading_language(value: Any) -> Any:
    if isinstance(value, str):
        sanitized = value
        for term in PROHIBITED_OUTPUT_TERMS:
            sanitized = sanitized.replace(term, "[交易性措辞已屏蔽]")
        return sanitized
    if isinstance(value, list):
        return [sanitize_trading_language(item) for item in value]
    if isinstance(value, dict):
        return {key: sanitize_trading_language(item) for key, item in value.items()}
    return value


def _verification_allows_high(item: dict[str, Any]) -> bool:
    verification = item.get("verification", {})
    if not isinstance(verification, dict):
        return False
    return bool(verification.get("has_official_announcement") or verification.get("has_multi_source"))


def _validate_priority_item(item: Any, path: str, errors: list[str]) -> None:
    if not isinstance(item, dict):
        errors.append(f"{path} must be an object")
        return

    priority = str(item.get("priority", "")).casefold()
    confidence = str(item.get("confidence", "")).casefold()
    if priority not in ALLOWED_PRIORITIES:
        errors.append(f"{path}.priority must be one of {sorted(ALLOWED_PRIORITIES)}")
    if confidence not in ALLOWED_CONFIDENCE:
        errors.append(f"{path}.confidence must be one of {sorted(ALLOWED_CONFIDENCE)}")
    if priority == "high" and not _verification_allows_high(item):
        errors.append(f"{path} cannot be high priority without official evidence or multi-source verification")


def _validate_stock_item(item: Any, path: str, universe_symbols: set[str] | None, errors: list[str]) -> None:
    _validate_priority_item(item, path, errors)
    if not isinstance(item, dict):
        return

    symbol = str(item.get("symbol", "")).strip()
    if not symbol:
        errors.append(f"{path}.symbol is required")
    elif universe_symbols is not None and symbol not in universe_symbols:
        errors.append(f"{path}.symbol is not present in universe.csv: {symbol}")

    for key in ("match_reason", "risks", "manual_checks"):
        if key not in item:
            errors.append(f"{path}.{key} is required")

    evidence = _as_list(item.get("evidence_links")) or _as_list(item.get("evidence_sources"))
    if not evidence:
        errors.append(f"{path}.evidence_links or evidence_sources must contain at least one evidence link")
    if not _as_list(item.get("risks")):
        errors.append(f"{path}.risks must contain at least one risk item")
    if not _as_list(item.get("manual_checks")):
        errors.append(f"{path}.manual_checks must contain at least one manual check")


def _validate_risk_stock_item(item: Any, path: str, universe_symbols: set[str] | None, errors: list[str]) -> None:
    _validate_stock_item(item, path, universe_symbols, errors)
    if not isinstance(item, dict):
        return

    risk_level = str(item.get("risk_level", "")).casefold()
    if risk_level not in ALLOWED_RISK_LEVELS:
        errors.append(f"{path}.risk_level must be one of {sorted(ALLOWED_RISK_LEVELS)}")


def validate_agent_output(payload: Any, universe_symbols: set[str] | None = None) -> list[str]:
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["payload must be a JSON object"]

    for field in AGENT_OUTPUT_SCHEMA["required_top_level_fields"]:
        if field not in payload:
            errors.append(f"missing top-level field: {field}")

    if payload.get("schema_version") not in {SCHEMA_VERSION, "2.0"}:
        errors.append(f"schema_version must be {SCHEMA_VERSION} or 2.0")
    if payload.get("disclaimer") != DISCLAIMER:
        errors.append("disclaimer must be present and exact")

    for path, text in _iter_strings(payload):
        for term in PROHIBITED_OUTPUT_TERMS:
            if term in text:
                errors.append(f"{path} contains prohibited trading language: {term}")

    market = payload.get("market_research", {})
    if isinstance(market, dict):
        for index, item in enumerate(_as_list(market.get("industries"))):
            _validate_priority_item(item, f"market_research.industries[{index}]", errors)
        for index, item in enumerate(_as_list(market.get("stocks"))):
            _validate_stock_item(item, f"market_research.stocks[{index}]", universe_symbols, errors)
    else:
        errors.append("market_research must be an object")

    risk_review = payload.get("risk_review", {})
    if isinstance(risk_review, dict):
        for index, item in enumerate(_as_list(risk_review.get("risk_stocks"))):
            _validate_risk_stock_item(item, f"risk_review.risk_stocks[{index}]", universe_symbols, errors)
    else:
        errors.append("risk_review must be an object")

    notification = payload.get("notification", {})
    if isinstance(notification, dict):
        filters = set(str(item).casefold() for item in _as_list(notification.get("push_priority_filter")))
        if filters != PUSH_PRIORITIES:
            errors.append("notification.push_priority_filter must be exactly high and medium")
    else:
        errors.append("notification must be an object")

    return errors


def assert_valid_agent_output(payload: Any, universe_symbols: set[str] | None = None) -> None:
    errors = validate_agent_output(payload, universe_symbols)
    if errors:
        raise SchemaValidationError("; ".join(errors))


def collect_pushable_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    market = payload.get("market_research", {})
    if isinstance(market, dict):
        for section_name in ("industries", "stocks"):
            for item in _as_list(market.get(section_name)):
                if isinstance(item, dict) and priority_is_pushable(item.get("priority")):
                    items.append({"section": section_name, **item})

    risk_review = payload.get("risk_review", {})
    if isinstance(risk_review, dict):
        for item in _as_list(risk_review.get("risk_stocks")):
            if isinstance(item, dict) and priority_is_pushable(item.get("priority")):
                items.append({"section": "risk_stocks", **item})
    return items
