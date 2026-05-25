from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import db
from agent_flow import compact_payload_for_telegram
from analysis_agent import run_analysis
from command_handlers import classify_natural_language
from common import DISCLAIMER, json_dumps, utc_now_iso
from notify import filter_payload_by_priority
from schemas import assert_valid_agent_output, validate_agent_output


class AgentOutputSchemaTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db_path = self.root / "monitor.db"
        self.universe_path = self.root / "universe.csv"
        self.theme_map_path = self.root / "theme_map.json"
        self.source_rank_path = self.root / "source_rank.json"

        self.universe_path.write_text(
            "\n".join(
                [
                    "symbol,name,exchange,industry,theme,aliases,keywords",
                    "300750,宁德时代,SZSE,Battery Materials,commodities;energy,宁德时代,锂;电池;新能源",
                    "600519,贵州茅台,SSE,Consumer Staples,macro_inflation,茅台,消费;白酒",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        self.theme_map_path.write_text(
            json.dumps(
                {
                    "events": {
                        "commodity_move": {
                            "industries": ["Battery Materials"],
                            "themes": ["commodities"],
                            "risk": "大宗商品价格波动需要核对库存和需求数据",
                        }
                    },
                    "themes": {
                        "commodities": {
                            "keywords": ["锂"],
                            "industries": ["Battery Materials"],
                            "risk": "锂价波动会影响材料链预期",
                        }
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.source_rank_path.write_text(
            json.dumps(
                {
                    "default_rank": 55,
                    "official_domains": ["cninfo.com.cn", "sse.com.cn", "szse.cn"],
                    "trusted_domains": {"reuters.com": 90, "example.com": 60},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        conn = db.connect(self.db_path)
        db.init_db(conn)
        self.conn = conn

    def tearDown(self) -> None:
        self.conn.close()
        self.temp.cleanup()

    def _insert_event(self, url: str, source: str, article_count: int = 1) -> int:
        now = utc_now_iso()
        cursor = self.conn.execute(
            """
            INSERT INTO articles (
                url, title, title_hash, source, published_at, query, summary,
                article_type, raw_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                url,
                "锂电材料价格波动影响电池产业链",
                "hash-" + source,
                source,
                now,
                "test",
                "锂价波动，电池产业链关注度上升。",
                "news",
                "{}",
                now,
            ),
        )
        article_id = int(cursor.lastrowid)
        event_cursor = self.conn.execute(
            """
            INSERT INTO events (
                event_hash, event_type, title, summary, published_at, source, source_urls,
                related_industries, related_tickers, trigger_reason, risks,
                analysis_conclusion, score, priority, article_ids, article_count,
                first_seen_at, last_seen_at, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "event-" + source,
                "commodity_move",
                "锂电材料价格波动影响电池产业链",
                "锂价波动，电池产业链关注度上升。",
                now,
                source,
                json_dumps([url]),
                json_dumps(["Battery Materials"]),
                json_dumps([]),
                "命中大宗商品和电池材料关键词",
                "价格波动需要人工核查。",
                "仅作信息跟踪。",
                88,
                "high",
                json_dumps([article_id]),
                article_count,
                now,
                now,
                "open",
            ),
        )
        self.conn.commit()
        return int(event_cursor.lastrowid)

    def test_analysis_output_is_valid_and_uses_universe_symbols(self) -> None:
        self._insert_event("https://cninfo.com.cn/new/disclosure", "巨潮资讯")

        payload = run_analysis(
            db_path=self.db_path,
            universe_path=self.universe_path,
            theme_map_path=self.theme_map_path,
            source_rank_path=self.source_rank_path,
            hours=999999,
        )

        assert_valid_agent_output(payload, {"300750", "600519"})
        symbols = {item["symbol"] for item in payload["market_research"]["stocks"]}
        self.assertEqual(symbols, {"300750"})
        self.assertEqual(payload["market_research"]["stocks"][0]["priority"], "high")
        self.assertEqual(payload["disclaimer"], "仅信息提醒，不是买卖建议，不自动交易。")

    def test_unverified_single_source_cannot_be_high_priority(self) -> None:
        self._insert_event("https://example.com/one-source", "Example News")

        payload = run_analysis(
            db_path=self.db_path,
            universe_path=self.universe_path,
            theme_map_path=self.theme_map_path,
            source_rank_path=self.source_rank_path,
            hours=999999,
        )

        stock = payload["market_research"]["stocks"][0]
        self.assertEqual(stock["priority"], "medium")
        self.assertEqual(stock["confidence"], "low")
        self.assertFalse(validate_agent_output(payload, {"300750", "600519"}))

    def test_schema_rejects_stock_not_in_universe(self) -> None:
        payload = run_analysis(
            db_path=self.db_path,
            universe_path=self.universe_path,
            theme_map_path=self.theme_map_path,
            source_rank_path=self.source_rank_path,
            hours=999999,
        )
        payload["market_research"]["stocks"].append(
            {
                "symbol": "000000",
                "name": "不存在",
                "exchange": "SZSE",
                "industry": "Battery Materials",
                "priority": "medium",
                "recommendation_level": "watch_medium",
                "confidence": "low",
                "match_reason": "测试伪造股票。",
                "matched_event_ids": [],
                "evidence_links": [{"url": "sqlite://events/1", "source": "local_sqlite"}],
                "risks": ["测试风险。"],
                "manual_checks": ["人工核查。"],
                "verification": {"has_official_announcement": False, "has_multi_source": False},
            }
        )

        errors = validate_agent_output(payload, {"300750", "600519"})
        self.assertTrue(any("not present in universe.csv" in error for error in errors))

    def test_notify_filters_low_priority_results(self) -> None:
        self._insert_event("https://example.com/one-source", "Example News")
        payload = run_analysis(
            db_path=self.db_path,
            universe_path=self.universe_path,
            theme_map_path=self.theme_map_path,
            source_rank_path=self.source_rank_path,
            hours=999999,
        )
        payload["market_research"]["industries"][0]["priority"] = "low"
        payload["market_research"]["stocks"][0]["priority"] = "low"
        for item in payload["risk_review"]["risk_stocks"]:
            item["priority"] = "low"

        filtered = filter_payload_by_priority(payload)

        self.assertEqual(filtered["market_research"]["industries"], [])
        self.assertEqual(filtered["market_research"]["stocks"], [])
        self.assertEqual(filtered["risk_review"]["risk_stocks"], [])

    def test_agent_flow_compacts_telegram_payload_under_limit(self) -> None:
        payload = {
            "schema_version": "2.0",
            "generated_at": utc_now_iso(),
            "disclaimer": DISCLAIMER,
            "analyzed_event_ids": list(range(50)),
            "market_research": {
                "summary": "summary " * 500,
                "industries": [
                    {
                        "industry": "AI",
                        "priority": "medium",
                        "confidence": "low",
                        "reason": "reason " * 200,
                        "risks": ["risk " * 100 for _ in range(5)],
                        "manual_checks": ["check " * 100 for _ in range(5)],
                        "evidence_sources": [
                            {"source": "source", "url": "https://example.com/" + "x" * 500, "is_official": False}
                            for _ in range(5)
                        ],
                    }
                    for _ in range(8)
                ],
                "stocks": [
                    {
                        "symbol": f"00000{index}",
                        "name": "Test",
                        "priority": "medium",
                        "confidence": "low",
                        "match_reason": "match " * 200,
                        "risks": ["risk " * 100 for _ in range(5)],
                        "manual_checks": ["check " * 100 for _ in range(5)],
                        "evidence_sources": [
                            {"source": "source", "url": "https://example.com/" + "x" * 500, "is_official": False}
                            for _ in range(5)
                        ],
                    }
                    for index in range(20)
                ],
            },
            "risk_review": {"passed": True, "checks": {}, "issues": ["issue " * 100 for _ in range(5)]},
            "llm_analysis": {"enabled": True, "model": "test-model", "status": "used", "error": ""},
        }

        text = compact_payload_for_telegram(payload)
        compact = json.loads(text)

        self.assertLessEqual(len(text), 3600)
        self.assertEqual(compact["免责声明"], DISCLAIMER)
        self.assertIn("市场研究", compact)
        self.assertIn("股票", compact["市场研究"])

    def test_chinese_natural_language_is_classified(self) -> None:
        self.assertEqual(classify_natural_language("根据最新的新闻，分析当前形势"), "analyze_latest")
        self.assertEqual(classify_natural_language("扫描最新新闻和公告"), "scan")
        self.assertEqual(classify_natural_language("查看最近事件"), "latest")
        self.assertEqual(classify_natural_language("添加关键词 国产算力"), "add_keyword")
        self.assertEqual(classify_natural_language("根据最新新闻推荐AI板块可关注股票"), "analyze_latest")


if __name__ == "__main__":
    unittest.main()
