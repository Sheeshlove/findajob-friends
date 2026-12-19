"""Сопроводительное письмо по profile.md человека (по кнопке в карточке)."""

from __future__ import annotations

from app import store
from app.context import Ctx
from app.models import LetterOut
from app.pipeline.matching import vacancy_text
from app.prompts import load_prompt

STYLES = {"business": "деловой", "warm": "тёплый", "short": "короткий"}


def style_from_answer(text: str | None) -> str:
    t = (text or "").lower()
    if "корот" in t:
        return "short"
    if "тёпл" in t or "тепл" in t or "жив" in t:
        return "warm"
    return "business"


def write_letter(ctx: Ctx, chat_id: int, match_row, profile: str, *, style: str = "business",
                 comment: str | None = None) -> LetterOut:
    prompt = load_prompt("letter")
    min_c, max_c = (300, 600) if style == "short" else (900, 1500)
    system, user = prompt.render(
        style=style, comment=f"Пожелание к этой версии: {comment}" if comment else "",
        profile=profile[:14000], vacancy=vacancy_text(match_row), min_chars=min_c, max_chars=max_c)
    out = ctx.llm.complete_json(system, user, LetterOut, tier="strong", prompt_version=prompt.version)
    store.save_letter(ctx.conn, chat_id, match_row["vacancy_id"], style=style, text=out.text,
                      review={"concerns": out.concerns, "questions": out.questions,
                              "missing_facts": out.missing_facts},
                      model=ctx.llm.last_model or "", comment=comment)
    return out
