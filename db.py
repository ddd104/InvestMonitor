from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from common import DB_PATH, hash_text, json_dumps, json_loads, utc_now_iso


def connect(db_path: Path = DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS articles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            title_hash TEXT NOT NULL,
            source TEXT,
            published_at TEXT,
            query TEXT,
            summary TEXT,
            article_type TEXT DEFAULT 'news',
            raw_json TEXT,
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_articles_title_hash ON articles(title_hash);
        CREATE INDEX IF NOT EXISTS idx_articles_published_at ON articles(published_at);

        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_hash TEXT UNIQUE NOT NULL,
            event_type TEXT NOT NULL,
            title TEXT NOT NULL,
            summary TEXT,
            published_at TEXT,
            source TEXT,
            source_urls TEXT,
            related_industries TEXT,
            related_tickers TEXT,
            trigger_reason TEXT,
            risks TEXT,
            analysis_conclusion TEXT,
            score REAL DEFAULT 0,
            priority TEXT DEFAULT 'low',
            article_ids TEXT,
            article_count INTEGER DEFAULT 1,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            status TEXT DEFAULT 'open'
        );

        CREATE INDEX IF NOT EXISTS idx_events_priority ON events(priority);
        CREATE INDEX IF NOT EXISTS idx_events_last_seen ON events(last_seen_at);

        CREATE TABLE IF NOT EXISTS tickers (
            symbol TEXT PRIMARY KEY,
            name TEXT,
            exchange TEXT,
            industry TEXT,
            theme TEXT,
            aliases TEXT,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER,
            priority TEXT,
            channel TEXT,
            status TEXT,
            sent_at TEXT NOT NULL,
            message TEXT,
            FOREIGN KEY(event_id) REFERENCES events(id)
        );

        CREATE INDEX IF NOT EXISTS idx_alerts_event_priority ON alerts(event_id, priority, channel);

        CREATE TABLE IF NOT EXISTS daily_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_type TEXT NOT NULL,
            report_date TEXT NOT NULL,
            path TEXT NOT NULL,
            created_at TEXT NOT NULL,
            summary TEXT
        );
        """
    )
    ensure_column(conn, "events", "published_at", "TEXT")
    ensure_column(conn, "events", "source", "TEXT")
    ensure_column(conn, "events", "analysis_conclusion", "TEXT")
    conn.commit()


def ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def upsert_article(conn: sqlite3.Connection, article: dict[str, Any]) -> tuple[int, bool]:
    title = str(article.get("title") or "无标题").strip()
    title_hash = hash_text(title)
    url = str(article.get("url") or f"urn:title:{title_hash}").strip()

    existing = conn.execute("SELECT id FROM articles WHERE url = ?", (url,)).fetchone()
    if existing:
        return int(existing["id"]), False

    existing_title = conn.execute(
        "SELECT id FROM articles WHERE title_hash = ? AND article_type = ?",
        (title_hash, article.get("article_type", "news")),
    ).fetchone()
    if existing_title:
        return int(existing_title["id"]), False

    cursor = conn.execute(
        """
        INSERT INTO articles (
            url, title, title_hash, source, published_at, query, summary,
            article_type, raw_json, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            url,
            title,
            title_hash,
            article.get("source"),
            article.get("published_at"),
            article.get("query"),
            article.get("summary"),
            article.get("article_type", "news"),
            json_dumps(article.get("raw", {})),
            utc_now_iso(),
        ),
    )
    conn.commit()
    return int(cursor.lastrowid), True


def get_article(conn: sqlite3.Connection, article_id: int) -> dict[str, Any] | None:
    return row_to_dict(conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone())


