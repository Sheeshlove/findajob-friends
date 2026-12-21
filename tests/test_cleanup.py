import os
import time

from app.cleanup import CleanupReport, clean_tmp, disk_report, run_cleanup
from app.config import AppConfig
from app.db import connect


def _cfg(tmp_path, **cleanup):
    return AppConfig.model_validate({"db_path": str(tmp_path / "app.db"), "cleanup": cleanup})


def _seed(conn):
    with conn:
        conn.execute("INSERT INTO raw_items (source, source_ref, payload, processed, fetched_at) "
                     "VALUES ('tg_public', 'old', ?, 1, datetime('now', '-30 days'))", ("x" * 100_000,))
        conn.execute("INSERT INTO raw_items (source, source_ref, payload, processed, fetched_at) "
                     "VALUES ('tg_public', 'old-pending', 'keep', 0, datetime('now', '-30 days'))")
        conn.execute("INSERT INTO raw_items (source, source_ref, payload, processed) "
                     "VALUES ('tg_public', 'fresh', 'keep', 1)")
        conn.execute("INSERT INTO llm_cache (key, model, response, created_at) "
                     "VALUES ('a', 'm', '{}', datetime('now', '-60 days'))")
        conn.execute("INSERT INTO llm_cache (key, model, response) VALUES ('b', 'm', '{}')")
        conn.execute("INSERT INTO runs (source, started_at) VALUES ('tg_public', datetime('now', '-200 days'))")
        conn.execute("INSERT INTO runs (source) VALUES ('tg_public')")


def test_cleanup_clears_old_data_and_keeps_fresh(tmp_path):
    cfg = _cfg(tmp_path)
    conn = connect(cfg.db_path)
    _seed(conn)
    rep = run_cleanup(conn, cfg)
    assert (rep.raw_cleared, rep.llm_cache_deleted, rep.runs_deleted) == (1, 1, 1)
    payloads = dict(conn.execute("SELECT source_ref, payload FROM raw_items").fetchall())
    # строка остаётся — по ней бот помнит, что элемент уже видел
    assert payloads == {"old": "", "old-pending": "keep", "fresh": "keep"}
    assert [r[0] for r in conn.execute("SELECT key FROM llm_cache")] == ["b"]
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    assert rep.disk_total > 0 and "Свободно на диске" in rep.text()


def test_cleanup_dry_run_changes_nothing(tmp_path):
    cfg = _cfg(tmp_path)
    conn = connect(cfg.db_path)
    _seed(conn)
    rep = run_cleanup(conn, cfg, dry_run=True)
    assert (rep.raw_cleared, rep.llm_cache_deleted, rep.runs_deleted) == (1, 1, 1)
    assert conn.execute("SELECT count(*) FROM llm_cache").fetchone()[0] == 2
    assert conn.execute("SELECT payload FROM raw_items WHERE source_ref='old'").fetchone()[0] != ""


def test_cleanup_zero_days_disables_step(tmp_path):
    cfg = _cfg(tmp_path, llm_cache_days=0)
    conn = connect(cfg.db_path)
    _seed(conn)
    assert run_cleanup(conn, cfg).llm_cache_deleted == 0
    assert conn.execute("SELECT count(*) FROM llm_cache").fetchone()[0] == 2


def test_cleanup_vacuums_when_much_is_freed(tmp_path, monkeypatch):
    import app.cleanup as cl
    monkeypatch.setattr(cl, "VACUUM_MIN_FREE_BYTES", 1)
    cfg = _cfg(tmp_path)
    conn = connect(cfg.db_path)
    _seed(conn)
    rep = run_cleanup(conn, cfg)
    assert rep.vacuumed
    assert rep.db_after < rep.db_before


def test_clean_tmp_removes_only_old_browser_leftovers(tmp_path):
    old = tmp_path / "playwright_chromiumdev_profile-abc"
    old.mkdir()
    (old / "f").write_bytes(b"x" * 1000)
    young = tmp_path / "playwright-artifacts-new"
    young.mkdir()
    other = tmp_path / "something-else"
    other.mkdir()
    past = time.time() - 2 * 86400
    os.utime(old, (past, past))
    os.utime(other, (past, past))
    rep = CleanupReport()
    clean_tmp(rep, tmp_dir=tmp_path)
    assert not old.exists() and young.exists() and other.exists()
    assert rep.tmp_removed == 1 and rep.tmp_bytes >= 1000


def test_disk_report_lists_db_and_disk(tmp_path):
    cfg = _cfg(tmp_path)
    connect(cfg.db_path).close()
    text = disk_report(cfg)
    assert "база SQLite" in text and "Диск:" in text


async def test_runner_cleanup_warns_owner_when_disk_is_low(ctx):
    from app.serve import Runner

    sent = []

    class FakeSvc:
        owner = 42

        def __init__(self, c):
            self.ctx = c

        async def send(self, chat_id, text, **kw):
            sent.append((chat_id, text))

    runner = Runner(FakeSvc(ctx))
    await runner.cleanup()
    assert sent == []  # места хватает — молчим
    ctx.cfg.cleanup.warn_free_gb = 10 ** 9
    await runner.cleanup()
    assert sent and sent[0][0] == 42 and "мало места" in sent[0][1]
