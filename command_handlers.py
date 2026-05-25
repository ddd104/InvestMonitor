from __future__ import annotations

import csv
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import db
from agent_flow import LATEST_ALERTS_PATH, compact_payload_for_telegram, load_latest_alerts, run_analysis_agent, save_latest_alerts
from common import CONFIG_PATH, DATA_DIR, DISCLAIMER, REPORTS_DIR, ROOT_DIR, clip_text, json_loads, load_config, load_state, local_now, save_json_file, save_state, utc_now_iso


PENDING_CHANGES_PATH = ROOT_DIR / "pending_changes.json"
BACKUPS_DIR = ROOT_DIR / "backups"
UNIVERSE_PATH = ROOT_DIR / "universe.csv"
THEME_MAP_PATH = ROOT_DIR / "theme_map.json"
FIXED_SCAN_SCRIPTS = ["news_scout.py", "announcements.py"]
FIXED_SCAN_LABELS = {
    "news_scout.py": "新闻采集",
    "announcements.py": "公告采集",
}
NATURAL_LANGUAGE_EXAMPLES = (
    "我可以处理这些中文自然语言：\n"
    "- 根据最新新闻分析当前形势\n"
    "- 扫描最新新闻和公告\n"
    "- 查看最近事件\n"
    "- 查看系统状态\n"
    "- 查看关键词、查询词、股票池或提醒阈值\n"
    "- 添加关键词 国产算力\n"
    "- 删除关键词 国产算力\n"
    "修改类请求仍会先进入待确认状态，需要再发送 /confirm <change_id>。"
)


@dataclass(frozen=True)
class CommandResult:
    text: str
    ok: bool = True


def split_args(text: str) -> tuple[str, str]:
    stripped = text.strip()
    if not stripped:
        return "", ""
    parts = stripped.split(maxsplit=1)
    command = parts[0].split("@", 1)[0].casefold()
    rest = parts[1].strip() if len(parts) > 1 else ""
    return command, rest


def split_pipe(value: str) -> list[str]:
    return [part.strip() for part in value.split("|")]


def split_multi(value: str) -> list[str]:
    items = [value or ""]
    for separator in (";", ",", "，"):
        items = [part for item in items for part in item.split(separator)]
    return [item.strip() for item in items if item.strip()]


def normalize_natural_text(text: str) -> str:
    return re.sub(r"\s+", "", text.strip()).casefold()


def contains_any(value: str, words: tuple[str, ...]) -> bool:
    return any(word in value for word in words)


def extract_keyword_after(text: str, prefixes: tuple[str, ...]) -> str:
    stripped = text.strip()
    normalized = normalize_natural_text(stripped)
    for prefix in prefixes:
        compact_prefix = normalize_natural_text(prefix)
        if normalized.startswith(compact_prefix):
            return stripped[len(prefix) :].strip(" ：:，,。")
    return ""


def with_natural_prefix(result: CommandResult, intent: str) -> CommandResult:
    return CommandResult(f"已按自然语言理解为：{intent}。\n\n{result.text}", ok=result.ok)


def load_pending_changes() -> dict[str, Any]:
    if not PENDING_CHANGES_PATH.exists():
        return {"changes": {}}
    try:
        data = json.loads(PENDING_CHANGES_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"changes": {}}
    if not isinstance(data, dict):
        return {"changes": {}}
    data.setdefault("changes", {})
    if not isinstance(data["changes"], dict):
        data["changes"] = {}
    return data


def save_pending_changes(data: dict[str, Any]) -> None:
    save_json_file(PENDING_CHANGES_PATH, data)


def new_change_id() -> str:
    return f"chg_{local_now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"


def create_pending_change(action: str, payload: dict[str, Any], summary: str, requested_by: str) -> CommandResult:
    data = load_pending_changes()
    change_id = new_change_id()
    data["changes"][change_id] = {
        "id": change_id,
        "action": action,
        "payload": payload,
        "summary": summary,
        "requested_by": requested_by,
        "status": "pending",
        "created_at": utc_now_iso(),
    }
    save_pending_changes(data)
    return CommandResult(
        "\n".join(
            [
                "已创建待确认修改。",
                f"change_id: {change_id}",
                f"内容: {summary}",
                f"确认执行: /confirm {change_id}",
                f"取消修改: /cancel {change_id}",
            ]
        )
    )


