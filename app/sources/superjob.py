"""SuperJob через официальный API (api.superjob.ru/2.0/vacancies/).

Ключ приложения — бесплатный, Егор регистрирует его сам на api.superjob.ru и кладёт в .env как SUPERJOB_API_KEY.
Без ключа источник ничего не делает. Запросы — вежливым клиентом (пауза между запросами, честный User-Agent).
Поисковые фразы — config.superjob.keywords; город — config.superjob.town, плюс отдельный проход «удалёнка».
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from html import unescape

from app import store
from app.context import Ctx
from app.models import Vacancy
from app.sources.base import CollectResult, save_vacancy
from app.sources.http import PoliteClient
from app.sources.registry import register

log = logging.getLogger(__name__)
API_URL = "https://api.superjob.ru/2.0/vacancies/"
PAGE_SIZE = 50
DESCRIPTION_MAX = 4000


def _strip_html(text: str | None) -> str:
    if not text:
        return ""
    text = re.sub(r"<br\s*/?>|</p>|</li>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in unescape(text).splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _title(obj: dict | None) -> str:
    return (obj or {}).get("title") or "" if isinstance(obj, dict) else ""


def work_format(item: dict) -> str:
    place = _title(item.get("place_of_work")).lower()
    if "удал" in place or "дом" in place:
        return "remote"
    if "разъезд" in place or "территории работодателя" in place:
        return "office"
    return "unknown"


def employment(item: dict) -> str:
    kind = _title(item.get("type_of_work")).lower()
    if "стаж" in kind or "практик" in kind:
        return "internship"
    if "частич" in kind or "неполн" in kind:
        return "part"
    if "полн" in kind:
        return "full"
    if "проект" in kind or "разов" in kind or "вахт" in kind:
        return "project"
    return "unknown"


def to_vacancy(item: dict) -> Vacancy:
    s_from = item.get("payment_from") or None
    s_to = item.get("payment_to") or None
    currency = (item.get("currency") or "rub").upper() if (s_from or s_to) else None
    if currency == "RUB":
        currency = "RUR"
    salary_text = None
    if s_from or s_to:
        salary_text = " – ".join(str(x) for x in (s_from, s_to) if x) + f" {item.get('currency') or 'rub'}"
    elif item.get("agreement"):
        salary_text = "по договорённости"
    published = None
    if item.get("date_published"):
        published = datetime.fromtimestamp(int(item["date_published"]), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    description = _strip_html(item.get("vacancyRichText")) or (item.get("candidat") or "")
    return Vacancy(
        title=(item.get("profession") or "").strip(),
        company=(item.get("firm_name") or "").strip() or None,
        url=item.get("link"),
        city=_title(item.get("town")) or None,
        work_format=work_format(item),
        employment=employment(item),
        salary_from=s_from,
        salary_to=s_to,
        currency=currency,
        salary_text=salary_text,
        published_at=published,
        description=description[:DESCRIPTION_MAX] or None,
        source="superjob",
    )


def _queries(cfg) -> list[dict]:
    out = []
    for q in cfg.queries:  # из планов пользователей: {keyword, town} или {keyword, remote: true}
        if q.get("remote"):
            out.append({"keyword": q["keyword"], "place_of_work": 2})  # 2 — удалённая работа
        else:
            out.append({"keyword": q["keyword"], "town": q.get("town") or cfg.town})
    for kw in cfg.keywords:
        out.append({"keyword": kw, "town": cfg.town})
        if cfg.also_remote:
            out.append({"keyword": kw, "place_of_work": 2})
    return out


@register("superjob")
def collect(ctx: Ctx, *, client: PoliteClient | None = None) -> CollectResult:
    res = CollectResult()
    sj = ctx.cfg.superjob
    key = ctx.secrets.superjob_api_key
    if not sj.enabled or not (sj.keywords or sj.queries):
        return res
    if not key:
        log.info("SuperJob: нет SUPERJOB_API_KEY в .env — источник пропущен")
        return res
    run_id = store.start_run(ctx.conn, "superjob")
    own_client = client is None
    client = client or PoliteClient()
    try:
        for q in _queries(sj):
            got = 0
            page = 0
            while got < sj.max_per_keyword:
                params = {**q, "period": sj.period_days, "count": PAGE_SIZE, "page": page}
                try:
                    data = client.get(API_URL, params=params, headers={"X-Api-App-Id": key}).json()
                except Exception as exc:
                    # текст ошибки без ключа: ключ передаётся заголовком, в URL его нет
                    res.errors.append(f"{q.get('keyword')}: {type(exc).__name__}: {exc}")
                    break
                objects = data.get("objects") or []
                for item in objects:
                    got += 1
                    res.fetched += 1
                    ref = str(item.get("id"))
                    raw_id = store.save_raw_item(ctx.conn, "superjob", ref, item)
                    if raw_id is None:
                        res.duplicates += 1
                        continue
                    try:
                        v = to_vacancy(item)
                    except Exception as exc:
                        res.errors.append(f"вакансия {ref}: {exc}")
                        continue
                    if v.title:
                        save_vacancy(ctx.conn, v, raw_id, res)
                    store.mark_raw_processed(ctx.conn, raw_id)
                if not data.get("more") or not objects:
                    break
                page += 1
    finally:
        if own_client:
            client.close()
        store.finish_run(ctx.conn, run_id, items=res.fetched, errors=res.errors,
                         llm_calls=ctx.llm.usage.calls, llm_tokens=ctx.llm.usage.tokens)
    return res
