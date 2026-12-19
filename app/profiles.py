"""profile.md и план поиска каждого пользователя: сборка из анкеты (ИИ), правка словами, хранение.

profile.md лежит в data/users/<chat_id>/profile.md (data/ в .gitignore), план — в users.plan (JSON).
"""

from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path

from app import store
from app.catalog import Catalog
from app.context import Ctx
from app.models import ProfileBuildOut, SearchPlan
from app.onboarding import questions, tests
from app.prompts import load_prompt


def user_dir(ctx: Ctx, chat_id: int) -> Path:
    return ctx.cfg.path(ctx.cfg.users_dir) / str(chat_id)


def profile_path(ctx: Ctx, chat_id: int) -> Path:
    return user_dir(ctx, chat_id) / "profile.md"


def load_profile(ctx: Ctx, chat_id: int) -> str:
    p = profile_path(ctx, chat_id)
    return p.read_text(encoding="utf-8") if p.exists() else ""


def save_profile(ctx: Ctx, chat_id: int, text: str) -> Path:
    p = profile_path(ctx, chat_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():  # прошлая версия рядом — на случай неудачной правки
        shutil.copyfile(p, p.with_suffix(".prev.md"))
    p.write_text(text, encoding="utf-8")
    return p


def delete_files(ctx: Ctx, chat_id: int) -> None:
    shutil.rmtree(user_dir(ctx, chat_id), ignore_errors=True)


def load_plan(row) -> SearchPlan | None:
    if row is None or not row["plan"]:
        return None
    return SearchPlan.model_validate_json(row["plan"])


def answers_text(ans: dict[str, str]) -> str:
    out = []
    for q in questions.QUESTIONS:
        v = ans.get(f"q:{q.id}")
        if v:
            out.append(f"### {q.text}\n{v}")
    return "\n\n".join(out) or "(анкета пустая)"


def tests_text(ans: dict[str, str]) -> str:
    lines = [s for t in tests.TESTS if (s := tests.summary(t, ans))]
    return "\n".join(f"- {s}" for s in lines) or "(опросники не пройдены)"


def spheres_text(catalog: Catalog) -> str:
    return "\n".join(f"- {sid} — {s.title}" for sid, s in catalog.spheres.items())


def _clean_plan(plan: SearchPlan, catalog: Catalog) -> SearchPlan:
    """ИИ мог выдумать сферу — оставляем только существующие; пустые строки убираем."""
    spheres = catalog.known(plan.spheres) if catalog.spheres else plan.spheres
    return plan.model_copy(update={
        "spheres": list(dict.fromkeys(spheres)),
        "roles": [r for r in plan.roles if r.strip()][:10],
        "hh_queries": [q for q in plan.hh_queries if q.strip()][:10],
        "keywords": [k.strip().lower() for k in plan.keywords if k.strip()][:40],
        "stop_words": [w.strip().lower() for w in plan.stop_words if w.strip()][:40],
    })


def build(ctx: Ctx, chat_id: int) -> ProfileBuildOut:
    ans = store.answers(ctx.conn, chat_id)
    prompt = load_prompt("build_profile")
    system, user = prompt.render(today=date.today().strftime("%d.%m.%Y"), spheres=spheres_text(ctx.catalog),
                                 answers=answers_text(ans), tests=tests_text(ans))
    out = ctx.llm.complete_json(system, user, ProfileBuildOut, tier="strong", prompt_version=prompt.version)
    return _store(ctx, chat_id, out)


def revise(ctx: Ctx, chat_id: int, request: str) -> ProfileBuildOut:
    row = store.get_user(ctx.conn, chat_id)
    plan = load_plan(row) or SearchPlan()
    prompt = load_prompt("revise_profile")
    system, user = prompt.render(spheres=spheres_text(ctx.catalog), profile=load_profile(ctx, chat_id),
                                 plan=plan.model_dump_json(indent=1), request=request[:3000])
    out = ctx.llm.complete_json(system, user, ProfileBuildOut, tier="strong", prompt_version=prompt.version)
    return _store(ctx, chat_id, out)


def _store(ctx: Ctx, chat_id: int, out: ProfileBuildOut) -> ProfileBuildOut:
    plan = _clean_plan(out.plan, ctx.catalog)
    save_profile(ctx, chat_id, out.profile_md)
    store.update_user(ctx.conn, chat_id, plan=plan.model_dump_json())
    return out.model_copy(update={"plan": plan})


def plan_text(plan: SearchPlan, catalog: Catalog) -> str:
    sph = ", ".join(catalog.spheres[s].title if s in catalog.spheres else s for s in plan.spheres) or "—"
    where = plan.city or "вся Россия"
    fmt = ", ".join(filter(None, ["удалёнка ок" if plan.remote_ok else "", "готов(а) к переезду" if plan.relocation_ok else ""]))
    sal = f"от {plan.salary_min:,} ₽".replace(",", " ") if plan.salary_min else "не задана"
    return (f"Роли: {', '.join(plan.roles) or '—'}\n"
            f"Запросы на hh: {'; '.join(plan.hh_queries) or '—'}\n"
            f"Сферы (каналы и сайты): {sph}\n"
            f"Где: {where}{', ' + fmt if fmt else ''}\n"
            f"Зарплата: {sal}\n"
            f"Не показывать, если в названии: {', '.join(plan.stop_words) or '—'}")


def dump_json(plan: SearchPlan) -> str:
    return json.dumps(plan.model_dump(), ensure_ascii=False, indent=1)
