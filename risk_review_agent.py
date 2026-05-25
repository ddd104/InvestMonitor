from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from common import DISCLAIMER, ROOT_DIR, utc_now_iso
from schemas import ALLOWED_PRIORITIES


RISK_EVENT_TYPES = {
    "export_control",
    "regulatory_risk",
    "supply_chain_shortage",
    "energy_shock",
    "commodity_move",
    "earnings",
}

HIGH_RISK_KEYWORDS = (
    "监管",
    "处罚",
    "诉讼",
    "调查",
    "制裁",
    "出口限制",
    "出口管制",
    "短缺",
    "供应链中断",
    "停产",
    "召回",
    "亏损",
    "违约",
    "liquidity",
    "lawsuit",
    "penalty",
    "sanction",
    "shortage",
    "disruption",
    "recall",
    "default",
)

MEDIUM_RISK_KEYWORDS = (
    "不确定",
    "可能",
    "或将",
    "传闻",
    "波动",
    "成本",
    "审批",
    "uncertain",
    "could",
    "may",
    "volatile",
)


def _unique(values: list[str], limit: int | None = None) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        normalized = str(value).strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        result.append(normalized)
        if limit is not None and len(result) >= limit:
            break
    return result


def _risk_keyword_level(text: str) -> str | None:
    folded = text.casefold()
    if any(keyword.casefold() in folded for keyword in HIGH_RISK_KEYWORDS):
        return "high"
    if any(keyword.casefold() in folded for keyword in MEDIUM_RISK_KEYWORDS):
        return "medium"
    return None


def _risk_level(events: list[dict[str, Any]], verified: bool) -> str:
    max_score = max((float(event.get("score") or 0) for event in events), default=0.0)
    event_types = {str(event.get("event_type") or "") for event in events}
    risk_text = " ".join(str(event.get("risks") or "") + " " + str(event.get("summary") or "") for event in events)
    keyword_level = _risk_keyword_level(risk_text)

    if verified and (max_score >= 75 or keyword_level == "high" or event_types & {"regulatory_risk", "export_control"}):
        return "high"
    if max_score >= 45 or keyword_level in {"high", "medium"} or event_types & RISK_EVENT_TYPES:
        return "medium"
    return "low"


def _confidence(verified: bool, event_count: int) -> str:
    if not verified:
        return "low"
    if event_count >= 2:
        return "high"
    return "medium"


def _priority_from_risk(risk_level: str) -> str:
    if risk_level in ALLOWED_PRIORITIES:
        return risk_level
    return "low"


def build_risk_review(stock_contexts: dict[str, dict[str, Any]]) -> dict[str, Any]:
    risk_stocks: list[dict[str, Any]] = []

    for symbol, context in stock_contexts.items():
        events = list(context.get("events", []))
        if not events:
            continue

        risk_events = [
            event
            for event in events
            if str(event.get("event_type") or "") in RISK_EVENT_TYPES
            or _risk_keyword_level(f"{event.get('risks', '')} {event.get('summary', '')}")
        ]
        if not risk_events:
            continue

        verified = any(bool(event.get("has_official_announcement") or event.get("has_multi_source")) for event in risk_events)
        risk_level = _risk_level(risk_events, verified)
        priority = _priority_from_risk(risk_level)
        if priority == "high" and not verified:
            priority = "medium"

        evidence_links: list[dict[str, Any]] = []
        for event in risk_events:
            evidence_links.extend(event.get("evidence_links", []))

        risks = _unique(
            [
                str(event.get("risks") or "")
                for event in risk_events
                if event.get("risks")
            ],
            limit=6,
        )
        if not risks:
            risks = ["已有关注事件出现风险关键词，需要人工复核影响范围。"]

        ticker = context.get("ticker", {})
        risk_stocks.append(
            {
                "symbol": symbol,
                "name": ticker.get("name", ""),
                "exchange": ticker.get("exchange", ""),
                "industry": ticker.get("industry", ""),
                "priority": priority,
                "risk_level": risk_level,
                "confidence": _confidence(verified, len(risk_events)),
                "match_reason": context.get("match_reason", "当前关注清单中存在风险事件映射。"),
                "risk_reason": "；".join(_unique([str(event.get("title") or "") for event in risk_events], limit=3)),
                "evidence_links": evidence_links[:8],
                "risks": risks,
                "manual_checks": [
                    "核对公司公告、交易所问询或监管披露是否已更新。",
                    "核对事件是否直接影响公司主营业务、客户或供应链。",
                    "核对同一事件是否已有两家以上独立来源交叉验证。",
                ],
                "verification": {
                    "has_official_announcement": any(bool(event.get("has_official_announcement")) for event in risk_events),
                    "has_multi_source": any(bool(event.get("has_multi_source")) for event in risk_events),
                },
                "matched_event_ids": [event.get("id") for event in risk_events if event.get("id") is not None],
            }
        )

    risk_order = {"high": 0, "medium": 1, "low": 2}
    risk_stocks.sort(key=lambda item: (risk_order.get(item["risk_level"], 9), item["symbol"]))
    return {
        "generated_at": utc_now_iso(),
        "scope": "current_watchlist",
        "risk_stocks": risk_stocks,
        "disclaimer": DISCLAIMER,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="复核分析 Agent 输出中的关注股票风险")
    parser.add_argument("--db", default=str(ROOT_DIR / "data" / "monitor.db"))
    parser.add_argument("--universe", default=str(ROOT_DIR / "universe.csv"))
    parser.add_argument("--theme-map", default=str(ROOT_DIR / "theme_map.json"))
    parser.add_argument("--source-rank", default=str(ROOT_DIR / "source_rank.json"))
    parser.add_argument("--hours", type=int, default=24)
    return parser.parse_args()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    args = parse_args()
    from analysis_agent import run_analysis

    payload = run_analysis(
        db_path=args.db,
        universe_path=args.universe,
        theme_map_path=args.theme_map,
        source_rank_path=args.source_rank,
        hours=args.hours,
        send=False,
    )
    print(json.dumps(payload["risk_review"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
