from __future__ import annotations

import argparse
import logging
from collections import defaultdict
from typing import Any

from dotenv import load_dotenv

import db
from common import DISCLAIMER, REPORTS_DIR, ROOT_DIR, ensure_disclaimer, json_loads, load_config, local_now, setup_logging
from notifications import (
    format_analysis_conclusion,
    format_digest_notification,
    format_list,
    format_news_time,
    format_tickers,
    send_notifications,
)


LOGGER = logging.getLogger("digest")

TECH_EVENTS = {"technology_breakthrough", "export_control", "supply_chain_shortage", "defense_contract"}
ECON_POLICY_EVENTS = {"government_policy", "rate_cut", "inflation", "energy_shock", "commodity_move"}
ANNOUNCEMENT_EVENTS = {"mega_order", "earnings", "merger_acquisition", "regulatory_risk"}
REPORT_TYPE_LABELS = {
    "morning": "早报",
    "evening": "晚报",
    "periodic": "周期汇总",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="生成投资信息监控摘要")
    parser.add_argument("--type", choices=["morning", "evening", "periodic"], default=None)
    parser.add_argument("--hours", type=int, default=None)
    parser.add_argument("--no-send", action="store_true")
    return parser.parse_args()


def resolve_report_type(arg_type: str | None) -> str:
    if arg_type:
        return arg_type
    now = local_now()
    if now.hour == 8:
        return "morning"
    if now.hour == 20:
        return "evening"
    return "periodic"


def event_links(event: dict[str, Any]) -> str:
    urls = json_loads(event.get("source_urls"), [])
    if not urls:
        return "无来源链接"
    return "\n".join(f"  - {url}" for url in urls[:5])


def event_block(event: dict[str, Any]) -> str:
    return "\n".join(
        [
            f"- **{event.get('title', '无标题')}**",
            f"  - 新闻时间：{format_news_time(event)}",
            f"  - 事件类型：`{event.get('event_type')}`，优先级：`{event.get('priority')}`，评分：{event.get('score')}",
            f"  - 简介：{event.get('summary') or event.get('title') or '无摘要'}",
            f"  - 分析结论：{format_analysis_conclusion(event)}",
            f"  - 触发原因：{event.get('trigger_reason') or '命中配置的事件关键词'}",
            f"  - 相关行业：{format_list(event.get('related_industries', []))}",
            f"  - 相关股票：{format_tickers(event.get('related_tickers', []))}",
            f"  - 风险：{event.get('risks') or '仍需人工核验事实、时间和影响范围'}",
            f"  - 来源链接：\n{event_links(event)}",
        ]
    )


def section(title: str, events: list[dict[str, Any]]) -> str:
    if not events:
        return f"## {title}\n\n暂无记录。"
    return f"## {title}\n\n" + "\n\n".join(event_block(event) for event in events[:12])


def collect_industries(events: list[dict[str, Any]]) -> list[str]:
    industries: list[str] = []
    for event in events:
        industries.extend(json_loads(event.get("related_industries"), []))
    return list(dict.fromkeys(industries))


def collect_tickers(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_symbol: dict[str, dict[str, Any]] = {}
    for event in events:
        for ticker in json_loads(event.get("related_tickers"), []):
            symbol = str(ticker.get("symbol", ""))
            if symbol and symbol not in by_symbol:
                by_symbol[symbol] = ticker
    return list(by_symbol.values())


def watchlist_block(events: list[dict[str, Any]]) -> str:
    tickers = collect_tickers(events)
    if not tickers:
        return "暂无明确关联股票。"
    lines = []
    for ticker in tickers[:30]:
        lines.append(
            f"- {ticker.get('symbol')} / {ticker.get('name')} / {ticker.get('exchange')} / "
            f"{ticker.get('industry')}：{ticker.get('reason', '产业链或文本命中')}"
        )
    return "\n".join(lines)


def risk_block(events: list[dict[str, Any]]) -> str:
    risks = []
    for event in events:
        if event.get("risks"):
            risks.append(str(event["risks"]))
    unique = list(dict.fromkeys(risks))
    if not unique:
        unique = ["新闻和公告可能存在延迟、翻译偏差或披露口径差异，需要人工核验。"]
    unique.append(DISCLAIMER)
    return "\n".join(f"- {item}" for item in unique[:12])


def build_report(report_type: str, events: list[dict[str, Any]]) -> str:
    now = local_now()
    report_label = REPORT_TYPE_LABELS.get(report_type, report_type)
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        event_type = event.get("event_type")
        if event_type in TECH_EVENTS:
            grouped["tech"].append(event)
        elif event_type in ECON_POLICY_EVENTS:
            grouped["policy"].append(event)
        elif event_type in ANNOUNCEMENT_EVENTS:
            grouped["announcement"].append(event)

    industries = collect_industries(events)

    content = [
        f"# 投资信息监控{report_label}",
        "",
        f"生成时间：{now.strftime('%Y-%m-%d %H:%M:%S %Z')}",
        "",
        section("今日重大科技新闻", grouped["tech"]),
        "",
        section("今日重大经济/政治/政策新闻", grouped["policy"]),
        "",
        section("今日重大订单/公司公告", grouped["announcement"]),
        "",
        "## 可能受影响行业",
        "",
        "、".join(industries[:30]) if industries else "暂无明确关联行业。",
        "",
        "## 可关注股票清单",
        "",
        watchlist_block(events),
        "",
        "## 风险提示",
        "",
        risk_block(events),
        "",
        DISCLAIMER,
        "",
    ]
    return ensure_disclaimer("\n".join(content))


def write_report(report_type: str, content: str) -> str:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    now = local_now()
    path = REPORTS_DIR / f"{now.strftime('%Y-%m-%d_%H%M')}_{report_type}.md"
    path.write_text(content, encoding="utf-8")
    return str(path)


def main() -> int:
    setup_logging("digest")
    load_dotenv(ROOT_DIR / ".env")
    args = parse_args()
    config = load_config()
    schedules = config.get("schedules", {}) if isinstance(config.get("schedules"), dict) else {}
    report_type = resolve_report_type(args.type)
    hours = args.hours or (24 if report_type in {"morning", "evening"} else int(schedules.get("medium_summary_hours", 4)))

    conn = db.connect()
    db.init_db(conn)
    events = db.get_recent_events(conn, hours=hours)
    content = build_report(report_type, events)
    report_path = write_report(report_type, content)
    db.store_daily_report(conn, report_type, local_now().strftime("%Y-%m-%d"), report_path, f"{len(events)} events")
    LOGGER.info("已生成摘要：%s", report_path)

    if not args.no_send:
        medium_events = db.get_unsent_medium_events(conn, hours=int(schedules.get("medium_summary_hours", 4)))
        if medium_events:
            message = format_digest_notification(medium_events, report_path)
            sent_channels = send_notifications(message, int(config.get("request_timeout_seconds", 15)))
            if sent_channels:
                for event in medium_events:
                    db.record_alert(conn, int(event["id"]), "medium", "digest", ",".join(sent_channels), message)
            LOGGER.info("中优先级汇总事件数：%s", len(medium_events))

    conn.close()
    LOGGER.info("摘要任务结束。%s", DISCLAIMER)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
