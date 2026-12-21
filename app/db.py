"""SQLite: общий пул вакансий + пользователи, их анкеты, оценки и решения.

Миграции только добавляются в конец MIGRATIONS; уже выкаченные не меняем.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

MIGRATIONS: list[str] = [
    # 1 — исходная схема
    """
    CREATE TABLE raw_items (
        id INTEGER PRIMARY KEY,
        source TEXT NOT NULL,
        source_ref TEXT NOT NULL,
        fetched_at TEXT NOT NULL DEFAULT (datetime('now')),
        payload TEXT NOT NULL,
        processed INTEGER NOT NULL DEFAULT 0,
        UNIQUE (source, source_ref)
    );

    -- Общий пул: одну вакансию собираем один раз, а оцениваем для каждого человека отдельно (matches)
    CREATE TABLE vacancies (
        id INTEGER PRIMARY KEY,
        fingerprint TEXT NOT NULL UNIQUE,
        title TEXT NOT NULL,
        company TEXT,
        url TEXT,
        city TEXT,
        work_format TEXT NOT NULL DEFAULT 'unknown',
        employment TEXT NOT NULL DEFAULT 'unknown',
        salary_from INTEGER,
        salary_to INTEGER,
        currency TEXT,
        salary_text TEXT,
        published_at TEXT,
        description TEXT,
        details_loaded INTEGER NOT NULL DEFAULT 0,
        source TEXT NOT NULL,
        raw_item_id INTEGER REFERENCES raw_items(id),
        post_url TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    );
    CREATE INDEX ix_vacancies_url ON vacancies(url);
    CREATE INDEX ix_vacancies_created ON vacancies(created_at);

    CREATE TABLE vacancy_sources (
        vacancy_id INTEGER NOT NULL REFERENCES vacancies(id),
        source TEXT NOT NULL,
        url TEXT,
        seen_at TEXT NOT NULL DEFAULT (datetime('now')),
        PRIMARY KEY (vacancy_id, source, url)
    );

    CREATE TABLE users (
        chat_id INTEGER PRIMARY KEY,
        username TEXT,
        name TEXT,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending','approved','rejected','active','paused','deleted')),
        step TEXT,                      -- где человек в анкете: q:<id>, t:<test>:<n>, review, done
        plan TEXT,                      -- SearchPlan (JSON)
        letter_style TEXT NOT NULL DEFAULT 'business',
        last_matched_id INTEGER NOT NULL DEFAULT 0,  -- до какой вакансии пула уже смотрели
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        updated_at TEXT NOT NULL DEFAULT (datetime('now'))
    );

    CREATE TABLE answers (
        chat_id INTEGER NOT NULL REFERENCES users(chat_id) ON DELETE CASCADE,
        key TEXT NOT NULL,              -- id вопроса анкеты или <тест>:<номер пункта>
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL DEFAULT (datetime('now')),
        PRIMARY KEY (chat_id, key)
    );

    CREATE TABLE matches (
        id INTEGER PRIMARY KEY,
        chat_id INTEGER NOT NULL REFERENCES users(chat_id) ON DELETE CASCADE,
        vacancy_id INTEGER NOT NULL REFERENCES vacancies(id),
        stage TEXT NOT NULL CHECK (stage IN ('filtered','scored')),
        reason TEXT,                    -- почему отсеяно правилами
        score INTEGER,
        result TEXT,                    -- MatchOut (JSON)
        sent_at TEXT,
        decision TEXT CHECK (decision IN ('applied','skipped','later') OR decision IS NULL),
        decided_at TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE (chat_id, vacancy_id)
    );
    CREATE INDEX ix_matches_user ON matches(chat_id, stage, score);

    CREATE TABLE letters (
        id INTEGER PRIMARY KEY,
        chat_id INTEGER NOT NULL REFERENCES users(chat_id) ON DELETE CASCADE,
        vacancy_id INTEGER NOT NULL REFERENCES vacancies(id),
        style TEXT NOT NULL,
        text TEXT NOT NULL,
        review TEXT,
        model TEXT NOT NULL,
        comment TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    );

    CREATE TABLE radar (
        id INTEGER PRIMARY KEY,
        org TEXT,
        title TEXT NOT NULL,
        url TEXT,
        kind TEXT NOT NULL DEFAULT 'other',
        deadline TEXT,
        deadline_text TEXT,
        found_at TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE (org, title)
    );

    CREATE TABLE runs (
        id INTEGER PRIMARY KEY,
        started_at TEXT NOT NULL DEFAULT (datetime('now')),
        finished_at TEXT,
        source TEXT NOT NULL,
        items_fetched INTEGER NOT NULL DEFAULT 0,
        llm_calls INTEGER NOT NULL DEFAULT 0,
        llm_tokens INTEGER NOT NULL DEFAULT 0,
        errors TEXT
    );

    CREATE TABLE llm_cache (
        key TEXT PRIMARY KEY,
        model TEXT NOT NULL,
        response TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    );

    CREATE TABLE kv (
        key TEXT PRIMARY KEY,
        value TEXT
    );
    """,
]


def connect(path: str | Path) -> sqlite3.Connection:
    p = Path(path)
    if str(p) != ":memory:":
        p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if str(p) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA journal_size_limit = 67108864")  # WAL после checkpoint не больше 64 МБ
    migrate(conn)
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def migrate(conn: sqlite3.Connection) -> int:
    current = schema_version(conn)
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        for number, sql in enumerate(MIGRATIONS, start=1):
            if number <= current:
                continue
            with conn:
                conn.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {number};\nCOMMIT;")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    return schema_version(conn)
