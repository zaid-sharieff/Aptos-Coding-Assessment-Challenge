"""SQLite persistence for rule versions, quotes, and customer activity."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, get_ident


SCHEMA = """
CREATE TABLE IF NOT EXISTS rule_versions (
    version_id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    rules_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS current_rule_version (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    version_id INTEGER NOT NULL REFERENCES rule_versions(version_id)
);

CREATE TABLE IF NOT EXISTS quotes (
    quote_id TEXT PRIMARY KEY,
    customer_id TEXT,
    rule_version_id INTEGER NOT NULL REFERENCES rule_versions(version_id),
    request_json TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS visits (
    visit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    quote_id TEXT NOT NULL UNIQUE REFERENCES quotes(quote_id)
);

CREATE TABLE IF NOT EXISTS redemptions (
    redemption_id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    promotion_id TEXT NOT NULL,
    quote_id TEXT NOT NULL REFERENCES quotes(quote_id),
    idempotency_key TEXT NOT NULL,
    redeemed_at TEXT NOT NULL,
    UNIQUE (quote_id, promotion_id)
);

CREATE TABLE IF NOT EXISTS redemption_requests (
    request_id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    quote_id TEXT NOT NULL UNIQUE REFERENCES quotes(quote_id),
    redeemed_at TEXT NOT NULL,
    response_json TEXT NOT NULL,
    UNIQUE (customer_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS returned_units (
    quote_id TEXT NOT NULL REFERENCES quotes(quote_id),
    line_index INTEGER NOT NULL,
    unit_index INTEGER NOT NULL,
    refund_cents INTEGER NOT NULL CHECK (refund_cents >= 0),
    PRIMARY KEY (quote_id, line_index, unit_index)
);

CREATE TABLE IF NOT EXISTS return_requests (
    request_id INTEGER PRIMARY KEY AUTOINCREMENT,
    quote_id TEXT NOT NULL REFERENCES quotes(quote_id),
    idempotency_key TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (quote_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_visits_customer_time
    ON visits(customer_id, occurred_at);

CREATE INDEX IF NOT EXISTS idx_redemptions_customer_promotion_time
    ON redemptions(customer_id, promotion_id, redeemed_at);
"""


class SQLiteConnectionCache:
    def __init__(self, database_path: str) -> None:
        self._database_path = database_path
        self._connections: dict[int, sqlite3.Connection] = {}
        self._lock = Lock()

    def get(self) -> sqlite3.Connection:
        thread_id = get_ident()
        with self._lock:
            connection = self._connections.get(thread_id)
            if connection is None:
                connection = connect(self._database_path, check_same_thread=False)
                self._connections[thread_id] = connection
            return connection

    def close_all(self) -> None:
        with self._lock:
            connections = tuple(self._connections.values())
            self._connections.clear()
        for connection in connections:
            if connection.in_transaction:
                connection.rollback()
            connection.close()


def connect(
    database_path: str, *, check_same_thread: bool = True
) -> sqlite3.Connection:
    connection = sqlite3.connect(
        database_path,
        timeout=5.0,
        isolation_level=None,
        check_same_thread=check_same_thread,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    connection.execute("PRAGMA synchronous = NORMAL")
    return connection


def initialize_database(database_path: str) -> None:
    if database_path != ":memory:":
        Path(database_path).parent.mkdir(parents=True, exist_ok=True)

    connection = connect(database_path)
    try:
        if database_path != ":memory:":
            connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(SCHEMA)
        connection.execute("BEGIN IMMEDIATE")
        try:
            current = connection.execute(
                "SELECT version_id FROM current_rule_version WHERE singleton = 1"
            ).fetchone()
            if current is None:
                cursor = connection.execute(
                    "INSERT INTO rule_versions(created_at, rules_json) VALUES (?, ?)",
                    (datetime.now(timezone.utc).isoformat(), "[]"),
                )
                connection.execute(
                    "INSERT INTO current_rule_version(singleton, version_id) VALUES (1, ?)",
                    (cursor.lastrowid,),
                )
            connection.commit()
        finally:
            if connection.in_transaction:
                connection.rollback()
    finally:
        connection.close()
