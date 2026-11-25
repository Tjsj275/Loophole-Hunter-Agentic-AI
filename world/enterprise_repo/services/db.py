"""Voltaro's database helpers (enterprise code: part of the company, not of our app)."""

import sqlite3
from pathlib import Path

SCHEMA_FILE = Path(__file__).with_name("schema.sql")


def connect(path: str | Path) -> sqlite3.Connection:
    """Open the database with rows as dict-like objects and foreign keys enforced."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")  # SQLite ignores REFERENCES unless this is on
    return conn


def create_schema(conn: sqlite3.Connection) -> None:
    """Create every table and index in an empty database."""
    conn.executescript(SCHEMA_FILE.read_text(encoding="utf-8"))
    