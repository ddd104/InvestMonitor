from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

import db
from common import DISCLAIMER, ROOT_DIR, clip_text, save_json_file, utc_now_iso
from notifications import send_notifications


LOGGER = logging.getLogger("agent_flow")
LATEST_ALERTS_PATH = ROOT_DIR / "latest_news_alerts.json"
AGENT_ALERT_CHANNEL = "agent_analysis"
PRIORITY_LABELS = {"high": "高", "medium": "中", "low": "低", "manual": "手动"}
CONFIDENCE_LABELS = {"high": "高", "medium": "中", "low": "低"}
CHECK_LABELS = {
    "has_buy_sell_advice": "包含买卖建议",
    "has_target_price_or_position": "包含目标价或仓位建议",
    "has_over_inference": "存在过度推断",
    "has_insufficient_evidence": "存在证据不足",
    "has_disclaimer_violation": "违反免责声明",
}
LLM_STATUS_LABELS = {"used": "已使用", "disabled": "未启用", "failed": "失败"}


def load_latest_alerts() -> dict[str, Any]:
    if not LATEST_ALERTS_PATH.exists():
        return {"alerts": []}
    try:
        data = json.loads(LATEST_ALERTS_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"alerts": []}
    if not isinstance(data, dict):
        return {"alerts": []}
    data.setdefault("alerts", [])
    if not isinstance(data["alerts"], list):
        data["alerts"] = []
    return data


def save_latest_alerts(data: dict[str, Any]) -> None:
    save_json_file(LATEST_ALERTS_PATH, data)


def queue_latest_alert(event: dict[str, Any], source_module: str) -> None:
    priority = str(event.get("priority") or "").casefold()
    if priority not in {"high", "medium"}:
        return

    event_id = int(event["id"])
    data = load_latest_alerts()
    alerts = []
    for item in data.get("alerts", []):
        if not isinstance(item, dict):
            continue
        try:
            existing_event_id = int(item.get("event_id") or -1)
        except (TypeError, ValueError):
            existing_event_id = -1
        if existing_event_id != event_id:
            alerts.append(item)
    alerts.insert(
        0,
        {
            "event_id": event_id,
            "priority": priority,
            "title": event.get("title", ""),
            "source_module": source_module,
            "status": "pending",
            "queued_at": utc_now_iso(),
        },
    )
    data["alerts"] = alerts[:100]
    save_latest_alerts(data)


