"""hh.ru: поиск вакансий и загрузка страниц вакансий с сайта."""

from __future__ import annotations

import logging
import re

import httpx
from selectolax.lexbor import LexborHTMLParser as HTMLParser

from app import store
from app.context import Ctx
from app.models import Vacancy
from app.sources.base import CollectResult, save_vacancy
from app.sources.http import PoliteClient
from app.sources.registry import register

log = logging.getLogger(__name__)
SEARCH_URL = "https://hh.ru/search/vacancy"
DESCRIPTION_MAX = 6000


class HHBlocked(Exception):
    """hh вернул CAPTCHA или отказал в доступе к странице."""


def _text(node, sel: str) -> str | None:
    el = node.css_first(sel)
    if el is None:
        return None
    t = re.sub(r"\s+", " ", el.text(separator=" ")).strip()
    return t or None


def is_blocked(html: str, url: str = "") -> bool:
    low = html[:20000].lower()
    return "captcha" in url.lower() or ('data-qa="vacancy-serp__vacancy"' not in html
                                        and ("captcha" in low or "подтвердите, что вы не робот" in low))


def parse_salary(text: str | None) -> tuple[int | None, int | None, str | None]:
    if not text:
        return None, None, None
    t = text.replace("\xa0", " ").replace(" ", " ")
    currency = "RUR" if ("₽" in t or "руб" in t) else "USD" if "$" in t else "EUR" if "€" in t else None
    nums = [int(n.replace(" ", "")) for n in re.findall(r"\d[\d ]*\d|\d", t)]
    low = t.lower()
    if "от" in low and "до" in low and len(nums) >= 2:
        return nums[0], nums[1], currency
    if "от" in low and nums:
        return nums[0], None, currency
    if "до" in low and nums:
        return None, nums[0], currency
    if len(nums) >= 2:
        return nums[0], nums[1], currency
    return (nums[0], nums[0], currency) if nums else (None, None, currency)


def work_format(text: str) -> str:
    low = text.lower()
    if "удал" in low or "remote" in low:
        return "remote"
    if "гибрид" in low:
        return "hybrid"
    return "unknown"


def parse_serp(html: str) -> list[dict]:
    tree = HTMLParser(html)
    out = []
    for card in tree.css('[data-qa="vacancy-serp__vacancy"]'):
        a = card.css_first('a[data-qa="serp-item__title"]') or card.css_first('[data-qa="serp-item__title"] a')
        if a is None:
            continue
        href = a.attributes.get("href") or ""
        m = re.search(r"/vacancy/(\d+)", href)
        if not m:
            continue
        salary_text = _text(card, '[data-qa="vacancy-serp__vacancy-compensation"]')
        if salary_text is None:  # data-qa у зарплаты бывает не всегда — ищем по знаку рубля
            for el in card.css("span, div"):
                t = el.text(strip=True)
                if "₽" in t and len(t) < 60:
                    salary_text = t
                    break
        address = _text(card, '[data-qa="vacancy-serp__vacancy-address"]') or ""
        labels = " ".join(el.text(separator=" ") for el in card.css('[data-qa^="vacancy-label"]'))
        out.append({
            "id": m.group(1),
            "title": re.sub(r"\s+", " ", a.text(separator=" ")).strip(),
            "url": f"https://hh.ru/vacancy/{m.group(1)}",
            "company": _text(card, '[data-qa="vacancy-serp__vacancy-employer"]'),
            "address": address or None,
            "salary_text": salary_text,
            "labels": labels.strip() or None,
            "snippet": " ".join(filter(None, [
                _text(card, '[data-qa="vacancy-serp__vacancy_snippet_responsibility"]'),
                _text(card, '[data-qa="vacancy-serp__vacancy_snippet_requirement"]')])) or None,
        })
    return out


def parse_vacancy_page(html: str) -> dict:
    tree = HTMLParser(html)
    desc = tree.css_first('[data-qa="vacancy-description"]')
    description = None
    if desc is not None:
        lines = [ln.strip() for ln in desc.text(separator="\n").splitlines()]
        description = "\n".join(ln for ln in lines if ln)[:DESCRIPTION_MAX]
    return {
        "description": description,
        "experience": _text(tree, '[data-qa="vacancy-experience"]'),
        "employment": _text(tree, '[data-qa="vacancy-view-employment-mode"]') or _text(tree, '[data-qa="common-employment-text"]'),
        "work_format": _text(tree, '[data-qa="work-formats-text"]'),
    }


def employment(text: str | None) -> str:
    low = (text or "").lower()
    if "стаж" in low:
        return "internship"
    if "частич" in low:
        return "part"
    if "проект" in low:
        return "project"
    if "полн" in low:
        return "full"
    return "unknown"


