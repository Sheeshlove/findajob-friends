"""Карьерные страницы компаний из config.career_pages (SPEC 5.3).

Раз в сутки: загрузить страницу, извлечь позиции (CSS-селектор, если задан, иначе LLM по очищенному тексту),
сравнить с прошлым снимком, новое → вакансии или radar (наборы с дедлайнами).
URL страниц утверждает Егор; список не выдумываем.
"""

from __future__ import annotations

import hashlib
import json
import logging
from urllib.parse import urljoin, urlsplit

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from app import store
from app.context import Ctx
from app.llm.base import LLMError
from app.models import ParsedPost, Vacancy
from app.prompts import load_prompt
from app.sources.base import CollectResult, save_vacancy
from app.sources import browser
from app.sources.http import PoliteClient
from app.sources.registry import register

log = logging.getLogger(__name__)
MAX_TEXT = 15000


def page_text(html: str) -> str:
    tree = HTMLParser(html)
    for tag in tree.css("script, style, noscript, svg, header, footer, nav"):
        tag.decompose()
    body = tree.body or tree.root
    lines = [ln.strip() for ln in body.text(separator="\n").splitlines()]
    return "\n".join(ln for ln in lines if ln)


def page_links(html: str, base_url: str) -> list[tuple[str, str]]:
    tree = HTMLParser(html)
    out = []
    for a in tree.css("a[href]"):
        text = a.text(strip=True)
        href = a.attributes.get("href") or ""
        if text and not href.startswith(("#", "mailto:", "tel:", "javascript:")):
            out.append((text, urljoin(base_url, href)))
    return out


def extract_by_selector(html: str, selector: str, base_url: str) -> list[dict]:
    tree = HTMLParser(html)
    items = []
    for node in tree.css(selector):
        a = node if node.tag == "a" else node.css_first("a[href]")
        title = node.text(separator=" ", strip=True)
        if not title:
            continue
        url = urljoin(base_url, a.attributes.get("href")) if a is not None and a.attributes.get("href") else None
        items.append({"type": "vacancy", "title": title[:200], "url": url})
    return items


def _item_key(item: dict) -> str:
    return hashlib.sha1(f"{item.get('title', '').strip().lower()}|{item.get('url') or ''}".encode()).hexdigest()[:16]


