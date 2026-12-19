"""Общее для источников: результат прогона и сохранение найденного в БД."""

from __future__ import annotations

from dataclasses import dataclass, field

from app import store
from app.models import Vacancy


@dataclass
class CollectResult:
    fetched: int = 0
    new_vacancies: int = 0
    duplicates: int = 0
    radar: int = 0
    errors: list[str] = field(default_factory=list)


def save_vacancy(conn, v: Vacancy, raw_id: int | None, res: CollectResult) -> None:
    up = store.upsert_vacancy(conn, v, raw_item_id=raw_id)
    if up.is_new:
        res.new_vacancies += 1
    else:
        res.duplicates += 1
