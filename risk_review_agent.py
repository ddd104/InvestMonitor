from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from agent_schemas import contains_over_inference, contains_prohibited_terms
from common import DISCLAIMER, ROOT_DIR, utc_now_iso


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def review_payload(payload: dict[str, Any]) -> dict[str, Any]:
    prohibited_issues = contains_prohibited_terms(payload)
    over_inference_issues = contains_over_inference(payload)
    evidence_issues: list[str] = []
    confidence_issues: list[str] = []
    disclaimer_issues: list[str] = []

    if payload.get("disclaimer") != DISCLAIMER:
        disclaimer_issues.append("缺少或篡改免责声明：仅信息提醒，不是买卖建议，不自动交易。")

    market = payload.get("market_research", {})
    stocks = _as_list(market.get("stocks")) if isinstance(market, dict) else []
    for stock in stocks:
        if not isinstance(stock, dict):
            continue
        symbol = str(stock.get("symbol") or "UNKNOWN")
        evidence = _as_list(stock.get("evidence_sources"))
        if not evidence:
            evidence_issues.append(f"{symbol}: 缺少证据来源。")
        verification = stock.get("verification", {})
        verified = isinstance(verification, dict) and (
            verification.get("has_official_announcement") or verification.get("has_multi_source")
        )
        if stock.get("confidence") == "high" and not verified:
            confidence_issues.append(f"{symbol}: 没有官方公告或多来源验证，不能 high confidence。")
        if stock.get("confidence") != "low" and not evidence:
            confidence_issues.append(f"{symbol}: 证据不足，应降为 low confidence。")

    issues = prohibited_issues + over_inference_issues + evidence_issues + confidence_issues + disclaimer_issues
    return {
        "generated_at": utc_now_iso(),
        "passed": not issues,
        "checks": {
            "has_buy_sell_advice": bool(prohibited_issues),
            "has_target_price_or_position": any("目标价" in issue or "仓位" in issue for issue in prohibited_issues),
            "has_over_inference": bool(over_inference_issues),
            "has_insufficient_evidence": bool(evidence_issues or confidence_issues),
            "has_disclaimer_violation": bool(disclaimer_issues),
        },
        "risk_stocks": [],
        "issues": issues,
        "disclaimer": DISCLAIMER,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="复核分析 Agent JSON 是否违反安全边界")
    parser.add_argument("--input", default="-", help="JSON 文件路径；默认从 stdin 读取")
    return parser.parse_args()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    args = parse_args()
    if args.input == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(args.input).read_text(encoding="utf-8")
    payload = json.loads(raw)
    result = review_payload(payload)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
