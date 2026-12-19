import json

import httpx
import pytest

from app import ROOT, store
from app.config import CareerPage, load_config
from app.context import Ctx
from app.llm.fake import FakeLLM
from app.sources import career_pages, registry, tg_public
from app.sources.http import PoliteClient

MODELS = {"cheap": "m-cheap", "strong": "m-strong"}
TME = (ROOT / "tests/fixtures/tme_channel_synthetic.html").read_text(encoding="utf-8")


def client_for(routes: dict[str, tuple[int, str]], calls: list | None = None) -> PoliteClient:
    def handler(req: httpx.Request):
        if calls is not None:
            calls.append(str(req.url))
        for prefix, (code, body) in routes.items():
            if str(req.url).startswith(prefix):
                return httpx.Response(code, text=body)
        return httpx.Response(404, text="")
    return PoliteClient(delay=0, transport=httpx.MockTransport(handler))


def test_registry_has_implemented_sources():
    assert all(registry.get(s) for s in ("tg_public", "career_pages", "hh_site", "superjob", "trudvsem"))


def test_parse_channel_page():
    posts = tg_public.parse_channel_page(TME)
    assert [p.post_id for p in posts] == [101, 103]  # фото без подписи пропущено
    p = posts[0]
    assert p.channel == "jobs_spb" and "\n" in p.text and "СПб, гибрид" in p.text
    assert p.links == ["https://example.com/jobs/1?utm_source=tg"]
    assert p.url == "https://t.me/jobs_spb/101" and p.published_at.year == 2026


def test_http_client_requests_pages_without_robots_or_waits():
    paths = []
    c = PoliteClient(delay=0, transport=httpx.MockTransport(
        lambda r: paths.append(r.url.path) or httpx.Response(200, text="ok")))
    c.get("https://a.ru/1")
    c.get("https://a.ru/2")
    assert paths == ["/1", "/2"]
    c.close()


def test_tg_collect_end_to_end(ctx):
    ctx.cfg.telegram.channels = ["@jobs_spb"]
    ctx.cfg.telegram.lookback_days = 10_000
    ctx.llm.responses += [
        json.dumps({"items": [{"type": "vacancy", "title": "Стажёр-аналитик", "company": None, "url": None,
                               "city": "Санкт-Петербург", "work_format": "hybrid", "employment": "internship",
                               "salary_text": None, "deadline": None, "summary": "Стратегия, 30 ч/нед"}]},
                   ensure_ascii=False),
        json.dumps({"items": [{"type": "radar", "title": "Акселератор для студентов", "company": "Accel",
                               "deadline": "2026-12-20", "summary": "заявки до 20 декабря"}]}, ensure_ascii=False),
    ]
    calls = []
    res = tg_public.collect(ctx, client=client_for({"https://t.me/s/jobs_spb": (200, TME)}, calls))
    assert res.errors == [] and res.new_vacancies == 1 and res.radar == 1
    v = ctx.conn.execute("SELECT * FROM vacancies").fetchone()
    assert v["url"] == "https://example.com/jobs/1" and v["source"] == "tg_public"
    assert v["post_url"] == "https://t.me/jobs_spb/101"
    assert store.kv_get(ctx.conn, "tg_last:jobs_spb") == "103"
    # второй прогон: новых постов нет, LLM не вызывается
    calls_before = ctx.llm.usage.calls
    res2 = tg_public.collect(ctx, client=client_for({"https://t.me/s/jobs_spb": (200, TME)}))
    assert res2.new_vacancies == 0 and ctx.llm.usage.calls == calls_before


def test_tg_llm_failure_does_not_skip_post(ctx):
    ctx.cfg.telegram.channels = ["jobs_spb"]
    ctx.cfg.telegram.lookback_days = 10_000
    ctx.llm.responses += ["мусор", "снова мусор"]
    res = tg_public.collect(ctx, client=client_for({"https://t.me/s/jobs_spb": (200, TME)}))
    assert res.errors and store.kv_get(ctx.conn, "tg_last:jobs_spb") is None
    assert store.raw_pending_id(ctx.conn, "tg_public", "jobs_spb/101") is not None


