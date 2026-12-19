import json

from app import store
from app.models import SearchPlan, Vacancy
from app.pipeline.matching import match_user, rule_filter


def add(ctx, title, desc="", **kw):
    return store.upsert_vacancy(ctx.conn, Vacancy(title=title, company=kw.pop("company", title), description=desc,
                                                   source=kw.pop("source", "tg_public"), **kw)).vacancy_id


PLAN = SearchPlan(keywords=["маркет"], stop_words=["курьер"], salary_min=100000)


def test_rule_filter(ctx):
    rows = [store.get_vacancy(ctx.conn, add(ctx, t, d, **kw)) for t, d, kw in [
        ("Курьер-маркетолог", "", {}), ("Маркетолог", "без оплаты", {}), ("Юрист", "договоры", {}),
        ("Маркетолог", "бренд", {"company": "Б", "salary_to": 50000}), ("Маркетолог-аналитик", "", {"company": "В"})]]
    reasons = [rule_filter(r, PLAN, ["без оплаты"]) for r in rows]
    assert reasons[0].startswith("стоп-слово") and reasons[1] == "без оплаты"
    assert reasons[2] == "нет ключевых слов профиля" and "ниже минимума" in reasons[3] and reasons[4] is None


def test_match_user_scores_once_per_user(ctx):
    for chat in (1, 2):
        store.create_user(ctx.conn, chat, username=None, name=str(chat), status="active")
    add(ctx, "Маркетолог", "запуски")
    add(ctx, "Курьер", "доставка")
    ctx.llm.responses += [json.dumps({"score": 82, "one_line": "подходит", "reasons": ["запуски"], "risks": []},
                                     ensure_ascii=False)] * 2
    loaded = []
    st = match_user(ctx, 1, PLAN, "профиль", details_loader=loaded.append)
    assert (st.seen, st.filtered, st.scored, st.good) == (2, 1, 1, 1) and len(loaded) == 1
    assert "профиль" in ctx.llm.requests[0]["user"] and "Маркетолог" in ctx.llm.requests[0]["user"]
    again = match_user(ctx, 1, PLAN, "профиль")
    assert again.seen == 0
    other = match_user(ctx, 2, PLAN, "профиль 2")  # у другого человека — своя оценка
    assert other.scored == 1
    m = store.unsent_matches(ctx.conn, 1, 70, 10)
    assert len(m) == 1 and m[0]["title"] == "Маркетолог"
    store.mark_sent(ctx.conn, m[0]["id"])
    assert store.unsent_matches(ctx.conn, 1, 70, 10) == [] and store.sent_today(ctx.conn, 1) == 1


def test_budget_leaves_rest_for_tomorrow(ctx):
    store.create_user(ctx.conn, 1, username=None, name="1", status="active")
    ctx.cfg.scoring.max_llm_per_user = 1
    add(ctx, "Маркетолог 1", "x", company="A")
    add(ctx, "Маркетолог 2", "x", company="B")
    ctx.llm.responses += [json.dumps({"score": 60})] * 2
    assert match_user(ctx, 1, PLAN, "п").scored == 1
    assert match_user(ctx, 1, PLAN, "п").scored == 1


def test_letter_uses_profile(ctx):
    from app.pipeline.letters import style_from_answer, write_letter
    store.create_user(ctx.conn, 1, username=None, name="1", status="active")
    vid = add(ctx, "Маркетолог", "запуски")
    mid = store.save_match(ctx.conn, 1, vid, 80, {"score": 80})
    ctx.llm.responses.append(json.dumps({"text": "Здравствуйте!\nПисьмо", "concerns": [], "missing_facts": ["цифры"]},
                                        ensure_ascii=False))
    out = write_letter(ctx, 1, store.get_match(ctx.conn, mid), "МОЙ ПРОФИЛЬ", style="warm")
    assert out.text.startswith("Здравствуйте") and "МОЙ ПРОФИЛЬ" in ctx.llm.requests[0]["user"]
    assert store.latest_letter(ctx.conn, 1, vid)["style"] == "warm"
    assert style_from_answer("Очень короткие") == "short" and style_from_answer("Тёплые, живые") == "warm"
