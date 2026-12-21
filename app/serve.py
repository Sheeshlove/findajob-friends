"""`python -m app serve`: бот (long polling) + ежедневный сбор и подбор."""

from __future__ import annotations

import asyncio
import logging
from html import escape
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app import store, version
from app.bot.handlers import BOT_COMMANDS, Service, build_owner_router, build_router
from app.context import Ctx
from app.daily import run_daily

log = logging.getLogger(__name__)


class Runner:
    """Ежедневный прогон в фоне: бот в это время продолжает отвечать."""

    def __init__(self, svc: Service):
        self.svc = svc
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> bool:
        if self._lock.locked():
            return False
        task = asyncio.create_task(self.daily())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        await asyncio.sleep(0)
        return True

    async def daily(self) -> None:
        async with self._lock:
            ctx = self.svc.ctx
            try:
                rep = await asyncio.to_thread(run_daily, ctx)
            except Exception as exc:
                log.exception("Ежедневный прогон упал")
                if self.svc.owner:
                    await self.svc.send(self.svc.owner, f"⚠ Ежедневный прогон упал: {escape(str(exc)[:300])}")
                return
            for chat_id in rep.users:
                u = await asyncio.to_thread(store.get_user, ctx.conn, chat_id)
                if u is not None and u["status"] == "active":
                    await self.svc.deliver_daily(chat_id)
            if self.svc.owner:
                text = rep.admin_text()
                errs = [f"{n}: {r.errors[0][:150]}" for n, r in rep.sources.items() if r.errors]
                if errs:
                    text += "\nОшибки:\n" + "\n".join(errs)
                await self.svc.send(self.svc.owner, escape(text))


    async def cleanup(self) -> None:
        """Автоочистка места раз в сутки (app/cleanup.py). Под замком прогона: VACUUM не идёт во время записи."""
        from app.cleanup import human, run_cleanup

        if self._lock.locked():
            log.info("Очистка отложена: идёт прогон")
            return
        ctx = self.svc.ctx
        async with self._lock:
            try:
                rep = await asyncio.to_thread(run_cleanup, ctx.conn, ctx.cfg)
            except Exception as exc:
                log.exception("Очистка упала")
                if self.svc.owner:
                    await self.svc.send(self.svc.owner, f"⚠ Автоочистка диска упала: {escape(str(exc)[:300])}")
                return
        if self.svc.owner and rep.disk_free < ctx.cfg.cleanup.warn_free_gb * 1024 ** 3:
            await self.svc.send(self.svc.owner,
                                f"⚠ На сервере мало места: свободно {human(rep.disk_free)} из {human(rep.disk_total)}. "
                                f"Очистка освободила {human(rep.freed)}. Что занимает место: "
                                "<code>python -m app cleanup --dry-run</code>")


async def serve(ctx: Ctx) -> None:
    if not ctx.secrets.telegram_bot_token:
        raise SystemExit("В .env нет TELEGRAM_BOT_TOKEN")
    bot = Bot(ctx.secrets.telegram_bot_token)
    svc = Service(ctx, bot)
    runner = Runner(svc)
    dp = Dispatcher()
    dp.include_router(build_owner_router(svc, runner))  # раньше общего: его обработчик текста ловит всё
    dp.include_router(build_router(svc))
    sched = AsyncIOScheduler(timezone=ZoneInfo(ctx.cfg.timezone))
    s = ctx.cfg.schedule
    sched.add_job(runner.start, CronTrigger(hour=s.daily_hour, minute=s.daily_minute,
                                            timezone=ZoneInfo(ctx.cfg.timezone)), id="daily")
    if ctx.cfg.cleanup.enabled:
        sched.add_job(runner.cleanup, CronTrigger(hour=ctx.cfg.cleanup.hour, minute=0,
                                                  timezone=ZoneInfo(ctx.cfg.timezone)), id="cleanup",
                      max_instances=1, coalesce=True, misfire_grace_time=3600)
    sched.start()
    await bot.set_my_commands(BOT_COMMANDS)
    if ctx.secrets.owner_chat_id:
        await svc.send(ctx.secrets.owner_chat_id,
                       f"Бот для друзей запущен, версия {version()}. Поиск каждый день в "
                       f"{s.daily_hour:02d}:{s.daily_minute:02d}. Команды: /users, /run, /sources.")
    try:
        await dp.start_polling(bot)
    finally:
        sched.shutdown(wait=False)
        await bot.session.close()
