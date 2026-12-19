"""Ежедневный прогон: общий сбор из источников по планам всех активных людей → подбор каждому."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from app import store
from app.catalog import build_run_config
from app.context import Ctx
from app.pipeline.matching import MatchStats, match_user
from app.profiles import load_plan, load_profile
from app.sources import registry
from app.sources.base import CollectResult
from app.sources.hh_site import HHBlocked, load_details
from app.sources.http import PoliteClient

log = logging.getLogger(__name__)


@dataclass
class DailyReport:
    sources: dict[str, CollectResult] = field(default_factory=dict)
    users: dict[int, MatchStats] = field(default_factory=dict)

    def admin_text(self) -> str:
        lines = ["Сбор за день:"]
        for name, r in self.sources.items():
            err = f", ошибок {len(r.errors)}" if r.errors else ""
            lines.append(f"• {name}: новых {r.new_vacancies} из {r.fetched}{err}")
        lines.append(f"Людей: {len(self.users)}; подходящих карточек: {sum(s.good for s in self.users.values())}")
        return "\n".join(lines)


def active_plans(ctx: Ctx) -> list[tuple[int, object]]:
    out = []
    for u in store.users_by_status(ctx.conn, "active"):
        plan = load_plan(u)
        if plan is not None:
            out.append((u["chat_id"], plan))
    return out


def collect_all(ctx: Ctx, sources: tuple[str, ...] | None = None) -> dict[str, CollectResult]:
    plans = [p for _, p in active_plans(ctx)]
    run_ctx = ctx.with_cfg(build_run_config(ctx.cfg, ctx.catalog, plans))
    ctx.llm.reset_run()
    out = {}
    for name in sources or registry.SOURCES:
        collector = registry.get(name)
        if collector is None:
            continue
        try:
            out[name] = collector(run_ctx)
        except Exception as exc:  # один источник не должен ронять весь день
            log.exception("Источник %s упал", name)
            out[name] = CollectResult(errors=[f"{type(exc).__name__}: {exc}"])
    return out


def match_all(ctx: Ctx, only: int | None = None) -> dict[int, MatchStats]:
    out: dict[int, MatchStats] = {}
    hh = PoliteClient(delay=ctx.cfg.hh_site.delay_seconds, user_agent=ctx.cfg.hh_site.user_agent)
    hh_blocked = False

    def loader(row):
        nonlocal hh_blocked
        if hh_blocked or row["source"] != "hh_site":
            return
        try:
            load_details(ctx, row, client=hh)
        except HHBlocked as exc:  # капча: дальше оцениваем hh по сниппету, ошибка — в отчёт прогона
            hh_blocked = True
            log.warning("hh: %s — страницы вакансий до следующего прогона не грузим", exc)

    try:
        for chat_id, plan in active_plans(ctx):
            if only is not None and chat_id != only:
                continue
            profile = load_profile(ctx, chat_id)
            if not profile:
                continue
            out[chat_id] = match_user(ctx, chat_id, plan, profile, details_loader=loader)
    finally:
        hh.close()
    return out


def run_daily(ctx: Ctx) -> DailyReport:
    rep = DailyReport()
    if not active_plans(ctx):  # никого нет — не тратим запросы и лимит ИИ
        return rep
    rep.sources = collect_all(ctx)
    rep.users = match_all(ctx)
    return rep
