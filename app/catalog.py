"""Каталог источников по сферам (catalog/sources.yaml) и сборка общего плана сбора из планов пользователей."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from app.config import AppConfig, CareerPage, HHQuery
from app.models import SearchPlan

ALL = "all"


@dataclass
class Channel:
    name: str
    broad: bool = False


@dataclass
class Sphere:
    id: str
    title: str
    channels: list[Channel] = field(default_factory=list)


@dataclass
class Page:
    name: str
    url: str
    spheres: list[str]
    mode: str = "static"


@dataclass
class Catalog:
    spheres: dict[str, Sphere] = field(default_factory=dict)
    pages: list[Page] = field(default_factory=list)

    def sphere_menu(self) -> list[tuple[str, str]]:
        """Сферы для выбора человеком (без карьерных центров вузов — их ИИ подставляет по образованию)."""
        return [(s.id, s.title) for s in self.spheres.values() if not s.id.startswith("uni_")]

    def universities(self) -> list[tuple[str, str]]:
        return [(s.id, s.title) for s in self.spheres.values() if s.id.startswith("uni_")]

    def known(self, ids: list[str]) -> list[str]:
        return [i for i in ids if i in self.spheres]


def _channel(item) -> Channel:
    if isinstance(item, dict):
        return Channel(str(item["name"]).lstrip("@"), bool(item.get("broad")))
    return Channel(str(item).lstrip("@"))


def load_catalog(path: str | Path) -> Catalog:
    p = Path(path)
    if not p.exists():
        return Catalog()
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    cat = Catalog()
    for sid, s in (data.get("spheres") or {}).items():
        cat.spheres[sid] = Sphere(sid, s.get("title", sid), [_channel(c) for c in s.get("channels") or []])
    for uid, u in (data.get("universities") or {}).items():
        sid = f"uni_{uid}"
        cat.spheres[sid] = Sphere(sid, u.get("title", uid), [_channel(c) for c in u.get("channels") or []])
    for pg in data.get("pages") or []:
        cat.pages.append(Page(pg["name"], pg["url"], list(pg.get("spheres") or [ALL]), pg.get("mode", "static")))
    return cat


# --- общий план сбора ---

AREA_REMOTE = 113


def hh_queries(plan: SearchPlan) -> list[HHQuery]:
    out = []
    exp = list(plan.experience)
    for q in plan.hh_queries:
        out.append(HHQuery(text=q, area=plan.hh_area or AREA_REMOTE, experience=exp))
        if plan.remote_ok and plan.hh_area != AREA_REMOTE:
            out.append(HHQuery(text=q, area=AREA_REMOTE, remote=True, experience=exp))
    return out


def build_run_config(base: AppConfig, catalog: Catalog, plans: list[SearchPlan]) -> AppConfig:
    """Объединяет планы всех активных пользователей в один конфиг сбора без дублей.

    Каналы и страницы — по выбранным сферам; запросы hh и SuperJob — из планов; ключевые слова для широких
    лент — объединение слов всех людей. Ручные списки из config.yaml сохраняются и дополняются.
    """
    spheres = {s for p in plans for s in p.spheres} | {ALL}
    channels: dict[str, Channel] = {}
    for c in base.telegram.channels:
        channels.setdefault(c.lstrip("@"), Channel(c.lstrip("@")))
    for sid in sorted(spheres):
        sp = catalog.spheres.get(sid)
        for c in sp.channels if sp else []:
            prev = channels.get(c.name)
            # если канал в одной сфере точный, а в другой широкий — фильтруем, только если широкий везде
            channels[c.name] = Channel(c.name, c.broad and (prev.broad if prev else True))
    prefilter = sorted({*(c.lstrip("@") for c in base.telegram.prefilter_channels),
                        *(c.name for c in channels.values() if c.broad)})
    keywords = sorted({k.strip().lower() for p in plans for k in p.keywords if k.strip()}
                      | {k.lower() for k in base.telegram.keywords})

    pages = list(base.career_pages)
    seen_urls = {p.url for p in pages}
    for pg in catalog.pages:
        if pg.url not in seen_urls and (set(pg.spheres) & spheres):
            pages.append(CareerPage(name=pg.name, url=pg.url, mode=pg.mode))
            seen_urls.add(pg.url)

    queries: dict[tuple, HHQuery] = {}
    for q in base.hh_site.queries:
        queries[(q.text.lower(), q.area, q.remote)] = q
    for p in plans:
        for q in hh_queries(p):
            key = (q.text.lower(), q.area, q.remote)
            if key in queries:  # одинаковый запрос у двух людей — объединяем опыт
                prev = queries[key]
                exp = sorted(set(prev.experience) | set(q.experience)) if prev.experience and q.experience else []
                queries[key] = HHQuery(text=q.text, area=q.area, remote=q.remote, experience=exp)
            else:
                queries[key] = q

    sj_queries: dict[tuple, dict] = {}
    for p in plans:
        for role in p.roles[:6]:
            town = p.city or base.superjob.town
            sj_queries.setdefault((role.lower(), town), {"keyword": role, "town": town})
            if p.remote_ok:
                sj_queries.setdefault((role.lower(), "remote"), {"keyword": role, "remote": True})

    return base.model_copy(update={
        "telegram": base.telegram.model_copy(update={
            "channels": sorted(channels), "prefilter_channels": prefilter, "keywords": keywords}),
        "career_pages": pages,
        "hh_site": base.hh_site.model_copy(update={"queries": list(queries.values())}),
        "superjob": base.superjob.model_copy(update={"queries": list(sj_queries.values())}),
        "trudvsem": base.trudvsem.model_copy(update={
            "keywords": sorted({r for p in plans for r in p.roles[:6]} | set(base.trudvsem.keywords))}),
    }, deep=True)
