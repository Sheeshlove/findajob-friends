"""CLI: serve | collect | match | channels | pages | check | migrate | cleanup | users."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from app.config import ConfigError, load_config, load_secrets


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="бот + ежедневный сбор")
    c = sub.add_parser("collect", help="разовый сбор по планам всех активных пользователей")
    c.add_argument("--source", action="append", help="только этот источник (можно несколько)")
    c.add_argument("--plan", action="store_true", help="только показать план сбора, ничего не загружать")
    mt = sub.add_parser("match", help="подобрать вакансии из пула (без сбора)")
    mt.add_argument("--user", type=int, help="chat_id одного человека")
    sub.add_parser("channels", help="проверить Telegram-каналы каталога без ИИ")
    sub.add_parser("pages", help="проверить страницы каталога без ИИ")
    sub.add_parser("check", help="проверить доступы: токен бота, GigaChat, конфиг, каталог")
    sub.add_parser("migrate", help="применить миграции БД")
    cl = sub.add_parser("cleanup", help="освободить место: старое сырьё в БД, кэш ИИ, временные файлы браузера")
    cl.add_argument("--dry-run", action="store_true", help="только показать, что занимает место и что удалится")
    sub.add_parser("users", help="список пользователей")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # иначе строка в журнале на каждый запрос

    try:
        cfg = load_config()
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    secrets = load_secrets()

    if args.cmd == "migrate":
        from app.db import connect, schema_version
        conn = connect(cfg.path(cfg.db_path))
        print(f"Схема БД: версия {schema_version(conn)}")
        return 0
    if args.cmd == "cleanup":
        from app.cleanup import disk_report, run_cleanup
        from app.db import connect
        conn = connect(cfg.path(cfg.db_path))
        print(disk_report(cfg) + "\n")
        print(run_cleanup(conn, cfg, dry_run=args.dry_run).text())
        return 0
    if args.cmd == "check":
        from app.check import run_check
        return run_check(cfg, secrets)

    from app.catalog import build_run_config, load_catalog

    if args.cmd in ("channels", "pages"):
        from app.config import CareerPage
        from app.sources import career_pages, tg_public
        from app.sources.http import PoliteClient

        cat = load_catalog(cfg.path(cfg.catalog_path))
        client = PoliteClient()
        try:
            if args.cmd == "channels":
                names = sorted({ch.name for s in cat.spheres.values() for ch in s.channels})
                for n in names:
                    print(f"@{n}: {tg_public.probe_channel(client, n)}", flush=True)
            else:
                for p in cat.pages:
                    page = CareerPage(name=p.name, url=p.url, mode=p.mode)
                    print(f"{p.name}: {career_pages.probe(page, client)}", flush=True)
        finally:
            client.close()
        return 0

    from app.context import Ctx

    ctx = Ctx.build(cfg, secrets)
    if args.cmd == "serve":
        from app.serve import serve
        asyncio.run(serve(ctx))
        return 0
    if args.cmd == "users":
        from app import store
        for u in store.users_by_status(ctx.conn, "pending", "approved", "active", "paused", "rejected"):
            print(f"{u['chat_id']}\t{u['status']}\t{u['step'] or ''}\t{u['name'] or ''}")
        return 0
    if args.cmd == "collect":
        from app.daily import active_plans, collect_all
        if args.plan:
            run_cfg = build_run_config(cfg, ctx.catalog, [p for _, p in active_plans(ctx)])
            print(f"Каналов: {len(run_cfg.telegram.channels)} (широких {len(run_cfg.telegram.prefilter_channels)})")
            print(f"Страниц: {len(run_cfg.career_pages)}")
            print(f"Запросов hh: {len(run_cfg.hh_site.queries)}; SuperJob: {len(run_cfg.superjob.queries)}; "
                  f"Работа России: {len(run_cfg.trudvsem.keywords)}")
            return 0
        res = collect_all(ctx, tuple(args.source) if args.source else None)
        for name, r in res.items():
            print(f"{name}: получено {r.fetched}, новых {r.new_vacancies}, ошибок {len(r.errors)}")
            for e in r.errors[:5]:
                print(f"   ! {e}")
        return 0
    if args.cmd == "match":
        from app.daily import match_all
        for chat_id, st in match_all(ctx, args.user).items():
            print(f"{chat_id}: просмотрено {st.seen}, отсеяно {st.filtered}, оценено {st.scored}, "
                  f"подходящих {st.good}{'; ' + '; '.join(st.errors) if st.errors else ''}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
