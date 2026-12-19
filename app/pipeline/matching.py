"""Подбор для каждого человека: новые вакансии пула → правила → (страница hh) → оценка ИИ по его profile.md."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from app import store
from app.context import Ctx
from app.llm.base import LLMError, LLMLimitError, LLMRefusal
from app.models import MatchOut, SearchPlan
from app.prompts import load_prompt

log = logging.getLogger(__name__)
_WORD = re.compile(r"[\wё]+", re.I)


@dataclass
class MatchStats:
    seen: int = 0
    filtered: int = 0
    scored: int = 0
    good: int = 0
    errors: list[str] = field(default_factory=list)


def _norm(s: str | None) -> str:
    return (s or "").lower().replace("ё", "е")


def rule_filter(row, plan: SearchPlan, unpaid_markers: list[str]) -> str | None:
    """Дешёвый фильтр до ИИ. Возвращает причину отсева или None."""
    title = _norm(row["title"])
    words = _WORD.findall(title)
    for stop in plan.stop_words:
        s = _norm(stop).strip()
        if s and any(w.startswith(s) for w in words):
            return f"стоп-слово «{stop}» в названии"
    text = f"{title} {_norm(row['description'])}"
    if any(_norm(m) in text for m in unpaid_markers):
        return "без оплаты"
    if plan.keywords and not any(_norm(k) in text for k in plan.keywords):
        return "нет ключевых слов профиля"
    if plan.salary_min and row["salary_to"] and row["currency"] in (None, "RUR", "RUB") \
            and row["salary_to"] < plan.salary_min * 0.8:
        return f"зарплата до {row['salary_to']} ниже минимума"
    return None


def vacancy_text(row) -> str:
    parts = [f"Название: {row['title']}", f"Компания: {row['company'] or 'не указана'}"]
    if row["city"]:
        parts.append(f"Город: {row['city']}")
    parts.append(f"Формат: {row['work_format']}; занятость: {row['employment']}")
    if row["salary_text"]:
        parts.append(f"Зарплата: {row['salary_text']}")
    parts.append(f"Описание:\n{(row['description'] or '')[:5000]}")
    return "\n".join(parts)


def score_one(ctx: Ctx, profile: str, row) -> MatchOut:
    prompt = load_prompt("match")
    system, user = prompt.render(profile=profile[:14000], vacancy=vacancy_text(row))
    return ctx.llm.complete_json(system, user, MatchOut, tier="cheap", prompt_version=prompt.version)


def match_user(ctx: Ctx, chat_id: int, plan: SearchPlan, profile: str, *, details_loader=None) -> MatchStats:
    """Оценивает для человека новые вакансии пула. details_loader(row) — догрузка страницы hh перед оценкой."""
    st = MatchStats()
    user = store.get_user(ctx.conn, chat_id)
    rows = store.new_vacancies_for(ctx.conn, chat_id, 0, ctx.cfg.rules.max_age_days)
    budget = ctx.cfg.scoring.max_llm_per_user
    candidates = []
    for row in rows:
        st.seen += 1
        reason = rule_filter(row, plan, ctx.cfg.rules.unpaid_markers)
        if reason:
            store.save_filtered(ctx.conn, chat_id, row["id"], reason)
            st.filtered += 1
        else:
            candidates.append(row)
    # Свежие сначала; что не влезло в дневной бюджет — оценим завтра (в matches их нет, так что вернутся)
    candidates.sort(key=lambda r: r["id"], reverse=True)
    for row in candidates[:budget]:
        try:
            if details_loader is not None:
                details_loader(row)
                row = store.get_vacancy(ctx.conn, row["id"])
            res = score_one(ctx, profile, row)
        except LLMLimitError:
            st.errors.append("лимит ИИ за прогон")
            break
        except LLMRefusal as exc:
            store.save_filtered(ctx.conn, chat_id, row["id"], f"ИИ отказался: {exc}"[:200])
            continue
        except LLMError as exc:
            st.errors.append(str(exc)[:200])
            break
        except Exception as exc:  # hh показал капчу и т. п. — без страницы оцениваем завтра
            st.errors.append(f"{type(exc).__name__}: {str(exc)[:150]}")
            break
        store.save_match(ctx.conn, chat_id, row["id"], res.score, res.model_dump())
        st.scored += 1
        if res.score >= ctx.cfg.scoring.threshold:
            st.good += 1
    if user is not None and rows:
        store.update_user(ctx.conn, chat_id, last_matched_id=max(r["id"] for r in rows))
    return st
