"""Общий набор зависимостей для команд и бота: конфиг, секреты, БД, LLM, каталог источников."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from app.catalog import Catalog, load_catalog
from app.config import AppConfig, Secrets
from app.db import connect
from app.llm.base import LLM, build_llm


@dataclass
class Ctx:
    cfg: AppConfig
    secrets: Secrets
    conn: sqlite3.Connection
    llm: LLM
    catalog: Catalog = field(default_factory=Catalog)

    @classmethod
    def build(cls, cfg: AppConfig, secrets: Secrets, *, llm: LLM | None = None) -> "Ctx":
        from app.sources.http import set_extra_ca
        ca = cfg.llm.gigachat.ca_bundle_file
        set_extra_ca(str(cfg.path(str(Path(ca).expanduser()))) if ca else None)
        conn = connect(cfg.path(cfg.db_path))
        return cls(cfg, secrets, conn, llm or build_llm(cfg, secrets, cache_conn=conn),
                   load_catalog(cfg.path(cfg.catalog_path)))

    def with_cfg(self, cfg: AppConfig) -> "Ctx":
        """Тот же контекст с другим конфигом: сборщики читают план сбора из ctx.cfg."""
        return Ctx(cfg, self.secrets, self.conn, self.llm, self.catalog)
