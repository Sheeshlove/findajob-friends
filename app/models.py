"""Pydantic-модели: нормализованная вакансия и схемы ответов LLM."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

WorkFormat = Literal["office", "hybrid", "remote", "unknown"]
Employment = Literal["full", "part", "internship", "project", "unknown"]
Source = Literal["hh_site", "tg_public", "career_page", "superjob", "trudvsem"]


class Vacancy(BaseModel):
    title: str
    company: str | None = None
    url: str | None = None
    city: str | None = None
    work_format: WorkFormat = "unknown"
    employment: Employment = "unknown"
    salary_from: int | None = None
    salary_to: int | None = None
    currency: str | None = None
    salary_text: str | None = None
    published_at: str | None = None
    description: str | None = None
    source: Source
    post_url: str | None = None


# --- разбор постов и страниц ---

class ParsedItem(BaseModel):
    type: Literal["vacancy", "radar"]
    title: str
    company: str | None = None
    url: str | None = None
    city: str | None = None
    work_format: Literal["office", "hybrid", "remote"] | None = None
    employment: Literal["full", "part", "internship", "project"] | None = None
    salary_text: str | None = None
    deadline: str | None = None
    summary: str | None = None


class ParsedPost(BaseModel):
    items: list[ParsedItem] = Field(default_factory=list)


class Ping(BaseModel):
    ok: bool


# --- профиль пользователя ---

class SearchPlan(BaseModel):
    """Что и где искать человеку. Собирает ИИ из анкеты; человек может поправить словами."""

    roles: list[str] = Field(default_factory=list)          # 3–8 названий ролей, как их пишут в вакансиях
    hh_queries: list[str] = Field(default_factory=list)     # 3–8 запросов на языке hh: OR, AND, NOT, кавычки
    keywords: list[str] = Field(default_factory=list)       # 10–30 слов/корней для быстрого фильтра
    stop_words: list[str] = Field(default_factory=list)     # начала слов в названии, которые точно не подходят
    spheres: list[str] = Field(default_factory=list)        # id сфер из каталога
    city: str | None = None
    hh_area: int = 113                                       # 1 — Москва, 2 — СПб, 113 — вся Россия
    remote_ok: bool = True
    relocation_ok: bool = False
    experience: list[Literal["noExperience", "between1And3", "between3And6", "moreThan6"]] = Field(
        default_factory=list)
    salary_min: int | None = None                            # на руки, ₽ в месяц
    employment: list[Literal["full", "part", "internship", "project"]] = Field(default_factory=list)


class ProfileBuildOut(BaseModel):
    profile_md: str
    plan: SearchPlan
    gaps: list[str] = Field(default_factory=list)            # чего не хватает в анкете для хороших писем


# --- оценка и письма ---

class MatchOut(BaseModel):
    """Оценка вакансии под конкретного человека по его profile.md."""

    score: int = Field(ge=0, le=100)
    one_line: str = ""
    reasons: list[str] = Field(default_factory=list)   # до 3, со ссылкой на факты профиля
    risks: list[str] = Field(default_factory=list)     # до 2
    level_fit: Literal["ok", "too_senior", "too_junior", "unknown"] = "unknown"
    location_fit: Literal["ok", "bad", "unknown"] = "unknown"


class LetterOut(BaseModel):
    concerns: list[str] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
    text: str
    used_facts: list[str] = Field(default_factory=list)
    missing_facts: list[str] = Field(default_factory=list)
    language: Literal["ru", "en"] = "ru"