def backup_file(path: Path) -> Path | None:
    if not path.exists():
        return None
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    backup_name = f"{local_now().strftime('%Y%m%d_%H%M%S')}_{path.name}"
    backup_path = BACKUPS_DIR / backup_name
    shutil.copy2(path, backup_path)
    return backup_path


def save_config_with_backup(config: dict[str, Any]) -> None:
    backup_file(CONFIG_PATH)
    save_json_file(CONFIG_PATH, config)


def read_universe_rows() -> tuple[list[dict[str, str]], list[str]]:
    if not UNIVERSE_PATH.exists():
        fieldnames = ["symbol", "name", "exchange", "industry", "theme", "aliases", "keywords"]
        return [], fieldnames

    last_error: UnicodeDecodeError | None = None
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            with UNIVERSE_PATH.open("r", encoding=encoding, newline="") as file:
                reader = csv.DictReader(file)
                fieldnames = list(reader.fieldnames or ["symbol", "name", "exchange", "industry", "theme", "aliases", "keywords"])
                rows = [{key: str(row.get(key, "") or "") for key in fieldnames} for row in reader]
                return rows, fieldnames
        except UnicodeDecodeError as exc:
            last_error = exc
    if last_error:
        raise last_error
    return [], ["symbol", "name", "exchange", "industry", "theme", "aliases", "keywords"]


def write_universe_rows(rows: list[dict[str, str]], fieldnames: list[str]) -> None:
    required = ["symbol", "name", "exchange", "industry", "theme", "aliases", "keywords"]
    merged_fieldnames = list(dict.fromkeys(fieldnames + required))
    backup_file(UNIVERSE_PATH)
    with UNIVERSE_PATH.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=merged_fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in merged_fieldnames})


def parse_duration(value: str) -> int | None:
    raw_value = value.strip().casefold()
    if not raw_value:
        return None
    unit = raw_value[-1]
    number_text = raw_value[:-1]
    if unit not in {"m", "h", "d"} or not number_text.isdigit():
        return None
    amount = int(number_text)
    if amount <= 0:
        return None
    seconds = amount * {"m": 60, "h": 3600, "d": 86400}[unit]
    return min(seconds, 30 * 86400)


