"""Какие источники реализованы. serve и collect берут сборщик отсюда."""

from __future__ import annotations

from typing import Callable

COLLECTORS: dict[str, Callable] = {}
# все источники по порядку: расписание, /sources, CLI collect
SOURCES = ("hh_site", "tg_public", "career_pages", "superjob", "trudvsem")


def register(name: str):
    def deco(fn):
        COLLECTORS[name] = fn
        return fn
    return deco


def get(name: str):
    _load()
    return COLLECTORS.get(name)


def _load() -> None:
    # импорт модулей регистрирует их сборщики
    from app.sources import career_pages, hh_site, superjob, tg_public, trudvsem  # noqa: F401
