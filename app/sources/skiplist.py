"""Недоступные каналы и источники временно пропускаются после постоянных ошибок.
Они остаются в списке /sources, чтобы Егор мог убрать их из config.yaml."""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone

from app import store

SKIP_DAYS = 7
PERMANENT = re.compile(r"Name or service not known|nodename nor servname|"
                       r"нет веб-превью|'40[34] |'410 |ИИ отказался", re.IGNORECASE)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def load(conn: sqlite3.Connection, key: str) -> dict[str, dict]:
    try:
        return json.loads(store.kv_get(conn, key) or "{}")
    except ValueError:
        return {}


def skipped(conn: sqlite3.Connection, key: str, now: datetime | None = None) -> dict[str, str]:
    """Имя → прошлая ошибка для тех, кого сейчас пропускаем."""
    now = now or _now()
    return {k: v["error"] for k, v in load(conn, key).items() if datetime.fromisoformat(v["until"]) > now}


def update(conn: sqlite3.Connection, key: str, failed: dict[str, str], checked: set[str],
           now: datetime | None = None) -> None:
    """После прогона: постоянные ошибки — в пропуск на неделю; проверенные без ошибки — из пропуска."""
    now = now or _now()
    data = {k: v for k, v in load(conn, key).items() if k not in checked}
    for name, err in failed.items():
        if name in checked and PERMANENT.search(err):
            data[name] = {"error": err, "until": (now + timedelta(days=SKIP_DAYS)).isoformat()}
    store.kv_set(conn, key, json.dumps(data, ensure_ascii=False))