def upsert_event(conn: sqlite3.Connection, event: dict[str, Any], article_id: int) -> tuple[int, bool, dict[str, Any]]:
    now = utc_now_iso()
    existing = conn.execute("SELECT * FROM events WHERE event_hash = ?", (event["event_hash"],)).fetchone()

    source_urls = list(dict.fromkeys(event.get("source_urls", [])))
    article_ids = [article_id]

    if existing:
        old = row_to_dict(existing) or {}
        source_urls = list(dict.fromkeys(json_loads(old.get("source_urls"), []) + source_urls))
        related_industries = list(
            dict.fromkeys(json_loads(old.get("related_industries"), []) + event.get("related_industries", []))
        )
        old_tickers = json_loads(old.get("related_tickers"), [])
        merged_tickers: dict[str, dict[str, Any]] = {}
        for ticker in old_tickers + event.get("related_tickers", []):
            symbol = str(ticker.get("symbol", ""))
            if symbol and symbol not in merged_tickers:
                merged_tickers[symbol] = ticker
        old_article_ids = json_loads(old.get("article_ids"), [])
        article_ids = list(dict.fromkeys(old_article_ids + [article_id]))
        article_count = len(article_ids)
        old_score = float(old.get("score") or 0)
        new_score = float(event.get("score") or 0)
        score = max(old_score, new_score)
        priority = event.get("priority") if new_score >= old_score else old.get("priority")

        conn.execute(
            """
            UPDATE events
            SET summary = ?, published_at = COALESCE(published_at, ?), source = COALESCE(source, ?),
                source_urls = ?, related_industries = ?, related_tickers = ?,
                trigger_reason = ?, risks = ?, analysis_conclusion = ?, score = ?, priority = ?, article_ids = ?,
                article_count = ?, last_seen_at = ?
            WHERE id = ?
            """,
            (
                event.get("summary"),
                event.get("published_at"),
                event.get("source"),
                json_dumps(source_urls),
                json_dumps(related_industries),
                json_dumps(list(merged_tickers.values())),
                event.get("trigger_reason"),
                event.get("risks"),
                event.get("analysis_conclusion"),
                score,
                priority,
                json_dumps(article_ids),
                article_count,
                now,
                old["id"],
            ),
        )
        conn.commit()
        updated = row_to_dict(conn.execute("SELECT * FROM events WHERE id = ?", (old["id"],)).fetchone()) or {}
        return int(old["id"]), False, updated

    cursor = conn.execute(
        """
        INSERT INTO events (
            event_hash, event_type, title, summary, published_at, source, source_urls, related_industries,
            related_tickers, trigger_reason, risks, analysis_conclusion, score, priority, article_ids,
            article_count, first_seen_at, last_seen_at, status
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event["event_hash"],
            event["event_type"],
            event["title"],
            event.get("summary"),
            event.get("published_at"),
            event.get("source"),
            json_dumps(source_urls),
            json_dumps(event.get("related_industries", [])),
            json_dumps(event.get("related_tickers", [])),
            event.get("trigger_reason"),
            event.get("risks"),
            event.get("analysis_conclusion"),
            event.get("score", 0),
            event.get("priority", "low"),
            json_dumps(article_ids),
            1,
            now,
            now,
            "open",
        ),
    )
    conn.commit()
    created = row_to_dict(conn.execute("SELECT * FROM events WHERE id = ?", (cursor.lastrowid,)).fetchone()) or {}
    return int(cursor.lastrowid), True, created


def has_alert(conn: sqlite3.Connection, event_id: int, priority: str, channel: str) -> bool:
    row = conn.execute(
        "SELECT id FROM alerts WHERE event_id = ? AND priority = ? AND channel = ? LIMIT 1",
        (event_id, priority, channel),
    ).fetchone()
    return row is not None


def record_alert(
    conn: sqlite3.Connection,
    event_id: int,
    priority: str,
    channel: str,
    status: str,
    message: str,
) -> None:
    conn.execute(
        """
        INSERT INTO alerts (event_id, priority, channel, status, sent_at, message)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (event_id, priority, channel, status, utc_now_iso(), message),
    )
    conn.commit()


def get_recent_events(conn: sqlite3.Connection, hours: int = 24, priority: str | None = None) -> list[dict[str, Any]]:
    params: list[Any] = [f"-{hours} hours"]
    where = "datetime(last_seen_at) >= datetime('now', ?)"
    if priority:
        where += " AND priority = ?"
        params.append(priority)
    rows = conn.execute(
        f"SELECT * FROM events WHERE {where} ORDER BY score DESC, last_seen_at DESC",
        params,
    ).fetchall()
    return [row_to_dict(row) or {} for row in rows]


def get_unsent_medium_events(conn: sqlite3.Connection, hours: int = 4) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT e.*
        FROM events e
        WHERE e.priority = 'medium'
          AND datetime(e.last_seen_at) >= datetime('now', ?)
          AND NOT EXISTS (
            SELECT 1 FROM alerts a
            WHERE a.event_id = e.id
              AND a.priority = 'medium'
              AND a.channel = 'digest'
          )
        ORDER BY e.score DESC, e.last_seen_at DESC
        """,
        (f"-{hours} hours",),
    ).fetchall()
    return [row_to_dict(row) or {} for row in rows]


def store_daily_report(conn: sqlite3.Connection, report_type: str, report_date: str, path: str, summary: str) -> None:
    conn.execute(
        """
        INSERT INTO daily_reports (report_type, report_date, path, created_at, summary)
        VALUES (?, ?, ?, ?, ?)
        """,
        (report_type, report_date, path, utc_now_iso(), summary),
    )
    conn.commit()


def upsert_tickers(conn: sqlite3.Connection, tickers: list[dict[str, Any]]) -> None:
    now = utc_now_iso()
    for ticker in tickers:
        symbol = str(ticker.get("symbol", "")).strip()
        if not symbol:
            continue
        conn.execute(
            """
            INSERT INTO tickers (symbol, name, exchange, industry, theme, aliases, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                name = excluded.name,
                exchange = excluded.exchange,
                industry = excluded.industry,
                theme = excluded.theme,
                aliases = excluded.aliases,
                updated_at = excluded.updated_at
            """,
            (
                symbol,
                ticker.get("name", ""),
                ticker.get("exchange", ""),
                ticker.get("industry", ""),
                ticker.get("theme", ""),
                json_dumps(ticker.get("aliases", [])),
                now,
            ),
        )
    conn.commit()