def pause_until_from_seconds(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def is_paused() -> tuple[bool, str]:
    state = load_state()
    controller_state = state.get("telegram_controller", {})
    paused_until = str(controller_state.get("paused_until") or "")
    if not paused_until:
        return False, ""
    try:
        dt = datetime.fromisoformat(paused_until)
    except ValueError:
        return False, ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    if dt > datetime.now(timezone.utc):
        return True, paused_until
    return False, ""


def handle_help() -> CommandResult:
    return CommandResult(
        "\n".join(
            [
                "支持命令：",
                "/status",
                "/latest",
                "/digest today",
                "/scan_now",
                "/analyze_latest",
                "/reanalyze <event_id>",
                "/watch <event_id>",
                "/ignore <event_id>",
                "/keywords",
                "/add_keyword <关键词>",
                "/remove_keyword <关键词>",
                "/queries",
                "/add_query <名称> | <查询语句>",
                "/remove_query <名称>",
                "/watchlist",
                "/add_ticker <股票代码> | <名称> | <市场> | <行业> | <主题逗号分隔> | <关键词逗号分隔>",
                "/remove_ticker <股票代码>",
                "/thresholds",
                "/set_threshold <股票代码> | above或below | <提醒阈值>",
                "/remove_threshold <股票代码> | above或below",
                "/pause <时长，例如 2h>",
                "/resume",
                "/confirm <change_id>",
                "/cancel <change_id>",
                "",
                "修改类命令会先进入 pending_changes.json，确认后才写入。",
            ]
        )
    )


def handle_status() -> CommandResult:
    config = load_config()
    pending = load_pending_changes()
    pending_count = sum(1 for item in pending.get("changes", {}).values() if item.get("status") == "pending")
    rows, _ = read_universe_rows()
    state = load_state()
    paused, paused_until = is_paused()
    telegram_state = state.get("telegram_controller", {})
    text = [
        "当前状态：",
        f"通知暂停: {'是' if paused else '否'}",
        f"暂停至: {paused_until or '无'}",
        f"关键词数量: {len(config.get('keywords', [])) if isinstance(config.get('keywords'), list) else 0}",
        f"新闻查询数量: {len(config.get('global_news_queries', [])) if isinstance(config.get('global_news_queries'), list) else 0}",
        f"股票池数量: {len(rows)}",
        f"待确认修改: {pending_count}",
        f"last_update_id: {telegram_state.get('last_update_id', '无')}",
    ]
    return CommandResult("\n".join(text))


def summarize_events(events: list[dict[str, Any]], title: str) -> CommandResult:
    if not events:
        return CommandResult(f"{title}\n暂无事件。")
    lines = [title]
    for event in events[:6]:
        event_id = event.get("id", "未知")
        lines.append(
            f"- 事件 {event_id} | 优先级：{priority_label(event.get('priority'))} | 评分：{event.get('score', 0)} | 类型：{event.get('event_type', '未知')}"
        )
    return CommandResult("\n".join(lines))


def priority_label(value: Any) -> str:
    return {"high": "高", "medium": "中", "low": "低", "manual": "手动"}.get(str(value or "").casefold(), "未知")


def handle_latest() -> CommandResult:
    if not (DATA_DIR / "monitor.db").exists():
        return CommandResult("暂无 SQLite 数据库。")
    conn = db.connect()
    try:
        events = db.get_recent_events(conn, hours=24)
    finally:
        conn.close()
    return summarize_events(events, "最近 24 小时事件：")


def handle_digest(rest: str) -> CommandResult:
    if rest.strip().casefold() != "today":
        return CommandResult("用法：/digest today", ok=False)

    today = local_now().strftime("%Y-%m-%d")
    reports = sorted(REPORTS_DIR.glob(f"{today}*.md"), key=lambda path: path.stat().st_mtime, reverse=True)
    if reports:
        content = reports[0].read_text(encoding="utf-8", errors="replace")
        return CommandResult(f"今日最新摘要文件：{reports[0].name}\n\n{clip_text(content, 1600)}")
    return handle_latest()


def handle_keywords() -> CommandResult:
    config = load_config()
    keywords = config.get("keywords", [])
    if not isinstance(keywords, list) or not keywords:
        return CommandResult("当前未配置关键词。")
    return CommandResult("当前关键词：\n" + "\n".join(f"- {item}" for item in keywords[:80]))


def handle_queries() -> CommandResult:
    config = load_config()
    queries = config.get("global_news_queries", [])
    if not isinstance(queries, list) or not queries:
        return CommandResult("当前未配置新闻查询词。")
    lines = ["当前新闻查询："]
    for item in queries[:30]:
        if isinstance(item, dict):
            lines.append(f"- {item.get('name')}: {item.get('query')}")
        else:
            lines.append(f"- {item}")
    return CommandResult("\n".join(lines))


def handle_watchlist() -> CommandResult:
    rows, _ = read_universe_rows()
    if not rows:
        return CommandResult("当前 universe.csv 股票池为空。")
    lines = ["当前股票池："]
    for row in rows[:50]:
        lines.append(
            f"- {row.get('symbol')} | {row.get('name')} | {row.get('exchange')} | {row.get('industry')} | {row.get('theme')}"
        )
    if len(rows) > 50:
        lines.append(f"... 还有 {len(rows) - 50} 条")
    return CommandResult("\n".join(lines))


def handle_thresholds() -> CommandResult:
    config = load_config()
    thresholds = config.get("price_thresholds", {})
    if not isinstance(thresholds, dict) or not thresholds:
        return CommandResult("当前未配置提醒阈值。")
    lines = ["当前提醒阈值："]
    for symbol, rule in thresholds.items():
        lines.append(f"- {symbol}: {rule}")
    return CommandResult("\n".join(lines))


def pending_add_keyword(rest: str, chat_id: str) -> CommandResult:
    keyword = rest.strip()
    if not keyword:
        return CommandResult("用法：/add_keyword <关键词>", ok=False)
    return create_pending_change("add_keyword", {"keyword": keyword}, f"新增关键词：{keyword}", chat_id)


def pending_remove_keyword(rest: str, chat_id: str) -> CommandResult:
    keyword = rest.strip()
    if not keyword:
        return CommandResult("用法：/remove_keyword <关键词>", ok=False)
    return create_pending_change("remove_keyword", {"keyword": keyword}, f"移除关键词：{keyword}", chat_id)


def pending_add_query(rest: str, chat_id: str) -> CommandResult:
    parts = split_pipe(rest)
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return CommandResult("用法：/add_query <名称> | <查询语句>", ok=False)
    payload = {"name": parts[0], "query": "|".join(parts[1:]).strip()}
    return create_pending_change("add_query", payload, f"新增新闻查询：{payload['name']}", chat_id)


def pending_remove_query(rest: str, chat_id: str) -> CommandResult:
    name = rest.strip()
    if not name:
        return CommandResult("用法：/remove_query <名称>", ok=False)
    return create_pending_change("remove_query", {"name": name}, f"移除新闻查询：{name}", chat_id)


def pending_add_ticker(rest: str, chat_id: str) -> CommandResult:
    parts = split_pipe(rest)
    if len(parts) != 6 or not parts[0]:
        return CommandResult(
            "用法：/add_ticker <股票代码> | <名称> | <市场> | <行业> | <主题逗号分隔> | <关键词逗号分隔>",
            ok=False,
        )
    payload = {
        "symbol": parts[0].strip(),
        "name": parts[1].strip(),
        "exchange": parts[2].strip(),
        "industry": parts[3].strip(),
        "theme": ";".join(split_multi(parts[4])),
        "aliases": "",
        "keywords": ";".join(split_multi(parts[5])),
    }
    return create_pending_change("add_ticker", payload, f"新增股票池标的：{payload['symbol']} {payload['name']}", chat_id)


def pending_remove_ticker(rest: str, chat_id: str) -> CommandResult:
    symbol = rest.strip()
    if not symbol:
        return CommandResult("用法：/remove_ticker <股票代码>", ok=False)
    return create_pending_change("remove_ticker", {"symbol": symbol}, f"移除股票池标的：{symbol}", chat_id)


def pending_set_threshold(rest: str, chat_id: str) -> CommandResult:
    parts = split_pipe(rest)
    if len(parts) != 3:
        return CommandResult("用法：/set_threshold <股票代码> | above或below | <提醒阈值>", ok=False)
    direction = parts[1].casefold()
    if direction not in {"above", "below"}:
        return CommandResult("方向只能是 above 或 below。", ok=False)
    try:
        value = float(parts[2])
    except ValueError:
        return CommandResult("提醒阈值必须是数字。", ok=False)
    payload = {"symbol": parts[0].strip(), "direction": direction, "value": value}
    return create_pending_change(
        "set_threshold",
        payload,
        f"设置提醒阈值：{payload['symbol']} {direction} {value}",
        chat_id,
    )


def pending_remove_threshold(rest: str, chat_id: str) -> CommandResult:
    parts = split_pipe(rest)
    if len(parts) != 2:
        return CommandResult("用法：/remove_threshold <股票代码> | above或below", ok=False)
    direction = parts[1].casefold()
    if direction not in {"above", "below"}:
        return CommandResult("方向只能是 above 或 below。", ok=False)
    payload = {"symbol": parts[0].strip(), "direction": direction}
    return create_pending_change("remove_threshold", payload, f"移除提醒阈值：{payload['symbol']} {direction}", chat_id)


def pending_pause(rest: str, chat_id: str) -> CommandResult:
    seconds = parse_duration(rest)
    if seconds is None:
        return CommandResult("用法：/pause <时长，例如 2h、30m、1d>", ok=False)
    return create_pending_change("pause", {"seconds": seconds}, f"暂停通知 {rest.strip()}", chat_id)


def pending_resume(chat_id: str) -> CommandResult:
    return create_pending_change("resume", {}, "恢复通知", chat_id)


def apply_config_list_change(config_key: str, action: str, value: str) -> str:
    config = load_config()
    items = config.get(config_key, [])
    if not isinstance(items, list):
        items = []
    if action == "add":
        if value not in items:
            items.append(value)
    else:
        items = [item for item in items if str(item) != value]
    config[config_key] = items
    save_config_with_backup(config)
    return f"已更新 config.json：{config_key}"


def apply_query_change(change: dict[str, Any], remove: bool = False) -> str:
    payload = change["payload"]
    config = load_config()
    queries = config.get("global_news_queries", [])
    if not isinstance(queries, list):
        queries = []

    if remove:
        queries = [
            item
            for item in queries
            if not (isinstance(item, dict) and str(item.get("name")) == payload["name"])
        ]
    else:
        queries = [
            item
            for item in queries
            if not (isinstance(item, dict) and str(item.get("name")) == payload["name"])
        ]
        queries.append(
            {
                "name": payload["name"],
                "query": payload["query"],
                "timespan": "24h",
                "max_records": 20,
            }
        )
    config["global_news_queries"] = queries
    save_config_with_backup(config)
    return "已更新 config.json：global_news_queries"


def apply_ticker_change(change: dict[str, Any], remove: bool = False) -> str:
    payload = change["payload"]
    rows, fieldnames = read_universe_rows()
    symbol = str(payload["symbol"]).strip()
    rows = [row for row in rows if str(row.get("symbol", "")).strip() != symbol]
    if not remove:
        rows.append({key: str(payload.get(key, "")) for key in ["symbol", "name", "exchange", "industry", "theme", "aliases", "keywords"]})
    write_universe_rows(rows, fieldnames)

    config = load_config()
    watchlist = config.get("watchlist", [])
    if isinstance(watchlist, list):
        watchlist = [item for item in watchlist if not (isinstance(item, dict) and str(item.get("symbol", "")) == symbol)]
        if not remove:
            watchlist.append({"symbol": symbol, "name": payload.get("name", ""), "aliases": []})
        config["watchlist"] = watchlist
        save_config_with_backup(config)
        return "已更新 universe.csv 和 config.json：watchlist"
    return "已更新 universe.csv"


def apply_threshold_change(change: dict[str, Any], remove: bool = False) -> str:
    payload = change["payload"]
    config = load_config()
    thresholds = config.get("price_thresholds", {})
    if not isinstance(thresholds, dict):
        thresholds = {}
    symbol = payload["symbol"]
    rule = thresholds.get(symbol, {})
    if not isinstance(rule, dict):
        rule = {}
    if remove:
        rule.pop(payload["direction"], None)
    else:
        rule[payload["direction"]] = payload["value"]
    if rule:
        thresholds[symbol] = rule
    else:
        thresholds.pop(symbol, None)
    config["price_thresholds"] = thresholds
    save_config_with_backup(config)
    return "已更新 config.json：price_thresholds"


def apply_pause_change(change: dict[str, Any]) -> str:
    state = load_state()
    controller_state = state.setdefault("telegram_controller", {})
    paused_until = pause_until_from_seconds(int(change["payload"]["seconds"]))
    controller_state["paused_until"] = paused_until
    save_state(state)
    return f"已暂停通知至 {paused_until}"


def apply_resume_change() -> str:
    state = load_state()
    controller_state = state.setdefault("telegram_controller", {})
    controller_state["paused_until"] = ""
    save_state(state)
    return "已恢复通知。"


def apply_change(change: dict[str, Any]) -> str:
    action = change.get("action")
    if action == "add_keyword":
        return apply_config_list_change("keywords", "add", change["payload"]["keyword"])
    if action == "remove_keyword":
        return apply_config_list_change("keywords", "remove", change["payload"]["keyword"])
    if action == "add_query":
        return apply_query_change(change, remove=False)
    if action == "remove_query":
        return apply_query_change(change, remove=True)
    if action == "add_ticker":
        return apply_ticker_change(change, remove=False)
    if action == "remove_ticker":
        return apply_ticker_change(change, remove=True)
    if action == "set_threshold":
        return apply_threshold_change(change, remove=False)
    if action == "remove_threshold":
        return apply_threshold_change(change, remove=True)
    if action == "pause":
        return apply_pause_change(change)
    if action == "resume":
        return apply_resume_change()
    raise ValueError(f"未知修改动作：{action}")


def handle_confirm(rest: str) -> CommandResult:
    change_id = rest.strip()
    if not change_id:
        return CommandResult("用法：/confirm <change_id>", ok=False)
    data = load_pending_changes()
    change = data.get("changes", {}).get(change_id)
    if not change:
        return CommandResult("找不到该 change_id。", ok=False)
    if change.get("status") != "pending":
        return CommandResult(f"该修改不是 pending 状态：{change.get('status')}", ok=False)

    result = apply_change(change)
    change["status"] = "applied"
    change["applied_at"] = utc_now_iso()
    save_pending_changes(data)
    return CommandResult(f"确认完成。\nchange_id: {change_id}\n{result}")


def handle_cancel(rest: str) -> CommandResult:
    change_id = rest.strip()
    if not change_id:
        return CommandResult("用法：/cancel <change_id>", ok=False)
    data = load_pending_changes()
    change = data.get("changes", {}).get(change_id)
    if not change:
        return CommandResult("找不到该 change_id。", ok=False)
    if change.get("status") != "pending":
        return CommandResult(f"该修改不是 pending 状态：{change.get('status')}", ok=False)
    change["status"] = "cancelled"
    change["cancelled_at"] = utc_now_iso()
    save_pending_changes(data)
    return CommandResult(f"已取消修改：{change_id}")


def handle_scan_now() -> CommandResult:
    paused, paused_until = is_paused()
    if paused:
        return CommandResult(f"当前处于暂停状态，暂停至 {paused_until}。", ok=False)

    outputs: list[str] = []
    script_env = os.environ.copy()
    script_env.setdefault("PYTHONUTF8", "1")
    script_env.setdefault("PYTHONIOENCODING", "utf-8")
    for script in FIXED_SCAN_SCRIPTS:
        label = FIXED_SCAN_LABELS.get(script, "固定扫描")
        script_path = ROOT_DIR / script
        if not script_path.exists():
            outputs.append(f"{label}：脚本不存在，已跳过。")
            continue
        completed = subprocess.run(
            [sys.executable, str(script_path)],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=script_env,
            timeout=120,
            check=False,
        )
        raw_output = (completed.stdout + "\n" + completed.stderr).strip()
        if completed.returncode == 0:
            outputs.append(f"{label}：成功。")
            continue
        hint = "外部数据源请求超时或本地脚本异常，请查看日志文件。"
        if "message is too long" in raw_output:
            hint = "Telegram 消息过长，已由压缩输出逻辑处理；如仍失败请查看日志文件。"
        elif "UnicodeDecodeError" in raw_output:
            hint = "本地文件编码读取失败，请检查配置文件或股票池文件编码。"
        elif "ReadTimeout" in raw_output or "Timeout" in raw_output:
            hint = "外部数据源请求超时，本地扫描器稍后可重试。"
        outputs.append(f"{label}：失败，退出码 {completed.returncode}。{hint}")
    return CommandResult("手动扫描已执行固定脚本：\n" + "\n\n".join(outputs))


def parse_event_id(rest: str, usage: str) -> tuple[int | None, CommandResult | None]:
    value = rest.strip()
    if not value.isdigit():
        return None, CommandResult(usage, ok=False)
    return int(value), None


def handle_analyze_latest() -> CommandResult:
    ok, payload, error = run_analysis_agent(event_id=None)
    if not ok or payload is None:
        return CommandResult("分析失败：本地分析 Agent 未能生成结果，请查看日志文件。", ok=False)
    return CommandResult(compact_payload_for_telegram(payload))


def handle_reanalyze(rest: str) -> CommandResult:
    event_id, error = parse_event_id(rest, "用法：/reanalyze <event_id>")
    if error:
        return error
    ok, payload, run_error = run_analysis_agent(event_id=event_id)
    if not ok or payload is None:
        return CommandResult("重新分析失败：本地分析 Agent 未能生成结果，请查看日志文件。", ok=False)
    return CommandResult(compact_payload_for_telegram(payload))


def update_event_action(event_id: int, status: str) -> CommandResult:
    data = load_latest_alerts()
    found = False
    for alert in data.get("alerts", []):
        if not isinstance(alert, dict):
            continue
        try:
            alert_event_id = int(alert.get("event_id") or -1)
        except (TypeError, ValueError):
            alert_event_id = -1
        if alert_event_id == event_id:
            alert["status"] = status
            alert["updated_at"] = utc_now_iso()
            found = True
    if not found:
        data.setdefault("alerts", []).insert(
            0,
            {
                "event_id": event_id,
                "priority": "manual",
                "title": "",
                "source_module": "telegram",
                "status": status,
                "queued_at": utc_now_iso(),
            },
        )
    save_latest_alerts(data)

    state = load_state()
    actions = state.setdefault("agent_event_actions", {})
    key = "watched_event_ids" if status == "watched" else "ignored_event_ids"
    ids = [int(item) for item in actions.get(key, []) if str(item).isdigit()]
    if event_id not in ids:
        ids.append(event_id)
    actions[key] = ids[-200:]
    save_state(state)
    status_label = "关注" if status == "watched" else "忽略"
    return CommandResult(f"事件 {event_id} 已标记为{status_label}。")


def handle_watch(rest: str) -> CommandResult:
    event_id, error = parse_event_id(rest, "用法：/watch <event_id>")
    if error:
        return error
    return update_event_action(int(event_id), "watched")


def handle_ignore(rest: str) -> CommandResult:
    event_id, error = parse_event_id(rest, "用法：/ignore <event_id>")
    if error:
        return error
    return update_event_action(int(event_id), "ignored")


def classify_natural_language(text: str) -> str:
    value = normalize_natural_text(text)
    if not value:
        return "unknown"
    if contains_any(value, ("帮助", "怎么用", "使用说明", "支持什么", "命令列表")):
        return "help"
    if contains_any(value, ("状态", "运行情况", "系统情况", "是否正常")):
        return "status"
    if contains_any(value, ("扫描", "采集", "刷新", "更新新闻", "拉取新闻", "跑一下")):
        return "scan"
    if contains_any(value, ("今日摘要", "今天摘要", "日报", "今日总结", "今天总结")):
        return "digest_today"
    if contains_any(value, ("分析", "形势", "研判", "怎么看", "市场情况", "板块情况")) and contains_any(
        value, ("最新", "新闻", "公告", "事件", "当前", "今天", "今日", "市场", "板块")
    ):
        return "analyze_latest"
    if contains_any(value, ("推荐", "可关注", "值得关注", "机会", "标的")) and contains_any(
        value, ("股票", "基金", "行业", "板块", "新闻", "人工智能", "算力", "ai")
    ):
        return "analyze_latest"
    if contains_any(value, ("最近事件", "最新事件", "最新消息", "最近消息", "最新新闻", "有什么消息")):
        return "latest"
    if contains_any(value, ("提醒阈值", "阈值")):
        return "thresholds"
    if contains_any(value, ("股票池", "观察股票", "自选股", "关注股票")):
        return "watchlist"
    if contains_any(value, ("查询词", "新闻查询")):
        return "queries"
    if contains_any(value, ("关键词", "关键字")):
        if contains_any(value, ("添加", "新增", "加入", "增加")):
            return "add_keyword"
        if contains_any(value, ("删除", "移除", "去掉", "取消")):
            return "remove_keyword"
        return "keywords"
    if contains_any(value, ("暂停", "静默")):
        return "pause"
    if contains_any(value, ("恢复", "继续提醒", "取消暂停")):
        return "resume"
    return "unknown"


def extract_natural_keyword(text: str, remove: bool = False) -> str:
    prefixes = (
        ("删除关键词", "移除关键词", "去掉关键词", "取消关键词", "删除关键字", "移除关键字")
        if remove
        else ("添加关键词", "新增关键词", "加入关键词", "增加关键词", "添加关键字", "新增关键字")
    )
    keyword = extract_keyword_after(text, prefixes)
    if keyword:
        return keyword
    match = re.search(r"(?:关键词|关键字)[是为:]?\s*([\u4e00-\u9fffA-Za-z0-9_\- ]{2,40})", text)
    return match.group(1).strip() if match else ""


def extract_natural_duration(text: str) -> str:
    match = re.search(r"(\d+)\s*(分钟|分|小时|时|天|日|m|h|d)", text, flags=re.IGNORECASE)
    if not match:
        return ""
    amount, unit = match.group(1), match.group(2).casefold()
    if unit in {"分钟", "分", "m"}:
        return f"{amount}m"
    if unit in {"小时", "时", "h"}:
        return f"{amount}h"
    return f"{amount}d"


def handle_natural_language(text: str, chat_id: int | str) -> CommandResult:
    intent = classify_natural_language(text)
    chat_id_text = str(chat_id)

    if intent == "help":
        return with_natural_prefix(handle_help(), "查看帮助")
    if intent == "status":
        return with_natural_prefix(handle_status(), "查看系统状态")
    if intent == "scan":
        return with_natural_prefix(handle_scan_now(), "扫描最新新闻和公告")
    if intent == "digest_today":
        return with_natural_prefix(handle_digest("today"), "查看今日摘要")
    if intent == "analyze_latest":
        return with_natural_prefix(handle_analyze_latest(), "分析最新已采集事件")
    if intent == "latest":
        return with_natural_prefix(handle_latest(), "查看最近事件")
    if intent == "thresholds":
        return with_natural_prefix(handle_thresholds(), "查看提醒阈值")
    if intent == "watchlist":
        return with_natural_prefix(handle_watchlist(), "查看股票池")
    if intent == "queries":
        return with_natural_prefix(handle_queries(), "查看新闻查询词")
    if intent == "keywords":
        return with_natural_prefix(handle_keywords(), "查看关键词")
    if intent == "add_keyword":
        keyword = extract_natural_keyword(text)
        if not keyword:
            return CommandResult("没有识别到要添加的关键词。例：添加关键词 国产算力", ok=False)
        return with_natural_prefix(pending_add_keyword(keyword, chat_id_text), "添加关键词")
    if intent == "remove_keyword":
        keyword = extract_natural_keyword(text, remove=True)
        if not keyword:
            return CommandResult("没有识别到要删除的关键词。例：删除关键词 国产算力", ok=False)
        return with_natural_prefix(pending_remove_keyword(keyword, chat_id_text), "删除关键词")
    if intent == "pause":
        duration = extract_natural_duration(text)
        if not duration:
            return CommandResult("没有识别到暂停时长。例：暂停 2 小时", ok=False)
        return with_natural_prefix(pending_pause(duration, chat_id_text), "暂停通知")
    if intent == "resume":
        return with_natural_prefix(pending_resume(chat_id_text), "恢复通知")

    return CommandResult("我没有把这句话匹配到安全白名单动作。\n\n" + NATURAL_LANGUAGE_EXAMPLES, ok=False)


def handle_command(text: str, chat_id: int | str) -> CommandResult:
    command, rest = split_args(text)
    chat_id_text = str(chat_id)

    if command in {"/start", "/help"}:
        return handle_help()
    if command == "/status":
        return handle_status()
    if command == "/latest":
        return handle_latest()
    if command == "/digest":
        return handle_digest(rest)
    if command == "/scan_now":
        return handle_scan_now()
    if command == "/analyze_latest":
        return handle_analyze_latest()
    if command == "/reanalyze":
        return handle_reanalyze(rest)
    if command == "/watch":
        return handle_watch(rest)
    if command == "/ignore":
        return handle_ignore(rest)
    if command == "/keywords":
        return handle_keywords()
    if command == "/queries":
        return handle_queries()
    if command == "/watchlist":
        return handle_watchlist()
    if command == "/thresholds":
        return handle_thresholds()
    if command == "/add_keyword":
        return pending_add_keyword(rest, chat_id_text)
    if command == "/remove_keyword":
        return pending_remove_keyword(rest, chat_id_text)
    if command == "/add_query":
        return pending_add_query(rest, chat_id_text)
    if command == "/remove_query":
        return pending_remove_query(rest, chat_id_text)
    if command == "/add_ticker":
        return pending_add_ticker(rest, chat_id_text)
    if command == "/remove_ticker":
        return pending_remove_ticker(rest, chat_id_text)
    if command == "/set_threshold":
        return pending_set_threshold(rest, chat_id_text)
    if command == "/remove_threshold":
        return pending_remove_threshold(rest, chat_id_text)
    if command == "/pause":
        return pending_pause(rest, chat_id_text)
    if command == "/resume":
        return pending_resume(chat_id_text)
    if command == "/confirm":
        return handle_confirm(rest)
    if command == "/cancel":
        return handle_cancel(rest)
    return CommandResult("未知命令。发送 /help 查看支持列表。", ok=False)
