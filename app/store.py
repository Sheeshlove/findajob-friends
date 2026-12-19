"""Запросы к SQLite: сырьё, общий пул вакансий с дедупом, пользователи, анкеты, оценки, письма."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from rapidfuzz import fuzz

from app.models import Vacancy
from app.pipeline.normalize import canonical_url, fingerprint, norm_company, norm_title

FUZZY_THRESHOLD = 92
FUZZY_DAYS = 45


# --- сырьё и прогоны ---

def save_raw_item(conn: sqlite3.Connection, source: str, source_ref: str, payload: str | dict) -> int | None:
    """Сохраняет сырой элемент. Возвращает id или None, если он уже был (повторный прогон)."""
    data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    with conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO raw_items (source, source_ref, payload) VALUES (?, ?, ?)",
            (source, source_ref, data),
        )
    return cur.lastrowid if cur.rowcount else None


def raw_pending_id(conn: sqlite3.Connection, source: str, source_ref: str) -> int | None:
    """id сырого элемента, который сохранили, но не обработали (например, упал LLM)."""
    row = conn.execute("SELECT id FROM raw_items WHERE source=? AND source_ref=? AND processed=0",
                       (source, source_ref)).fetchone()
    return row[0] if row else None


def raw_seen(conn: sqlite3.Connection, source: str, source_ref: str) -> bool:
    return conn.execute("SELECT 1 FROM raw_items WHERE source=? AND source_ref=?",
                        (source, source_ref)).fetchone() is not None


def mark_raw_processed(conn: sqlite3.Connection, raw_id: int) -> None:
    with conn:
        conn.execute("UPDATE raw_items SET processed=1 WHERE id=?", (raw_id,))


def start_run(conn: sqlite3.Connection, source: str) -> int:
    with conn:
        return conn.execute("INSERT INTO runs (source) VALUES (?)", (source,)).lastrowid


def finish_run(conn: sqlite3.Connection, run_id: int, *, items: int, errors: list[str],
               llm_calls: int = 0, llm_tokens: int = 0) -> None:
    with conn:
        conn.execute(
            "UPDATE runs SET finished_at=datetime('now'), items_fetched=?, errors=?, llm_calls=?, llm_tokens=?"
            " WHERE id=?",
            (items, json.dumps(errors, ensure_ascii=False) if errors else None, llm_calls, llm_tokens, run_id),
        )


def consecutive_failed_runs(conn: sqlite3.Connection, source: str, n: int = 3) -> bool:
    rows = conn.execute("SELECT errors FROM runs WHERE source=? AND finished_at IS NOT NULL"
                        " ORDER BY id DESC LIMIT ?", (source, n)).fetchall()
    return len(rows) == n and all(r["errors"] for r in rows)


# --- вакансии и дедуп ---

@dataclass
class UpsertResult:
    vacancy_id: int
    is_new: bool
    matched_by: str | None = None  # fingerprint | url | fuzzy


def find_duplicate(conn: sqlite3.Connection, v: Vacancy) -> tuple[int, str] | None:
    fp = fingerprint(v.company, v.title, v.url)
    row = conn.execute("SELECT id FROM vacancies WHERE fingerprint=?", (fp,)).fetchone()
    if row:
        return row["id"], "fingerprint"
    url = canonical_url(v.url)
    if url and "://" in url:
        row = conn.execute("SELECT id FROM vacancies WHERE url=?", (url,)).fetchone()
        if row:
            return row["id"], "url"
        row = conn.execute("SELECT vacancy_id FROM vacancy_sources WHERE url=?", (url,)).fetchone()
        if row:
            return row["vacancy_id"], "url"
    key = f"{norm_company(v.company)} {norm_title(v.title)}".strip()
    if not norm_company(v.company):
        return None  # без компании нечёткое сравнение даёт ложные склейки
    since = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=FUZZY_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    for r in conn.execute("SELECT id, company, title FROM vacancies WHERE created_at >= ?", (since,)):
        other = f"{norm_company(r['company'])} {norm_title(r['title'])}".strip()
        if fuzz.ratio(key, other) >= FUZZY_THRESHOLD:
            return r["id"], "fuzzy"
    return None


def upsert_vacancy(conn: sqlite3.Connection, v: Vacancy, raw_item_id: int | None = None) -> UpsertResult:
    url = canonical_url(v.url)
    dup = find_duplicate(conn, v)
    with conn:
        if dup:
            vid, how = dup
            conn.execute("INSERT OR IGNORE INTO vacancy_sources (vacancy_id, source, url) VALUES (?, ?, ?)",
                         (vid, v.source, url))
            if v.post_url:
                conn.execute("UPDATE vacancies SET post_url=? WHERE id=? AND post_url IS NULL", (v.post_url, vid))
                conn.execute("UPDATE vacancies SET url=? WHERE id=? AND (url IS NULL OR url NOT LIKE 'http%')",
                             (url or v.post_url, vid))
            # если раньше было только краткое описание, а теперь есть длиннее — дополним
            if v.description:
                conn.execute(
                    "UPDATE vacancies SET description=? WHERE id=? AND length(coalesce(description,'')) < ?",
                    (v.description, vid, len(v.description)),
                )
            return UpsertResult(vid, False, how)
        cur = conn.execute(
            """INSERT INTO vacancies (fingerprint, title, company, url, city, work_format, employment,
                   salary_from, salary_to, currency, salary_text, published_at, description, source, raw_item_id,
                   post_url)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (fingerprint(v.company, v.title, v.url), v.title, v.company, url, v.city, v.work_format,
             v.employment, v.salary_from, v.salary_to, v.currency, v.salary_text, v.published_at,
             v.description, v.source, raw_item_id, v.post_url),
        )
        vid = cur.lastrowid
        conn.execute("INSERT OR IGNORE INTO vacancy_sources (vacancy_id, source, url) VALUES (?, ?, ?)",
                     (vid, v.source, url))
    return UpsertResult(vid, True)