def extract_with_llm(ctx: Ctx, html: str, page) -> list[dict]:
    full_text, all_links = page_text(html), page_links(html, page.url)
    prompt = load_prompt("parse_post")
    # Длинная страница (Т-Банк): ответ ИИ со всеми позициями не влезает и обрезается. Тогда берём
    # верхнюю часть страницы — там самые свежие вакансии.
    for max_text, max_links in ((MAX_TEXT, 150), (MAX_TEXT // 3, 40)):
        links_block = "\n".join(f"- {t[:80]}: {u}" for t, u in all_links[:max_links])
        system, user = prompt.render(
            source=f"Карьерная страница: {page.name} ({page.url})",
            text=f"{full_text[:max_text]}\n\nСсылки на странице:\n{links_block}",
        )
        try:
            parsed = ctx.llm.complete_json(system, user, ParsedPost, tier="cheap", prompt_version=prompt.version)
        except LLMError as exc:
            if "обрезан" in str(exc) and max_text == MAX_TEXT:
                continue
            raise
        return [it.model_dump() for it in parsed.items]
    return []


def looks_empty(html: str, base_url: str) -> bool:
    """Без JavaScript у страницы почти нет текста и ссылок — список вакансий грузится скриптом."""
    return len(page_text(html)) < 500 or len(page_links(html, base_url)) < 10


def _firecrawl_html(firecrawl_client, page) -> str:
    if firecrawl_client is None:
        from app.sources.firecrawl import FirecrawlError
        raise FirecrawlError(
            "для mode: firecrawl включи firecrawl.enabled и укажи доступный Firecrawl API"
        )
    result = firecrawl_client.scrape(page.url)
    if not result.html:
        from app.sources.firecrawl import FirecrawlError
        raise FirecrawlError("Firecrawl не вернул HTML; карьерной странице нужен формат html")
    return result.html


def _page_has_content(html: str, page) -> bool:
    if page.selector:
        return bool(extract_by_selector(html, page.selector, page.url))
    return not looks_empty(html, page.url)


def fetch_page(
    client: PoliteClient,
    page,
    *,
    firecrawl_client=None,
    firecrawl_fallback: bool = False,
) -> str:
    """Получить HTML через HTTP/Playwright; Firecrawl — явно или как резервный backend."""
    if page.mode == "firecrawl":
        return _firecrawl_html(firecrawl_client, page)

    html = ""
    try:
        if page.mode == "js":
            log.info("%s: открываю в браузере (режим js)", page.name)
            client.wait(urlsplit(page.url).netloc)
            html = browser.render(page.url, client.user_agent)
        else:
            html = client.get(page.url).text
            if _page_has_content(html, page):
                return html
            if browser.available():
                log.info("%s: HTTP-страница пустая, открываю в браузере", page.name)
                client.wait(urlsplit(page.url).netloc)
                html = browser.render(page.url, client.user_agent)
                if _page_has_content(html, page):
                    return html
    except Exception:
        if firecrawl_fallback and firecrawl_client is not None:
            log.warning("%s: HTTP/Playwright не сработал, пробую Firecrawl", page.name, exc_info=True)
            return _firecrawl_html(firecrawl_client, page)
        raise

    if firecrawl_fallback and firecrawl_client is not None:
        log.info("%s: после HTTP/Playwright мало содержимого, пробую Firecrawl", page.name)
        return _firecrawl_html(firecrawl_client, page)
    return html


FAILED_KEY = "career_pages_failed"


def probe(
    page,
    client: PoliteClient,
    *,
    firecrawl_client=None,
    firecrawl_fallback: bool = False,
) -> str:
    """Проверка страницы без LLM: доступна ли, есть ли текст и ссылки."""
    try:
        html = fetch_page(
            client, page, firecrawl_client=firecrawl_client,
            firecrawl_fallback=firecrawl_fallback,
        )
    except Exception as exc:
        return f"✗ {type(exc).__name__}: {str(exc)[:160]}"
    text, links = page_text(html), page_links(html, page.url)
    if not looks_empty(html, page.url):
        if page.mode == "firecrawl":
            verdict = "✓ Firecrawl"
        elif page.mode == "js":
            verdict = "✓ через браузер"
        else:
            verdict = "✓"
        return f"{verdict}: текст {len(text)} симв., ссылок {len(links)}"
    return f"? мало содержимого: текст {len(text)} симв., ссылок {len(links)}"


@register("career_pages")
def collect(ctx: Ctx, *, client: PoliteClient | None = None, firecrawl_client=None) -> CollectResult:
    """Сбой отдельной страницы — не сбой источника: он попадает в список битых страниц (видно в /sources).
    Ошибкой прогона считается только случай, когда не открылась ни одна страница."""
    res = CollectResult()
    failed: dict[str, str] = {}
    run_id = store.start_run(ctx.conn, "career_pages")
    own_client = client is None
    client = client or PoliteClient()
    own_firecrawl = firecrawl_client is None and ctx.cfg.firecrawl.enabled
    if own_firecrawl:
        from app.sources.firecrawl import FirecrawlClient
        firecrawl_client = FirecrawlClient.from_config(ctx.cfg.firecrawl, ctx.secrets.firecrawl_api_key)
    try:
        for page in ctx.cfg.career_pages:
            try:
                html = fetch_page(
                    client, page, firecrawl_client=firecrawl_client,
                    firecrawl_fallback=ctx.cfg.firecrawl.enabled and ctx.cfg.firecrawl.fallback,
                )
                items = (extract_by_selector(html, page.selector, page.url) if page.selector
                         else extract_with_llm(ctx, html, page))
            except (LLMError, PermissionError, browser.BrowserUnavailable) as exc:
                failed[page.name] = str(exc)[:200]
                continue
            except Exception as exc:
                failed[page.name] = f"{type(exc).__name__}: {exc}"[:200]
                continue
            key = f"career_seen:{page.name}"
            seen = set(json.loads(store.kv_get(ctx.conn, key) or "[]"))
            first_run = not seen
            current = {_item_key(it): it for it in items}
            res.fetched += len(items)
            for k, it in current.items():
                if k in seen:
                    continue
                raw_id = store.save_raw_item(ctx.conn, "career_page", f"{page.url}#{k}", it)
                if it.get("type") == "radar":
                    if store.upsert_radar(ctx.conn, org=page.name, title=it["title"], url=it.get("url") or page.url,
                                          kind="internship_program", deadline=it.get("deadline"),
                                          deadline_text=it.get("summary")):
                        res.radar += 1
                else:
                    v = Vacancy(title=it["title"], company=it.get("company") or page.name,
                                url=it.get("url") or page.url, city=it.get("city"),
                                work_format=it.get("work_format") or "unknown",
                                employment=it.get("employment") or "unknown",
                                salary_text=it.get("salary_text"), description=it.get("summary"),
                                source="career_page")
                    save_vacancy(ctx.conn, v, raw_id, res)
                if raw_id:
                    store.mark_raw_processed(ctx.conn, raw_id)
            store.kv_set(ctx.conn, key, json.dumps(sorted(seen | set(current))))
            if first_run:
                log.info("%s: первый снимок, позиций %s", page.name, len(current))
    finally:
        if own_client:
            client.close()
        if own_firecrawl and firecrawl_client is not None:
            firecrawl_client.close()
        store.kv_set(ctx.conn, FAILED_KEY, json.dumps(failed, ensure_ascii=False))
        if failed:
            log.warning("Карьерные страницы с ошибкой: %s", failed)
            if len(failed) == len(ctx.cfg.career_pages):
                res.errors += [f"{k}: {v}" for k, v in failed.items()]
        store.finish_run(ctx.conn, run_id, items=res.fetched, errors=res.errors,
                         llm_calls=ctx.llm.usage.calls, llm_tokens=ctx.llm.usage.tokens)
    return res
