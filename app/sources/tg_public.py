"""Публичные Telegram-каналы через веб-превью https://t.me/s/<channel> (SPEC 5.2).

Аккаунт Telegram не нужен. Храним last_post_id на канал (kv), берём только новые посты;
при первом запуске — посты за telegram.lookback_days. Каждый пост → LLM-экстрактор prompts/parse_post.md.

ВНИМАНИЕ: разметка t.me/s проверена по известной структуре виджета, а не по живой странице
(из среды разработки t.me недоступен). На этапе 6 прогнать `collect --source tg_public --dry-run`
на сервере и сверить 20 постов глазами.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from app import store
from app.context import Ctx
from app.llm.base import LLMError, LLMLimitError, LLMRefusal
from app.models import ParsedPost, Vacancy
from app.prompts import load_prompt
from app.sources.base import CollectResult, save_vacancy
from app.sources import skiplist
from app.sources.http import PoliteClient
from app.sources.registry import register

log = logging.getLogger(__name__)
FAILED_KEY = "tg_channels_failed"
SKIP_KEY = "tg_channels_skip"
MAX_PAGES = 5
MIN_POST_CHARS = 60


@dataclass
class Post:
    channel: str
    post_id: int
    text: str
    links: list[str]
    published_at: datetime | None

    @property
    def url(self) -> str:
        return f"https://t.me/{self.channel}/{self.post_id}"


def parse_channel_page(html: str) -> list[Post]:
    tree = HTMLParser(html)
    posts = []
    for node in tree.css("div.tgme_widget_message[data-post]"):
        data_post = node.attributes.get("data-post") or ""
        m = re.match(r"^([\w\d_]+)/(\d+)$", data_post)
        if not m:
            continue
        text_node = node.css_first("div.tgme_widget_message_text")
        if text_node is None:
            continue  # фото/стикер без подписи
        for br in text_node.css("br"):
            br.replace_with("\n")
        text = text_node.text(separator="", strip=False).strip()
        links = [a.attributes.get("href") for a in text_node.css("a[href]")]
        links = [h for h in links if h and h.startswith("http")]
        when = None
        t = node.css_first("a.tgme_widget_message_date time[datetime]") or node.css_first("time[datetime]")
        if t is not None:
            try:
                when = datetime.fromisoformat(t.attributes["datetime"]).astimezone(timezone.utc)
            except (ValueError, KeyError):
                pass
        posts.append(Post(m.group(1), int(m.group(2)), text, links, when))
    return posts


class ChannelUnreadable(Exception):
    """У канала нет веб-превью t.me/s (закрытый, чат, удалён) — бот его не прочитает."""


VACANCY_HINTS = ("ваканс", "стажир", "стажёр", "стажер", "ищем", "требуется", "обязанност", "зарплат", "₽",
                 "откликнуться", "резюме", "#vacancy", "#job", "intern")


def probe_channel(client: PoliteClient, channel: str) -> str:
    """Проверка канала без LLM: читается ли, когда последний пост, какая доля постов похожа на вакансии."""
    channel = channel.lstrip("@").strip()
    try:
        page = parse_channel_page(client.get(f"https://t.me/s/{channel}").text)
    except Exception as exc:
        return f"✗ {type(exc).__name__}: {str(exc)[:100]}"
    if not page:
        return "✗ нет веб-превью (закрытый канал, чат или удалён)"
    last = max((p.published_at for p in page if p.published_at), default=None)
    share = sum(any(h in p.text.lower() for h in VACANCY_HINTS) for p in page) / len(page)
    age = (datetime.now(timezone.utc) - last).days if last else None
    mark = "✓" if share >= 0.3 and age is not None and age <= 30 else "?"
    when = f"последний пост {age} дн. назад" if age is not None else "дата неизвестна"
    return f"{mark} {when}, похожи на вакансии {share:.0%} из {len(page)} постов"


def fetch_new_posts(client: PoliteClient, channel: str, last_id: int | None, lookback_days: int) -> list[Post]:
    """Листает t.me/s/<channel>?before=… назад, пока не дойдёт до last_id или до lookback."""
    since = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    out: dict[int, Post] = {}
    before = None
    for _ in range(MAX_PAGES):
        url = f"https://t.me/s/{channel}" + (f"?before={before}" if before else "")
        page = parse_channel_page(client.get(url).text)
        if not page:
            if before is None:
                raise ChannelUnreadable("нет веб-превью t.me/s (закрытый канал, чат или удалён)")
            break
        stop = False
        for p in page:
            if last_id is not None and p.post_id <= last_id:
                stop = True
                continue
            if last_id is None and p.published_at and p.published_at < since:
                stop = True
                continue
            out[p.post_id] = p
        oldest = min(p.post_id for p in page)
        if stop or oldest <= 1:
            break
        before = oldest
    return [out[k] for k in sorted(out)]


def passes_prefilter(ctx: Ctx, channel: str, text: str) -> bool:
    tg = ctx.cfg.telegram
    if channel not in {c.lstrip("@").strip() for c in tg.prefilter_channels} or not tg.keywords:
        return True
    low = text.lower()
    return any(k.lower() in low for k in tg.keywords)


def http_url(u: str | None) -> str | None:
    """ИИ иногда отдаёт «t.me/hr», «@hr» или «null» вместо ссылки — кнопка в Telegram требует http(s)."""
    u = (u or "").strip()
    if u.startswith(("http://", "https://")):
        return u
    if re.match(r"^(?:t\.me|telegram\.me|hh\.ru|[\w-]+\.hh\.ru|forms\.gle|docs\.google\.com|forms\.yandex\.ru)/", u):
        return "https://" + u
    return None


_TG_HOST = re.compile(r"^https?://(?:www\.)?(?:t\.me|telegram\.me)/", re.I)
_TG_POST = re.compile(r"^https?://(?:www\.)?(?:t\.me|telegram\.me)/(?:s/)?[A-Za-z][\w]{3,}/\d+/?(?:\?.*)?$", re.I)


def is_specific_link(u: str | None) -> bool:
    """Ссылка ведёт на саму вакансию: внешний сайт/форма или конкретный пост в Telegram.

    Ссылки на канал целиком (t.me/jobs), на чат или профиль рекрутера кнопкой «Открыть» не годятся:
    Егор попадает в ленту канала, а не на пост (жалоба 12.12.2026). Рекрутер и так виден в «Контактах».
    """
    if not u or not u.startswith(("http://", "https://")):
        return False
    return not _TG_HOST.match(u) or bool(_TG_POST.match(u))


def pick_url(llm_url: str | None, post: "Post", single: bool) -> str:
    cands = [http_url(llm_url)] + (list(post.links) if single else [])
    for u in cands:
        if is_specific_link(u):
            return u
    return post.url


def process_post(ctx: Ctx, post: Post, res: CollectResult) -> None:
    ref = f"{post.channel}/{post.post_id}"
    raw_id = store.save_raw_item(ctx.conn, "tg_public", ref,
                                 {"text": post.text, "links": post.links,
                                  "published_at": post.published_at.isoformat() if post.published_at else None})
    if raw_id is None:
        raw_id = store.raw_pending_id(ctx.conn, "tg_public", ref)
        if raw_id is None:
            return  # уже обработан
    res.fetched += 1
    if len(post.text) < MIN_POST_CHARS or not passes_prefilter(ctx, post.channel, post.text):
        store.mark_raw_processed(ctx.conn, raw_id)
        return
    prompt = load_prompt("parse_post")
    system, user = prompt.render(source=f"Telegram-канал @{post.channel}", text=post.text[:6000])
    parsed = ctx.llm.complete_json(system, user, ParsedPost, tier="cheap", prompt_version=prompt.version)
    for it in parsed.items:
        url = pick_url(it.url, post, single=len(parsed.items) == 1)
        if it.type == "radar":
            if store.upsert_radar(ctx.conn, org=it.company, title=it.title, url=url,
                                  kind="internship_program", deadline=it.deadline,
                                  deadline_text=it.summary):
                res.radar += 1
            continue
        v = Vacancy(title=it.title, company=it.company, url=url, city=it.city,
                    work_format=it.work_format or "unknown", employment=it.employment or "unknown",
                    salary_text=it.salary_text, description=f"{it.summary or ''}\n\n{post.text}".strip(),
                    published_at=post.published_at.isoformat() if post.published_at else None,
                    source="tg_public", post_url=post.url)
        save_vacancy(ctx.conn, v, raw_id, res)
    store.mark_raw_processed(ctx.conn, raw_id)


@register("tg_public")
def collect(ctx: Ctx, *, client: PoliteClient | None = None) -> CollectResult:
    res = CollectResult()
    run_id = store.start_run(ctx.conn, "tg_public")
    own_client = client is None
    client = client or PoliteClient()
    try:
        limit_hit = False
        failed: dict[str, str] = {}
        skip = skiplist.skipped(ctx.conn, SKIP_KEY)
        checked: set[str] = set()
        for channel in ctx.cfg.telegram.channels:
            if limit_hit:
                break
            channel = channel.lstrip("@").strip()
            if channel in skip:
                failed[channel] = skip[channel]  # не дёргаем неделю, но в /sources показываем
                continue
            checked.add(channel)
            key = f"tg_last:{channel}"
            last = store.kv_get(ctx.conn, key)
            try:
                posts = fetch_new_posts(client, channel, int(last) if last else None, ctx.cfg.telegram.lookback_days)
            except Exception as exc:
                failed[channel] = str(exc)[:150] if isinstance(exc, ChannelUnreadable) else \
                    f"{type(exc).__name__}: {str(exc)[:150]}"
                continue
            for post in posts:
                try:
                    process_post(ctx, post, res)
                except LLMLimitError:
                    log.info("Лимит LLM за прогон исчерпан на @%s — остальное в следующий прогон", channel)
                    limit_hit = True
                    break
                except LLMRefusal as exc:  # фильтр GigaChat: повтор не поможет — пост пропускаем
                    log.info("@%s/%s пропущен: %s", channel, post.post_id, exc)
                except LLMError as exc:
                    res.errors.append(f"@{channel}/{post.post_id}: {exc}")
                    break  # не двигаем last_id дальше необработанного поста
                store.kv_set(ctx.conn, key, str(post.post_id))
        # отдельный нечитаемый канал — не сбой источника: он попадает в список в /sources
        store.kv_set(ctx.conn, FAILED_KEY, json.dumps(failed, ensure_ascii=False))
        skiplist.update(ctx.conn, SKIP_KEY, failed, checked)
        if failed and len(failed) == len(ctx.cfg.telegram.channels):
            res.errors += [f"@{k}: {v}" for k, v in failed.items()]
        elif failed:
            log.warning("Каналы не читаются: %s", failed)
    finally:
        if own_client:
            client.close()
        store.finish_run(ctx.conn, run_id, items=res.fetched, errors=res.errors,
                         llm_calls=ctx.llm.usage.calls, llm_tokens=ctx.llm.usage.tokens)
    return res
