"""Тексты и кнопки карточек вакансий."""

from __future__ import annotations

import json
from html import escape

from aiogram.types import InlineKeyboardButton as B
from aiogram.types import InlineKeyboardMarkup

FORMAT = {"remote": "удалёнка", "hybrid": "гибрид", "office": "офис"}
EMPLOYMENT = {"internship": "стажировка", "part": "частичная", "project": "проект", "full": "полная"}
SOURCE = {"hh_site": "hh.ru", "tg_public": "Telegram", "career_page": "сайт", "superjob": "SuperJob",
          "trudvsem": "Работа России"}


def card_text(m) -> str:
    res = json.loads(m["result"] or "{}")
    head = f"<b>{escape(m['title'])}</b>"
    if m["company"]:
        head += f" — {escape(m['company'])}"
    meta = [x for x in (m["city"], FORMAT.get(m["work_format"]), EMPLOYMENT.get(m["employment"]),
                        m["salary_text"]) if x]
    lines = [f"{m['score']}/100 · {head}"]
    if meta:
        lines.append(escape(" · ".join(meta)))
    if res.get("one_line"):
        lines.append(f"\n{escape(res['one_line'])}")
    for r in res.get("reasons", [])[:3]:
        lines.append(f"✓ {escape(r)}")
    for r in res.get("risks", [])[:2]:
        lines.append(f"⚠ {escape(r)}")
    lines.append(f"\n<i>{SOURCE.get(m['source'], m['source'])}</i>")
    return "\n".join(lines)


def card_keyboard(m) -> InlineKeyboardMarkup:
    rows = []
    url = m["url"] if (m["url"] or "").startswith("http") else m["post_url"]
    if url:
        rows.append([B(text="🔗 Открыть", url=url)])
    rows.append([B(text="✉️ Письмо", callback_data=f"l:{m['id']}:0")])
    rows.append([B(text="✅ Откликнулся", callback_data=f"d:{m['id']}:applied"),
                 B(text="❌ Не то", callback_data=f"d:{m['id']}:skipped"),
                 B(text="⏰ Позже", callback_data=f"d:{m['id']}:later")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def letter_keyboard(match_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [B(text="Деловое", callback_data=f"l:{match_id}:business"),
         B(text="Тёплое", callback_data=f"l:{match_id}:warm"),
         B(text="Короткое", callback_data=f"l:{match_id}:short")],
        [B(text="✏️ Переписать с пожеланием", callback_data=f"lc:{match_id}")],
    ])


def letter_text(out) -> str:
    parts = [escape(out.text)]
    if out.concerns:
        parts.append("\n<b>Что смущает:</b>\n" + "\n".join(f"• {escape(c)}" for c in out.concerns))
    if out.questions:
        parts.append("<b>Что спросить у рекрутера:</b>\n" + "\n".join(f"• {escape(q)}" for q in out.questions))
    if out.missing_facts:
        parts.append("<i>Не хватило фактов в профиле: " + escape("; ".join(out.missing_facts)) + "</i>")
    return "\n".join(parts)
