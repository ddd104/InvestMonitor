from __future__ import annotations

import copy
import json
from typing import Any

from common import DISCLAIMER
from notifications import send_notifications
from schemas import PUSH_PRIORITIES, collect_pushable_items, priority_is_pushable


def _filter_list(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict) and priority_is_pushable(item.get("priority"))]


def filter_payload_by_priority(payload: dict[str, Any]) -> dict[str, Any]:
    filtered = copy.deepcopy(payload)

    market = filtered.get("market_research", {})
    if isinstance(market, dict):
        market["industries"] = _filter_list(market.get("industries"))
        market["stocks"] = _filter_list(market.get("stocks"))

    risk_review = filtered.get("risk_review", {})
    if isinstance(risk_review, dict):
        risk_review["risk_stocks"] = _filter_list(risk_review.get("risk_stocks"))

    notification = filtered.setdefault("notification", {})
    if isinstance(notification, dict):
        notification["push_priority_filter"] = sorted(PUSH_PRIORITIES)
        notification["pushable_count"] = len(collect_pushable_items(filtered))

    return filtered


def send_agent_result(payload: dict[str, Any], timeout: int = 15) -> list[str]:
    filtered = filter_payload_by_priority(payload)
    if not collect_pushable_items(filtered):
        return []

    message = json.dumps(filtered, ensure_ascii=False, indent=2)
    if DISCLAIMER not in message:
        message = f"{message}\n{DISCLAIMER}"
    return send_notifications(message, timeout=timeout)
