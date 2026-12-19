import json

import pytest

from app import store
from app.bot.handlers import Service
from app.models import Vacancy
from app.onboarding import questions as Q
from app.onboarding import tests as T


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text, kw.get("reply_markup")))
        return type("M", (), {"message_id": len(self.sent)})()

    async def send_document(self, chat_id, doc, **kw):
        self.sent.append((chat_id, f"[файл {doc.filename}]", None))


@pytest.fixture
def svc(ctx):
    return Service(ctx, FakeBot())


async def test_onboarding_goes_questions_tests_profile(svc, ctx):
    store.create_user(ctx.conn, 5, username="u", name="U", status="approved")
    await svc.ask_next(5)
    assert store.get_user(ctx.conn, 5)["step"] == "q:name" and "Вопрос 1 из" in svc.bot.sent[-1][1]
    for q in Q.QUESTIONS:
        store.set_answer(ctx.conn, 5, f"q:{q.id}", "ответ")
    await svc.ask_next(5)
    assert store.get_user(ctx.conn, 5)["step"] == "ti:riasec" and "Опросник 1 из 4" in svc.bot.sent[-1][1]
    for t in T.TESTS:
        store.set_answer(ctx.conn, 5, T.skipped_key(t), "1")
    ctx.llm.responses.append(json.dumps({"profile_md": "# Профиль", "plan": {"roles": ["Юрист"], "spheres": ["legal"]},
                                         "gaps": []}, ensure_ascii=False))
    await svc.ask_next(5)
    texts = [t for _, t, _ in svc.bot.sent]
    assert "[файл profile.md]" in texts and any("План поиска" in t for t in texts)
    assert store.get_user(ctx.conn, 5)["step"] == "review"


async def test_build_failure_keeps_answers(svc, ctx):
    store.create_user(ctx.conn, 6, username=None, name="X", status="approved")
    ctx.llm.responses += ["не json", "опять не json"]
    await svc.build_profile(6)
    assert store.get_user(ctx.conn, 6)["step"] == "build_failed" and "/start" in svc.bot.sent[-1][1]


async def test_deliver_daily_caps_cards(svc, ctx):
    store.create_user(ctx.conn, 9, username=None, name="X", status="active")
    ctx.cfg.scoring.max_cards_per_day = 2
    for i, score in enumerate([90, 80, 75, 60]):
        vid = store.upsert_vacancy(ctx.conn, Vacancy(title=f"Роль {i}", company=f"К{i}", url=f"https://x.ru/{i}",
                                                     source="hh_site")).vacancy_id
        store.save_match(ctx.conn, 9, vid, score, {"score": score, "one_line": "ок"})
    await svc.deliver_daily(9)
    cards_sent = [t for _, t, _ in svc.bot.sent if "/100" in t]
    assert len(cards_sent) == 2 and cards_sent[0].startswith("90/100")
    assert "Ещё 1" in svc.bot.sent[-1][1] and "На грани: 1" in svc.bot.sent[-1][1]


def test_routers_build(svc):
    from aiogram import Dispatcher
    from app.bot.handlers import build_owner_router, build_router
    dp = Dispatcher()
    dp.include_router(build_owner_router(svc, runner=None))
    dp.include_router(build_router(svc))


def test_daily_collect_with_no_users_touches_nothing(ctx, monkeypatch):
    from app import daily
    from app.sources import registry
    called = {}
    for name in registry.SOURCES:
        registry._load()
        monkeypatch.setitem(registry.COLLECTORS, name, lambda c, n=name: called.setdefault(n, c.cfg) and None
                            or __import__("app.sources.base", fromlist=["x"]).CollectResult())
    assert daily.run_daily(ctx).sources == {} and not called  # никого нет — ничего не собираем
    from app.models import SearchPlan
    store.create_user(ctx.conn, 3, username=None, name="X", status="active")
    store.update_user(ctx.conn, 3, plan=SearchPlan(spheres=["design"]).model_dump_json())
    from app import profiles
    profiles.save_profile(ctx, 3, "# Профиль")
    rep = daily.run_daily(ctx)
    assert set(rep.sources) == set(registry.SOURCES) and 3 in rep.users
    cfg = called["tg_public"]
    assert "designhunters" in cfg.telegram.channels and any("h.careers" in p.url for p in cfg.career_pages)
