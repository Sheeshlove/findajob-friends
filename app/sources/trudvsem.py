"""«Работа России» (trudvsem.ru) — открытый API opendata.trudvsem.ru, без ключа.

Полезен друзьям вне IT и digital: инженеры, учителя, медики, госсектор. Формат ответа взят из документации
открытых данных; из облачной среды разработки сайт недоступен — проверить на сервере:
`python -m app collect --source trudvsem --dry-run`.
"""

from __future__ import annotations

import logging
import re

from app import store
from app.context import Ctx
from app.models import Vacancy
from app.sources.base import CollectResult, save_vacancy
from app.sources.http import PoliteClient
from app.sources.registry import register

log = logging.getLogger(__name__)
API_URL = "https://opendata.trudvsem.ru/api/v1/vacancies"
PAGE = 100


def _clean(text) -> str:
    return re.sub(r"<[^>]+>", " ", str(text or "")).replace("&nbsp;", " ").strip()


def employment(item: dict) -> str:
    t = f"{item.get('employment') or ''} {item.get('schedule') or ''}".lower()
    if "стаж" in t:
        return "internship"
    if "частич" in t:
        return "part"
    if "полн" in t:
        return "full"
    return "unknown"


def work_format(item: dict) -> str:
    t = f"{item.get('schedule') or ''} {item.get('employment') or ''}".lower()
    return "remote" if "удал" in t or "дистанц" in t else "unknown"


def to_vacancy(item: dict) -> Vacancy:
    req = item.get("requirement") or {}
    parts = [_clean(item.get("duty"))]
    if req.get("experience") is not None:
        parts.append(f"Опыт (лет): {req.get('experience')}")
    if req.get("education"):
        parts.append(f"Образование: {req.get('education')}")
    if item.get("qualification"):
        parts.append(_clean(item.get("qualification")))
    s_from, s_to = item.get("salary_min") or None, item.get("salary_max") or None
    return Vacancy(
        title=str(item.get("job-name") or "").strip(),
        company=((item.get("company") or {}).get("name") or None),
        url=item.get("vac_url"),
        city=((item.get("region") or {}).get("name") or None),
        work_format=work_format(item), employment=employment(item),
        salary_from=int(s_from) if s_from else None, salary_to=int(s_to) if s_to else None,
        currency="RUR" if (s_from or s_to) else None, salary_text=item.get("salary") or None,
        published_at=item.get("creation-date"),
        description="\n".join(p for p in parts if p)[:6000] or None, source="trudvsem",
    )


@register("trudvsem")
def collect(ctx: Ctx, *, client: PoliteClient | None = None) -> CollectResult:
    res = CollectResult()
    cfg = ctx.cfg.trudvsem
    if not cfg.enabled or not cfg.keywords:
        return res
    run_id = store.start_run(ctx.conn, "trudvsem")
    own = client is None
    client = client or PoliteClient()
    try:
        for kw in cfg.keywords:
            offset = 0
            while offset * PAGE < cfg.max_per_query:
                try:
                    data = client.get(API_URL, params={"text": kw, "offset": offset, "limit": PAGE}).json()
                except Exception as exc:
                    res.errors.append(f"{kw}: {type(exc).__name__}: {str(exc)[:150]}")
                    break
                rows = ((data.get("results") or {}).get("vacancies")) or []
                for row in rows:
                    item = row.get("vacancy") or row
                    ref = str(item.get("id") or "")
                    res.fetched += 1
                    if not ref:
                        continue
                    raw_id = store.save_raw_item(ctx.conn, "trudvsem", ref, item)
                    if raw_id is None:
                        res.duplicates += 1
                        continue
                    v = to_vacancy(item)
                    if v.title:
                        save_vacancy(ctx.conn, v, raw_id, res)
                    store.mark_raw_processed(ctx.conn, raw_id)
                if len(rows) < PAGE:
                    break
                offset += 1
    finally:
        if own:
            client.close()
        store.finish_run(ctx.conn, run_id, items=res.fetched, errors=res.errors,
                         llm_calls=ctx.llm.usage.calls, llm_tokens=ctx.llm.usage.tokens)
    return res
