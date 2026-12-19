import httpx

from app.sources import trudvsem
from app.sources.http import PoliteClient

ITEM = {"id": "abc-1", "job-name": "Инженер-технолог", "company": {"name": "Завод"}, "region": {"name": "Пермский край"},
        "salary_min": 60000, "salary_max": 90000, "vac_url": "https://trudvsem.ru/vacancy/card/1/abc-1",
        "employment": "Полная занятость", "schedule": "Полный рабочий день", "duty": "<p>Технология</p>",
        "requirement": {"education": "Высшее", "experience": 1}, "creation-date": "2026-12-18"}


def test_to_vacancy():
    v = trudvsem.to_vacancy(ITEM)
    assert v.title == "Инженер-технолог" and v.company == "Завод" and v.salary_from == 60000
    assert v.employment == "full" and "Технология" in v.description and "Опыт (лет): 1" in v.description


def test_collect_dedups(ctx):
    ctx.cfg.trudvsem.keywords = ["инженер"]
    seen = []

    def h(req):
        seen.append(req)
        return httpx.Response(200, json={"status": "200", "results": {"vacancies": [{"vacancy": ITEM}]}})
    c = PoliteClient(delay=0, transport=httpx.MockTransport(h))
    assert trudvsem.collect(ctx, client=c).new_vacancies == 1
    assert trudvsem.collect(ctx, client=c).new_vacancies == 0
    assert seen[0].url.params["text"] == "инженер"
