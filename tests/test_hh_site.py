import httpx
import pytest

from app import ROOT, store
from app.config import HHQuery
from app.sources import hh_site, registry
from app.sources.http import PoliteClient

SERP = (ROOT / "tests/fixtures/hh_serp_synthetic.html").read_text(encoding="utf-8")
PAGE = (ROOT / "tests/fixtures/hh_vacancy_synthetic.html").read_text(encoding="utf-8")


def client(handler, seen=None):
    def h(req):
        if seen is not None:
            seen.append(req)
        return handler(req)
    return PoliteClient(delay=0, transport=httpx.MockTransport(h))


def normal(req):
    if req.url.path == "/search/vacancy":
        return httpx.Response(200, text=SERP)
    if req.url.path.startswith("/vacancy/"):
        return httpx.Response(200, text=PAGE)
    return httpx.Response(404)


@pytest.fixture
def hctx(ctx):
    ctx.cfg.hh_site.queries = [HHQuery(text="стратегия", area=2, experience=["noExperience"]),
                               HHQuery(text="стратегия", area=113, remote=True)]
    return ctx


def test_registered():
    assert registry.get("hh_site") and "hh_site" in registry.SOURCES


def test_parse_serp():
    items = hh_site.parse_serp(SERP)
    assert [i["id"] for i in items] == ["111222333", "444555666"]
    assert hh_site.parse_salary(items[0]["salary_text"]) == (90000, 120000, "RUR")


def test_collect_uses_user_queries_without_detail_pages(hctx):
    seen = []
    res = hh_site.collect(hctx, client=client(normal, seen))
    assert res.errors == [] and res.new_vacancies == 2
    searches = [r.url.params for r in seen if r.url.path == "/search/vacancy"]
    assert [p["area"] for p in searches] == ["2", "113"]
    assert searches[0].get_list("experience") == ["noExperience"] and "experience" not in searches[1]
    assert searches[1]["schedule"] == "remote" and searches[0]["search_period"] == "1"
    assert not [r for r in seen if r.url.path.startswith("/vacancy/")]  # страницы — лениво, перед оценкой


def test_load_details_fills_description_once(hctx):
    hh_site.collect(hctx, client=client(normal))
    row = hctx.conn.execute("SELECT * FROM vacancies WHERE url LIKE '%111222333'").fetchone()
    seen = []
    hh_site.load_details(hctx, row, client=client(normal, seen))
    row = store.get_vacancy(hctx.conn, row["id"])
    assert row["details_loaded"] == 1 and "финансовые модели" in row["description"]
    hh_site.load_details(hctx, row, client=client(normal, seen))
    assert len(seen) == 1


@pytest.mark.parametrize("resp", [httpx.Response(403, text="forbidden"),
                                  httpx.Response(200, text="<html>Подтвердите, что вы не робот (captcha)</html>")])
def test_access_error_is_reported(hctx, resp):
    res = hh_site.collect(hctx, client=client(lambda r: resp))
    assert res.errors


def test_nothing_to_search_does_nothing(ctx):
    seen = []
    hh_site.collect(ctx, client=client(normal, seen))
    assert seen == []