CAREER = """<html><body><nav>меню</nav><ul class="jobs">
<li class="job"><a href="/vacancy/strategy-intern">Стажёр в стратегию</a></li>
<li class="job"><a href="/vacancy/analyst">Аналитик</a></li></ul>
<script>var x=1</script></body></html>"""


def test_career_page_selector_and_snapshot(ctx):
    ctx.cfg.career_pages = [CareerPage(name="Ромашка", url="https://romashka.ru/careers", track=3,
                                       selector="li.job")]
    routes = {"https://romashka.ru/robots.txt": (200, "User-agent: *\nAllow: /"),
              "https://romashka.ru/careers": (200, CAREER)}
    res = career_pages.collect(ctx, client=client_for(routes))
    assert res.new_vacancies == 2 and res.errors == []
    urls = {r[0] for r in ctx.conn.execute("SELECT url FROM vacancies")}
    assert "https://romashka.ru/vacancy/strategy-intern" in urls
    assert career_pages.collect(ctx, client=client_for(routes)).new_vacancies == 0


def test_career_page_fetches_without_robots_check(ctx):
    ctx.cfg.career_pages = [CareerPage(name="Страница", url="https://closed.ru/jobs", selector="li"),
                            CareerPage(name="Упала", url="https://down.ru/jobs", selector="li")]
    routes = {"https://closed.ru/robots.txt": (200, "User-agent: *\\nDisallow: /"),
              "https://closed.ru/jobs": (200, CAREER), "https://down.ru/jobs": (500, "")}
    calls = []
    res = career_pages.collect(ctx, client=client_for(routes, calls))
    assert res.errors == [] and res.new_vacancies == 2
    assert "https://closed.ru/jobs" in calls and not any("robots.txt" in u for u in calls)
    failed = json.loads(store.kv_get(ctx.conn, "career_pages_failed"))
    assert set(failed) == {"Упала"}


def test_career_page_llm_mode(ctx):
    ctx.cfg.career_pages = [CareerPage(name="Strategy Partners", url="https://sp.ru/career")]
    ctx.llm.responses.append(json.dumps({"items": [
        {"type": "radar", "title": "Набор стажёров", "url": "https://sp.ru/intern", "deadline": "2027-02-25"},
        {"type": "vacancy", "title": "Аналитик", "url": "https://sp.ru/a"}]}, ensure_ascii=False))
    res = career_pages.collect(ctx, client=client_for({"https://sp.ru/career": (200, CAREER)}))
    assert res.radar == 1 and res.new_vacancies == 1
    sent = ctx.llm.requests[0]["user"]
    assert "Стажёр в стратегию" in sent and "var x" not in sent and "https://sp.ru/vacancy/analyst" in sent


def test_page_text_strips_scripts():
    assert "var x" not in career_pages.page_text(CAREER)


def test_tg_prefilter_skips_llm_for_broad_channel(ctx):
    ctx.cfg.telegram.channels = ["jobs_spb"]
    ctx.cfg.telegram.prefilter_channels = ["@jobs_spb"]
    ctx.cfg.telegram.keywords = ["слово-которого-нет-в-постах"]
    ctx.cfg.telegram.lookback_days = 10_000
    res = tg_public.collect(ctx, client=client_for({"https://t.me/s/jobs_spb": (200, TME)}))
    assert res.errors == [] and ctx.llm.usage.calls == 0
    assert store.kv_get(ctx.conn, "tg_last:jobs_spb") == "103"


def test_tg_llm_limit_is_not_an_error(ctx):
    ctx.cfg.telegram.channels = ["jobs_spb", "other"]
    ctx.cfg.telegram.prefilter_channels = []
    ctx.cfg.telegram.lookback_days = 10_000
    ctx.llm.max_calls_per_run = 0
    calls = []
    res = tg_public.collect(ctx, client=client_for({"https://t.me/s/": (200, TME)}, calls))
    assert res.errors == [] and store.kv_get(ctx.conn, "tg_last:jobs_spb") is None
    assert not any("/s/other" in c for c in calls)  # после лимита каналы дальше не обходим


