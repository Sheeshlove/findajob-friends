"""Автоочистка места на сервере (раз в сутки из `serve` и командой `python -m app cleanup`).

Что чистим и почему это безопасно:
- `raw_items.payload` у обработанного сырья старше `raw_keep_days`: после разбора его никто не читает,
  а сама строка (source, source_ref) остаётся — по ней бот узнаёт, что элемент уже видел;
- `llm_cache` старше `llm_cache_days`: старые ответы ИИ для вакансий, которые уже не покажем;
- `runs` старше `runs_keep_days`: журнал прогонов (для отчётов нужны последние дни);
- WAL-файл SQLite (checkpoint TRUNCATE) и VACUUM, когда в базе много пустых страниц;
- временные папки Chromium/Playwright, которые остаются после падений браузера.
Вакансии, оценки, письма, решения и отклики не трогаем.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

# Временные файлы, которые оставляют Playwright и Chromium, если браузер упал или процесс убили
TMP_PREFIXES = ("playwright", ".org.chromium.", ".com.google.Chrome.", "browser-use", "browser_use")
TMP_MIN_AGE_S = 6 * 3600  # моложе — может принадлежать идущему прогону
VACUUM_MIN_FREE_BYTES = 50 * 1024 * 1024


@dataclass
class CleanupReport:
    raw_cleared: int = 0
    llm_cache_deleted: int = 0
    runs_deleted: int = 0
    tmp_removed: int = 0
    tmp_bytes: int = 0
    db_before: int = 0
    db_after: int = 0
    vacuumed: bool = False
    disk_free: int = 0
    disk_total: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def freed(self) -> int:
        return max(self.db_before - self.db_after, 0) + self.tmp_bytes

    def text(self) -> str:
        lines = [
            f"База: {human(self.db_before)} → {human(self.db_after)}"
            + (" (VACUUM)" if self.vacuumed else ""),
            f"Сырьё очищено: {self.raw_cleared}, кэш ИИ удалён: {self.llm_cache_deleted}, "
            f"старых прогонов: {self.runs_deleted}",
            f"Временных папок браузера: {self.tmp_removed} ({human(self.tmp_bytes)})",
            f"Свободно на диске: {human(self.disk_free)} из {human(self.disk_total)}",
        ]
        lines += [f"! {e}" for e in self.errors]
        return "\n".join(lines)


def human(n: int) -> str:
    size = float(n)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if size < 1024 or unit == "ГБ":
            return f"{size:.0f} {unit}" if unit in ("Б", "КБ") else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} ГБ"


def db_files_size(db_path: Path) -> int:
    return sum(p.stat().st_size for p in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")) if p.exists())


def dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path, onerror=lambda e: None):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def clean_db(conn: sqlite3.Connection, cfg, rep: CleanupReport, *, dry_run: bool = False) -> None:
    c = cfg.cleanup
    steps = [
        ("raw_items", "raw_cleared",
         "SELECT count(*) FROM raw_items WHERE processed=1 AND payload<>'' AND fetched_at < datetime('now', ?)",
         "UPDATE raw_items SET payload='' WHERE processed=1 AND payload<>'' AND fetched_at < datetime('now', ?)",
         c.raw_keep_days),
        ("llm_cache", "llm_cache_deleted",
         "SELECT count(*) FROM llm_cache WHERE created_at < datetime('now', ?)",
         "DELETE FROM llm_cache WHERE created_at < datetime('now', ?)",
         c.llm_cache_days),
        ("runs", "runs_deleted",
         "SELECT count(*) FROM runs WHERE started_at < datetime('now', ?)",
         "DELETE FROM runs WHERE started_at < datetime('now', ?)",
         c.runs_keep_days),
    ]
    for table, attr, count_sql, sql, days in steps:
        if days <= 0 or not _has_table(conn, table):
            continue
        arg = (f"-{int(days)} days",)
        try:
            if dry_run:
                setattr(rep, attr, conn.execute(count_sql, arg).fetchone()[0])
            else:
                with conn:
                    setattr(rep, attr, conn.execute(sql, arg).rowcount)
        except sqlite3.Error as exc:
            rep.errors.append(f"{table}: {exc}")
    if dry_run:
        return
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error as exc:
        rep.errors.append(f"checkpoint: {exc}")


def maybe_vacuum(conn: sqlite3.Connection, db_path: Path, rep: CleanupReport) -> None:
    """VACUUM, если пустых страниц много. Нужен запас места размером с базу — иначе не трогаем."""
    try:
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        free_pages = conn.execute("PRAGMA freelist_count").fetchone()[0]
    except sqlite3.Error as exc:
        rep.errors.append(f"freelist: {exc}")
        return
    reclaimable = page_size * free_pages
    size = db_files_size(db_path)
    if reclaimable < VACUUM_MIN_FREE_BYTES and reclaimable < size * 0.2:
        return
    if shutil.disk_usage(db_path.parent).free < size * 1.2:
        rep.errors.append("VACUUM пропущен: на диске меньше места, чем занимает база")
        return
    try:
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        rep.vacuumed = True
    except sqlite3.Error as exc:
        rep.errors.append(f"VACUUM: {exc}")


def clean_tmp(rep: CleanupReport, *, tmp_dir: Path | None = None, dry_run: bool = False,
              min_age_s: int = TMP_MIN_AGE_S) -> None:
    base = tmp_dir or Path(tempfile.gettempdir())
    now = time.time()
    try:
        entries = list(base.iterdir())
    except OSError:
        return
    for p in entries:
        if not p.name.startswith(TMP_PREFIXES):
            continue
        try:
            st = p.lstat()
            if st.st_uid != os.getuid() or now - st.st_mtime < min_age_s:
                continue
            size = dir_size(p) if p.is_dir() and not p.is_symlink() else st.st_size
            if not dry_run:
                if p.is_dir() and not p.is_symlink():
                    shutil.rmtree(p)
                else:
                    p.unlink()
        except OSError:
            continue
        rep.tmp_removed += 1
        rep.tmp_bytes += size


def run_cleanup(conn: sqlite3.Connection, cfg, *, dry_run: bool = False) -> CleanupReport:
    rep = CleanupReport()
    db_path = cfg.path(cfg.db_path)
    rep.db_before = db_files_size(db_path)
    clean_db(conn, cfg, rep, dry_run=dry_run)
    if not dry_run:
        maybe_vacuum(conn, db_path, rep)
    clean_tmp(rep, dry_run=dry_run)
    rep.db_after = db_files_size(db_path)
    du = shutil.disk_usage(db_path.parent)
    rep.disk_free, rep.disk_total = du.free, du.total
    log.info("Очистка%s: %s", " (проверка)" if dry_run else "", rep.text().replace("\n", "; "))
    return rep


def disk_report(cfg) -> str:
    """Что сколько занимает: база, data/, копии, кэши. Только чтение."""
    home = Path.home()
    db_path = cfg.path(cfg.db_path)
    items = [
        ("база SQLite (+WAL)", db_files_size(db_path)),
        ("data/ целиком", dir_size(db_path.parent)),
    ]
    for name in ("backups", "backups-friends"):
        if (home / name).is_dir():
            items.append((f"~/{name}", dir_size(home / name)))
    for rel in (".cache/ms-playwright", ".cache/pip", ".config/browseruse"):
        if (home / rel).is_dir():
            items.append((f"~/{rel}", dir_size(home / rel)))
    tmp = CleanupReport()
    clean_tmp(tmp, dry_run=True, min_age_s=0)
    items.append((f"временные папки браузера ({tmp.tmp_removed})", tmp.tmp_bytes))
    du = shutil.disk_usage(db_path.parent)
    lines = [f"{name}: {human(size)}" for name, size in items]
    lines.append(f"Диск: занято {human(du.used)}, свободно {human(du.free)} из {human(du.total)}")
    return "\n".join(lines)