def get_vacancy(conn: sqlite3.Connection, vid: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM vacancies WHERE id=?", (vid,)).fetchone()




def vacancy_from_row(row: sqlite3.Row) -> Vacancy:
    fields = set(Vacancy.model_fields)
    return Vacancy(**{k: row[k] for k in row.keys() if k in fields})


def set_details(conn: sqlite3.Connection, vid: int, description: str | None, **extra) -> None:
    """Полное описание со страницы вакансии (hh грузим лениво, перед оценкой)."""
    sets, args = ["details_loaded=1"], []
    if description:
        sets.append("description=?")
        args.append(description)
    for k in ("employment", "work_format"):
        if extra.get(k) and extra[k] != "unknown":
            sets.append(f"{k}=?")
            args.append(extra[k])
    with conn:
        conn.execute(f"UPDATE vacancies SET {', '.join(sets)} WHERE id=?", (*args, vid))


# --- пользователи ---

def get_user(conn: sqlite3.Connection, chat_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM users WHERE chat_id=?", (chat_id,)).fetchone()


def create_user(conn: sqlite3.Connection, chat_id: int, *, username: str | None, name: str | None,
                status: str = "pending") -> None:
    with conn:
        conn.execute("INSERT OR IGNORE INTO users (chat_id, username, name, status) VALUES (?,?,?,?)",
                     (chat_id, username, name, status))


def update_user(conn: sqlite3.Connection, chat_id: int, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with conn:
        conn.execute(f"UPDATE users SET {cols}, updated_at=datetime('now') WHERE chat_id=?",
                     (*fields.values(), chat_id))


def users_by_status(conn: sqlite3.Connection, *statuses: str) -> list[sqlite3.Row]:
    marks = ",".join("?" * len(statuses))
    return conn.execute(f"SELECT * FROM users WHERE status IN ({marks}) ORDER BY created_at", statuses).fetchall()


def count_users(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT count(*) FROM users WHERE status IN ('approved','active','paused')").fetchone()[0]


def delete_user_data(conn: sqlite3.Connection, chat_id: int) -> None:
    """Удаляет анкету, оценки и письма человека; сама запись остаётся со статусом deleted (чтобы не пускать снова без одобрения)."""
    with conn:
        conn.execute("DELETE FROM answers WHERE chat_id=?", (chat_id,))
        conn.execute("DELETE FROM letters WHERE chat_id=?", (chat_id,))
        conn.execute("DELETE FROM matches WHERE chat_id=?", (chat_id,))
        conn.execute("UPDATE users SET status='deleted', step=NULL, plan=NULL, name=NULL, username=NULL,"
                     " updated_at=datetime('now') WHERE chat_id=?", (chat_id,))


# --- анкета ---

def set_answer(conn: sqlite3.Connection, chat_id: int, key: str, value: str) -> None:
    with conn:
        conn.execute("INSERT INTO answers (chat_id, key, value) VALUES (?,?,?) ON CONFLICT(chat_id, key)"
                     " DO UPDATE SET value=excluded.value, updated_at=datetime('now')", (chat_id, key, value))


def answers(conn: sqlite3.Connection, chat_id: int) -> dict[str, str]:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM answers WHERE chat_id=?", (chat_id,))}


def clear_answers(conn: sqlite3.Connection, chat_id: int, prefix: str) -> None:
    with conn:
        conn.execute("DELETE FROM answers WHERE chat_id=? AND key LIKE ?", (chat_id, prefix + "%"))


# --- оценки ---

def new_vacancies_for(conn: sqlite3.Connection, chat_id: int, after_id: int, max_age_days: int) -> list[sqlite3.Row]:
    """Вакансии пула, которые человеку ещё не показывали и не оценивали."""
    since = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).strftime("%Y-%m-%d %H:%M:%S")
    return conn.execute(
        "SELECT * FROM vacancies v WHERE v.id > ? AND v.created_at >= ?"
        " AND NOT EXISTS (SELECT 1 FROM matches m WHERE m.chat_id=? AND m.vacancy_id=v.id) ORDER BY v.id",
        (after_id, since, chat_id)).fetchall()


def save_filtered(conn: sqlite3.Connection, chat_id: int, vid: int, reason: str) -> None:
    with conn:
        conn.execute("INSERT OR IGNORE INTO matches (chat_id, vacancy_id, stage, reason) VALUES (?,?,'filtered',?)",
                     (chat_id, vid, reason))


def save_match(conn: sqlite3.Connection, chat_id: int, vid: int, score: int, result: dict) -> int:
    with conn:
        conn.execute(
            "INSERT INTO matches (chat_id, vacancy_id, stage, score, result) VALUES (?,?,'scored',?,?)"
            " ON CONFLICT(chat_id, vacancy_id) DO UPDATE SET stage='scored', score=excluded.score,"
            " result=excluded.result", (chat_id, vid, score, json.dumps(result, ensure_ascii=False)))
    return conn.execute("SELECT id FROM matches WHERE chat_id=? AND vacancy_id=?", (chat_id, vid)).fetchone()[0]


def get_match(conn: sqlite3.Connection, match_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT m.*, v.title, v.company, v.url, v.city, v.work_format, v.employment, v.salary_text,"
                        " v.salary_from, v.salary_to, v.description, v.source, v.post_url, v.published_at"
                        " FROM matches m JOIN vacancies v ON v.id=m.vacancy_id WHERE m.id=?", (match_id,)).fetchone()


def unsent_matches(conn: sqlite3.Connection, chat_id: int, min_score: int, limit: int,
                   max_score: int = 101) -> list[sqlite3.Row]:
    ids = conn.execute("SELECT id FROM matches WHERE chat_id=? AND stage='scored' AND sent_at IS NULL"
                       " AND decision IS NULL AND score>=? AND score<? ORDER BY score DESC, id LIMIT ?",
                       (chat_id, min_score, max_score, limit)).fetchall()
    return [get_match(conn, r[0]) for r in ids]


def mark_sent(conn: sqlite3.Connection, match_id: int) -> None:
    with conn:
        conn.execute("UPDATE matches SET sent_at=datetime('now') WHERE id=?", (match_id,))


def decide(conn: sqlite3.Connection, match_id: int, decision: str) -> None:
    with conn:
        conn.execute("UPDATE matches SET decision=?, decided_at=datetime('now') WHERE id=?", (decision, match_id))


def sent_today(conn: sqlite3.Connection, chat_id: int) -> int:
    return conn.execute("SELECT count(*) FROM matches WHERE chat_id=? AND sent_at >= datetime('now','-20 hours')",
                        (chat_id,)).fetchone()[0]


def user_stats(conn: sqlite3.Connection, chat_id: int, days: int = 7) -> dict[str, int]:
    q = ("SELECT count(*) FROM matches WHERE chat_id=? AND created_at >= datetime('now', ?)")
    since = f"-{days} days"
    out = {"seen": conn.execute(q, (chat_id, since)).fetchone()[0]}
    for k, cond in (("scored", "stage='scored'"), ("sent", "sent_at IS NOT NULL"),
                    ("applied", "decision='applied'"), ("skipped", "decision='skipped'")):
        out[k] = conn.execute(q + f" AND {cond}", (chat_id, since)).fetchone()[0]
    return out


def save_letter(conn: sqlite3.Connection, chat_id: int, vid: int, *, style: str, text: str, review: dict | None,
                model: str, comment: str | None = None) -> int:
    with conn:
        return conn.execute(
            "INSERT INTO letters (chat_id, vacancy_id, style, text, review, model, comment) VALUES (?,?,?,?,?,?,?)",
            (chat_id, vid, style, text, json.dumps(review, ensure_ascii=False) if review else None, model,
             comment)).lastrowid


def latest_letter(conn: sqlite3.Connection, chat_id: int, vid: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM letters WHERE chat_id=? AND vacancy_id=? ORDER BY id DESC LIMIT 1",
                        (chat_id, vid)).fetchone()


# --- radar ---

def upsert_radar(conn: sqlite3.Connection, *, org: str | None, title: str, url: str | None, kind: str = "other",
                 deadline: str | None = None, deadline_text: str | None = None) -> bool:
    with conn:
        cur = conn.execute(
            """INSERT INTO radar (org, title, url, kind, deadline, deadline_text) VALUES (?,?,?,?,?,?)
               ON CONFLICT(org, title) DO UPDATE SET
                 deadline = coalesce(excluded.deadline, radar.deadline),
                 deadline_text = coalesce(excluded.deadline_text, radar.deadline_text),
                 url = coalesce(excluded.url, radar.url)""",
            (org or "", title, url, kind, deadline, deadline_text),
        )
    return bool(cur.rowcount)


def upcoming_deadlines(conn: sqlite3.Connection, limit: int = 30) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM radar WHERE deadline IS NOT NULL AND deadline >= date('now')"
                        " ORDER BY deadline LIMIT ?", (limit,)).fetchall()


# --- kv ---

def kv_get(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def kv_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    with conn:
        conn.execute("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, value))