def to_vacancy(item: dict, details: dict | None = None) -> Vacancy:
    details = details or {}
    s_from, s_to, cur = parse_salary(item.get("salary_text"))
    addr = item.get("address") or ""
    city = addr.split(",")[0].strip() or None
    fmt_text = " ".join(filter(None, [item.get("labels"), details.get("work_format"), addr]))
    desc = details.get("description") or item.get("snippet")
    if details.get("experience"):
        desc = f"Опыт: {details['experience']}\n{desc or ''}".strip()
    return Vacancy(
        title=item["title"], company=item.get("company"), url=item["url"], city=city,
        work_format=work_format(fmt_text), employment=employment(details.get("employment") or item.get("title")),
        salary_from=s_from, salary_to=s_to, currency=cur, salary_text=item.get("salary_text"),
        description=desc, source="hh_site",
    )


def _queries(cfg) -> list[dict]:
    """Запросы из планов пользователей (cfg.queries) и ручные из config.yaml (keywords, employers)."""
    out = []
    base = {"search_period": cfg.search_period_days, "order_by": "publication_time", "items_on_page": 50}
    for q in cfg.queries:
        item = {**base, "text": q.text, "area": q.area}
        exp = q.experience or cfg.experience
        if exp:
            item["experience"] = list(exp)
        if q.remote:
            item["schedule"] = "remote"
        out.append(item)
    for kw in cfg.keywords:
        item = {**base, "text": kw, "area": cfg.area}
        if cfg.experience:
            item["experience"] = list(cfg.experience)
        out.append(item)
        if cfg.also_remote:
            out.append({**item, "area": 113, "schedule": "remote"})
    for emp in cfg.employers:
        q = {**base, "employer_id": emp.id, "area": 113}
        if cfg.experience:
            q["experience"] = list(cfg.experience)
        if emp.text:
            q["text"] = emp.text
        out.append(q)
    return out


def _get(client: PoliteClient, url: str, params=None) -> str:
    try:
        r = client.get(url, params=params)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (403, 429):
            raise HHBlocked(f"hh ответил {exc.response.status_code}") from exc
        raise
    if is_blocked(r.text, str(r.url)):
        raise HHBlocked("hh показал капчу")
    return r.text




def load_details(ctx: Ctx, row, *, client: PoliteClient | None = None) -> None:
    """Полное описание вакансии hh перед оценкой (сбор берёт только выдачу). Ошибка — оцениваем по сниппету."""
    if row["source"] != "hh_site" or row["details_loaded"] or not row["url"]:
        return
    own = client is None
    client = client or PoliteClient(delay=ctx.cfg.hh_site.delay_seconds, user_agent=ctx.cfg.hh_site.user_agent)
    try:
        d = parse_vacancy_page(_get(client, row["url"]))
        desc = d.get("description")
        if desc and d.get("experience"):
            desc = f"Опыт: {d['experience']}\n{desc}"
        store.set_details(ctx.conn, row["id"], desc, employment=employment(d.get("employment")),
                          work_format=work_format(d.get("work_format") or ""))
    except HHBlocked:
        raise
    except Exception as exc:
        log.info("hh: страница вакансии %s не открылась: %s", row["url"], exc)
        store.set_details(ctx.conn, row["id"], None)
    finally:
        if own:
            client.close()


@register("hh_site")
def collect(ctx: Ctx, *, client: PoliteClient | None = None) -> CollectResult:
    res = CollectResult()
    cfg = ctx.cfg.hh_site
    if not cfg.enabled or not (cfg.queries or cfg.keywords or cfg.employers):
        return res
    run_id = store.start_run(ctx.conn, "hh_site")
    own_client = client is None
    client = client or PoliteClient(delay=cfg.delay_seconds, user_agent=cfg.user_agent)
    try:
        for q in _queries(cfg):
            page = 0
            while page < cfg.max_pages_per_query:
                html = _get(client, SEARCH_URL, params={**q, "page": page})
                items = parse_serp(html)
                for it in items:
                    res.fetched += 1
                    raw_id = store.save_raw_item(ctx.conn, "hh_site", it["id"], it)
                    if raw_id is None:
                        continue  # уже видели
                    details = None
                    if cfg.fetch_details:
                        try:
                            details = parse_vacancy_page(_get(client, it["url"]))
                        except HHBlocked:
                            raise
                        except Exception as exc:
                            log.info("hh: страница вакансии %s не открылась: %s", it["id"], exc)
                    save_vacancy(ctx.conn, to_vacancy(it, details), raw_id, res)
                    store.mark_raw_processed(ctx.conn, raw_id)
                if len(items) < 50:
                    break
                page += 1
    except HHBlocked as exc:
        res.errors.append(str(exc))
    except PermissionError as exc:
        res.errors.append(str(exc))
    except Exception as exc:
        res.errors.append(f"{type(exc).__name__}: {str(exc)[:200]}")
    finally:
        if own_client:
            client.close()
        store.finish_run(ctx.conn, run_id, items=res.fetched, errors=res.errors,
                         llm_calls=ctx.llm.usage.calls, llm_tokens=ctx.llm.usage.tokens)
    return res