def run_analysis_agent(event_id: int | None = None, timeout: int = 120) -> tuple[bool, dict[str, Any] | None, str]:
    command = [sys.executable, str(ROOT_DIR / "analysis_agent.py")]
    if event_id is not None:
        command.extend(["--event-id", str(event_id)])
    completed = subprocess.run(
        command,
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        return False, None, clip_text((completed.stderr or completed.stdout).strip(), 1200)
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return False, None, "analysis_agent.py 输出不是合法 JSON。"
    return True, payload, ""


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _compact_list(value: Any, limit: int, text_limit: int) -> list[str]:
    return [clip_text(str(item), text_limit) for item in _as_list(value)[:limit]]


def _compact_issue(value: Any, text_limit: int) -> str:
    text = str(value)
    if "contains prohibited term" in text:
        return "发现交易性措辞，已由风控复核拦截。"
    if "may be over-inferred" in text:
        return "发现过度推断措辞，需降级处理。"
    text = text.replace("high confidence", "高置信度").replace("low confidence", "低置信度")
    return clip_text(text, text_limit)


def _compact_evidence(value: Any, limit: int) -> list[dict[str, Any]]:
    evidence = []
    for item in _as_list(value)[:limit]:
        source = _as_dict(item)
        evidence.append(
            {
                "来源": clip_text(str(source.get("source") or "未标明"), 40),
                "链接": clip_text(str(source.get("url") or ""), 180),
                "是否官方": "是" if source.get("is_official") else "否",
            }
        )
    return evidence


def _priority_label(value: Any) -> str:
    return PRIORITY_LABELS.get(str(value or "").casefold(), "未知")


def _confidence_label(value: Any) -> str:
    return CONFIDENCE_LABELS.get(str(value or "").casefold(), "未知")


def _compact_industry(item: Any, evidence_limit: int) -> dict[str, Any]:
    industry = _as_dict(item)
    return {
        "行业": clip_text(str(industry.get("industry") or ""), 40),
        "优先级": _priority_label(industry.get("priority")),
        "置信度": _confidence_label(industry.get("confidence")),
        "原因": clip_text(str(industry.get("reason") or ""), 120),
        "风险": _compact_list(industry.get("risks"), 2, 70),
        "人工核查项": _compact_list(industry.get("manual_checks"), 2, 70),
        "证据来源": _compact_evidence(industry.get("evidence_sources"), evidence_limit),
    }


def _compact_stock(item: Any, evidence_limit: int) -> dict[str, Any]:
    stock = _as_dict(item)
    return {
        "代码": stock.get("symbol", ""),
        "名称": clip_text(str(stock.get("name") or ""), 32),
        "优先级": _priority_label(stock.get("priority")),
        "置信度": _confidence_label(stock.get("confidence")),
        "匹配原因": clip_text(str(stock.get("match_reason") or stock.get("related_reason") or ""), 150),
        "风险": _compact_list(stock.get("risks"), 2, 80),
        "人工核查项": _compact_list(stock.get("manual_checks"), 2, 80),
        "证据来源": _compact_evidence(stock.get("evidence_sources"), evidence_limit),
    }


def _compact_risk_review(value: Any) -> dict[str, Any]:
    review = _as_dict(value)
    checks = []
    for key, raw_value in _as_dict(review.get("checks")).items():
        checks.append({"项目": CHECK_LABELS.get(str(key), str(key)), "结果": "是" if raw_value else "否"})
    return {
        "是否通过": "是" if review.get("passed", True) else "否",
        "检查项": checks,
        "问题": [_compact_issue(item, 100) for item in _as_list(review.get("issues"))[:4]],
    }


def _compact_llm_analysis(value: Any) -> dict[str, Any]:
    llm = _as_dict(value)
    return {
        "是否启用": "是" if llm.get("enabled", False) else "否",
        "模型": clip_text(str(llm.get("model") or ""), 60),
        "状态": LLM_STATUS_LABELS.get(str(llm.get("status") or "").casefold(), clip_text(str(llm.get("status") or ""), 40)),
        "错误": "有错误，请查看日志文件。" if llm.get("error") else "",
    }


def _build_telegram_payload(
    payload: dict[str, Any],
    stock_limit: int,
    industry_limit: int,
    evidence_limit: int,
    summary_limit: int,
) -> dict[str, Any]:
    market = _as_dict(payload.get("market_research"))
    return {
        "结构版本": payload.get("schema_version"),
        "生成时间": payload.get("generated_at"),
        "免责声明": payload.get("disclaimer", DISCLAIMER),
        "已分析事件编号": _as_list(payload.get("analyzed_event_ids"))[:12],
        "市场研究": {
            "摘要": clip_text(str(market.get("summary") or ""), summary_limit),
            "行业": [_compact_industry(item, evidence_limit) for item in _as_list(market.get("industries"))[:industry_limit]],
            "股票": [_compact_stock(item, evidence_limit) for item in _as_list(market.get("stocks"))[:stock_limit]],
        },
        "风控复核": _compact_risk_review(payload.get("risk_review")),
        "大模型分析": _compact_llm_analysis(payload.get("llm_analysis")),
    }


def compact_payload_for_telegram(payload: dict[str, Any]) -> str:
    for stock_limit, industry_limit, evidence_limit, summary_limit in (
        (6, 4, 2, 360),
        (4, 3, 1, 260),
        (2, 2, 1, 180),
        (1, 1, 1, 120),
    ):
        compact = _build_telegram_payload(payload, stock_limit, industry_limit, evidence_limit, summary_limit)
        text = json.dumps(compact, ensure_ascii=False, indent=2)
        if len(text) <= 3600:
            return text

    fallback = _build_telegram_payload(payload, stock_limit=0, industry_limit=0, evidence_limit=0, summary_limit=160)
    return json.dumps(fallback, ensure_ascii=False, indent=2)


def trigger_agent_analysis(
    conn: Any,
    config: dict[str, Any],
    event_id: int,
    event: dict[str, Any],
    source_module: str,
) -> list[str]:
    priority = str(event.get("priority") or "").casefold()
    if priority not in {"high", "medium"}:
        return []
    if db.has_alert(conn, event_id, priority, AGENT_ALERT_CHANNEL):
        return []

    queue_latest_alert(event, source_module)
    ok, payload, error = run_analysis_agent(event_id, timeout=int(config.get("request_timeout_seconds", 15)) * 8)
    if not ok or payload is None:
        LOGGER.error("analysis_agent.py 失败：%s", error)
        return []

    review = payload.get("risk_review", {})
    if isinstance(review, dict) and not review.get("passed", True):
        message = json.dumps(
            {
                "analysis_status": "blocked_by_risk_review",
                "event_id": event_id,
                "issues": review.get("issues", []),
                "disclaimer": DISCLAIMER,
            },
            ensure_ascii=False,
            indent=2,
        )
    else:
        message = compact_payload_for_telegram(payload)

    sent_channels = send_notifications(message, int(config.get("request_timeout_seconds", 15)))
    if sent_channels:
        db.record_alert(conn, event_id, priority, AGENT_ALERT_CHANNEL, ",".join(sent_channels), message)
    return sent_channels
