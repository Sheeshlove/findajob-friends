import json

from app import store
from app.models import SearchPlan
from app.onboarding import questions as Q
from app.onboarding import tests as T
from app.onboarding.resume_text import UnsupportedFile, extract_text
from app import profiles


def all_answers(test, value):
    return {T.key(test, n): str(value) for n in range(len(test.items))}


def test_questions_unique_and_ordered():
    ids = [q.id for q in Q.QUESTIONS]
    assert len(ids) == len(set(ids)) and Q.next_question(set()).id == "name"
    assert Q.next_question(set(ids)) is None


def test_big5_reverse_scoring():
    ans = all_answers(T.BIG5, 5)
    s = T.score_likert(T.BIG5, ans)
    # у каждой шкалы есть обратные пункты: «5» везде даёт не максимум
    assert all(4 <= v <= 20 for v in s.values()) and s["O"] == 5 + 1 + 1 + 1
    assert "Открытость опыту" in T.summary(T.BIG5, ans)


def test_riasec_code():
    ans = {T.key(T.RIASEC, n): ("5" if it.scale in "AES" else "1") for n, it in enumerate(T.RIASEC.items)}
    assert set(T.summary(T.RIASEC, ans).rsplit("код ", 1)[1][:3]) == set("AES")


def test_anchors_scale_1_10():
    ans = {T.key(T.ANCHORS, n): ("5" if it.scale == "AU" else "1") for n, it in enumerate(T.ANCHORS.items)}
    s = T.summary(T.ANCHORS, ans)
    assert "автономия 10.0" in s and "менеджмент 1.0" in s


def test_type_letters():
    ans = {T.key(T.TYPE, n): ("0" if it.scale in ("EI", "TF") else "1") for n, it in enumerate(T.TYPE.items)}
    assert "ENTP" in T.summary(T.TYPE, ans)


def test_text_results_and_skip():
    assert T.next_item(T.BIG5, {T.text_key(T.BIG5): "O 80%"}) is None
    assert T.summary(T.BIG5, {T.text_key(T.BIG5): "O 80%"}).endswith("O 80%")
    assert T.summary(T.BIG5, {T.skipped_key(T.BIG5): "1"}) is None
    assert T.next_item(T.BIG5, {T.key(T.BIG5, 0): "3"}) == 1


def test_extract_text_txt_and_docx():
    import io
    import zipfile
    assert extract_text("cv.txt", "Опыт:  Ромашка\n\n\n\nроль".encode()) == "Опыт: Ромашка\n\nроль"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", "<w:document><w:p><w:t>Иван</w:t></w:p><w:p><w:t>Аналитик</w:t></w:p></w:document>")
    assert extract_text("cv.docx", buf.getvalue()) == "Иван\nАналитик"
    try:
        extract_text("cv.jpg", b"x")
    except UnsupportedFile:
        pass
    else:
        raise AssertionError


def test_build_profile_saves_file_and_cleans_plan(ctx):
    store.create_user(ctx.conn, 7, username="ivan", name="Иван", status="approved")
    store.set_answer(ctx.conn, 7, "q:name", "Иван Петров")
    store.set_answer(ctx.conn, 7, "q:experience", "Ромашка, стажёр-маркетолог, 2025, 3 запуска")
    for n in range(len(T.BIG5.items)):
        store.set_answer(ctx.conn, 7, T.key(T.BIG5, n), "4")
    ctx.llm.responses.append(json.dumps({
        "profile_md": "# Профиль кандидата: Иван Петров\n## 4. Опыт работы\nРомашка",
        "plan": {"roles": ["Маркетолог"], "hh_queries": ["маркетолог"], "keywords": ["Маркетинг "],
                 "stop_words": ["курьер"], "spheres": ["marketing", "выдуманная"], "hh_area": 2},
        "gaps": ["нет цифр"]}, ensure_ascii=False))
    out = profiles.build(ctx, 7)
    sent = ctx.llm.requests[0]["user"]
    assert "Ромашка, стажёр-маркетолог" in sent and "Big Five" in sent and "marketing —" in sent
    assert profiles.load_profile(ctx, 7).startswith("# Профиль кандидата: Иван Петров")
    plan = profiles.load_plan(store.get_user(ctx.conn, 7))
    assert plan.spheres == ["marketing"] and plan.keywords == ["маркетинг"] and out.gaps == ["нет цифр"]
    assert "Маркетолог" in profiles.plan_text(plan, ctx.catalog)


def test_delete_user_data(ctx):
    store.create_user(ctx.conn, 8, username="a", name="А", status="active")
    store.set_answer(ctx.conn, 8, "q:name", "А")
    profiles.save_profile(ctx, 8, "x")
    store.update_user(ctx.conn, 8, plan=SearchPlan().model_dump_json())
    store.delete_user_data(ctx.conn, 8)
    profiles.delete_files(ctx, 8)
    u = store.get_user(ctx.conn, 8)
    assert u["status"] == "deleted" and u["plan"] is None and store.answers(ctx.conn, 8) == {}
    assert profiles.load_profile(ctx, 8) == ""
