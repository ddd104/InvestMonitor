from __future__ import annotations

import logging
import os
from typing import Any

import requests
from dotenv import load_dotenv

import db
from common import CONFIG_PATH, DISCLAIMER, HTTP_HEADERS, ROOT_DIR, load_config, setup_logging


LOGGER = logging.getLogger("macro_watch")


def fred_placeholder(config: dict[str, Any], timeout: int) -> list[dict[str, Any]]:
    fred_config = config.get("fred", {})
    if not isinstance(fred_config, dict) or not fred_config.get("enabled", False):
        return []
    if not os.getenv("FRED_API_KEY", "").strip():
        LOGGER.warning("FRED 预留接口已启用，但 .env 未配置 FRED_API_KEY。")
        return []
    LOGGER.info("FRED API 预留接口已就绪；当前版本不自动生成宏观事件。")
    return []


def world_bank_placeholder(config: dict[str, Any], timeout: int) -> list[dict[str, Any]]:
    wb_config = config.get("world_bank", {})
    if isinstance(wb_config, dict) and wb_config.get("enabled", False):
        LOGGER.info("World Bank API 预留接口已就绪；当前版本不自动生成宏观事件。")
    return []


def eia_placeholder(config: dict[str, Any], timeout: int) -> list[dict[str, Any]]:
    eia_config = config.get("eia", {})
    if not isinstance(eia_config, dict) or not eia_config.get("enabled", False):
        return []
    if not os.getenv("EIA_API_KEY", "").strip():
        LOGGER.warning("EIA 预留接口已启用，但 .env 未配置 EIA_API_KEY。")
        return []
    LOGGER.info("EIA API 预留接口已就绪；当前版本不自动生成宏观事件。")
    return []


def main() -> int:
    setup_logging("macro_watch")
    load_dotenv(ROOT_DIR / ".env")
    LOGGER.info("宏观变量监控开始运行。%s", DISCLAIMER)

    if not CONFIG_PATH.exists():
        LOGGER.error("未找到 config.json。")
        return 2

    config = load_config()
    timeout = int(config.get("request_timeout_seconds", 15))
    macro_config = config.get("macro_watch", {})
    if not isinstance(macro_config, dict):
        LOGGER.warning("config.json 中 macro_watch 应为对象。")
        return 0

    variables = macro_config.get("variables", [])
    if variables:
        LOGGER.info("已配置宏观变量：%s", ", ".join(str(item) for item in variables))

    conn = db.connect()
    db.init_db(conn)
    fred_placeholder(macro_config, timeout)
    world_bank_placeholder(macro_config, timeout)
    eia_placeholder(macro_config, timeout)
    conn.close()

    LOGGER.info("宏观变量监控结束。初版仅完成结构、配置和 API 预留。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
