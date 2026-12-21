"""Загрузка config.yaml + .env с валидацией pydantic.

Секреты живут только в окружении (.env); в config.yaml их не пишем. Настройки поиска каждого
пользователя (запросы, город, сферы) хранятся в БД, а не здесь: config.yaml — общий для сервера.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app import ROOT


class ConfigError(Exception):
    """Понятная ошибка конфигурации: что не так и где поправить."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LLMModels(_Strict):
    cheap: str = "GigaChat-2"
    strong: str = "GigaChat-3-Ultra"   # письма и сборка профиля (как у Егора)
    strong_fallback: str = "GigaChat-2-Max"


class GigaChatSettings(_Strict):
    scope: str = "GIGACHAT_API_PERS"
    base_url: str | None = None
    auth_url: str | None = None
    ca_bundle_file: str | None = None   # корневой сертификат Минцифры; verify_ssl_certs=False не используем
    timeout: float = 60.0


class LLMConfig(_Strict):
    backend: Literal["gigachat", "fake"] = "gigachat"
    models: LLMModels = LLMModels()
    max_calls_per_run: int = 1500       # массовые вызовы (разбор постов, оценка) за один ежедневный прогон
    cache: bool = True
    temperature: float = 0.2
    gigachat: GigaChatSettings = GigaChatSettings()


class Schedule(_Strict):
    # Поиск раз в день (решение Егора 19.12.2026): сбор всех источников → оценка для каждого → карточки.
    daily_hour: int = Field(9, ge=0, le=23)
    daily_minute: int = Field(0, ge=0, le=59)
    weekly_digest: str = "0 19 * * 0"


class TelegramSources(_Strict):
    lookback_days: int = 3
    channels: list[str] = []            # заполняется из каталога по сферам пользователей
    prefilter_channels: list[str] = []  # широкие ленты: в LLM только посты со словами из keywords
    keywords: list[str] = []            # объединение ключевых слов всех пользователей


class SuperJobConfig(_Strict):
    """Официальный API SuperJob. Без SUPERJOB_API_KEY в .env источник молчит."""
    enabled: bool = True
    town: str = "Москва"
    also_remote: bool = True
    period_days: Literal[0, 1, 3, 7] = 1
    keywords: list[str] = []
    max_per_keyword: int = 50
    queries: list[dict] = []            # [{keyword, town?, remote?}] — план из профилей пользователей


class HHEmployer(_Strict):
    name: str
    id: int
    text: str | None = None
    track: int | None = None


class HHQuery(_Strict):
    """Один поиск на hh: строка запроса, регион, удалёнка, опыт. Собирается из профилей пользователей."""
    text: str
    area: int = 113
    remote: bool = False
    experience: list[str] = []


class HHSiteConfig(_Strict):
    """Поиск вакансий на hh.ru (выдача + страница вакансии)."""
    enabled: bool = True
    area: int = 113
    also_remote: bool = False
    keywords: list[str] = []
    employers: list[HHEmployer] = []
    queries: list[HHQuery] = []
    experience: list[Literal["noExperience", "between1And3", "between3And6", "moreThan6"]] = []
    search_period_days: Literal[1, 3, 7, 14, 30] = 1
    # Страницу вакансии грузим не в момент сбора, а перед оценкой — только для тех, кто прошёл быстрый
    # фильтр хотя бы у одного пользователя. Так запросов к hh в разы меньше.
    fetch_details: bool = False
    max_pages_per_query: int = 2        # по 50 вакансий: при сборе раз в сутки дальше почти всё старое
    delay_seconds: float = 10           # пауза между запросами к hh, как у Егора (13.12.2026); не убирать
    user_agent: str = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/131.0.0.0 Safari/537.36")


class TrudvsemConfig(_Strict):
    """Работа России — открытый API opendata.trudvsem.ru (без ключа)."""
    enabled: bool = True
    max_per_query: int = 100
    keywords: list[str] = []            # роли из планов пользователей


class CareerPage(_Strict):
    name: str
    url: str
    track: int | None = None
    mode: Literal["static", "js", "firecrawl"] = "static"
    selector: str | None = None


class FirecrawlConfig(_Strict):
    enabled: bool = False
    api_url: str = "http://127.0.0.1:3002"
    timeout_seconds: float = Field(90, gt=0, le=300)
    fallback: bool = True
    only_main_content: bool = False


class Rules(_Strict):
    unpaid_markers: list[str] = ["без оплаты", "неоплачиваем", "бесплатная стажировка", "волонтёр", "волонтер"]
    max_age_days: int = 21


class Scoring(_Strict):
    threshold: int = 70                 # карточка в бот
    maybe_from: int = 55                # «на грани» — по кнопке
    max_llm_per_user: int = 60          # сколько вакансий в день отдаём ИИ на оценку одному человеку
    max_cards_per_day: int = 10


class Access(_Strict):
    # approve — новый человек пишет /start, Егору приходит кнопка «Пустить»; open — без одобрения (не советую)
    mode: Literal["approve", "open"] = "approve"
    max_users: int = 30


class BotConfig(_Strict):
    quiet_hours: list[int] = [23, 8]


class CleanupConfig(_Strict):
    """Автоочистка места (app/cleanup.py). 0 — не чистить этот пункт."""
    enabled: bool = True
    hour: int = 4                       # раз в сутки, по timezone; до ежедневной копии базы в 04:30
    raw_keep_days: int = 14             # сырьё (страницы, посты, письма) после разбора
    llm_cache_days: int = 30            # кэш ответов ИИ
    runs_keep_days: int = 90            # журнал прогонов
    warn_free_gb: float = 3.0           # меньше свободного места — сообщение владельцу


class AppConfig(_Strict):
    db_path: str = "data/app.db"
    cleanup: CleanupConfig = CleanupConfig()
    users_dir: str = "data/users"       # data/users/<chat_id>/profile.md — в .gitignore
    catalog_path: str = "catalog/sources.yaml"
    timezone: str = "Europe/Moscow"
    llm: LLMConfig = LLMConfig()
    schedule: Schedule = Schedule()
    telegram: TelegramSources = TelegramSources()
    career_pages: list[CareerPage] = []
    firecrawl: FirecrawlConfig = FirecrawlConfig()
    superjob: SuperJobConfig = SuperJobConfig()
    hh_site: HHSiteConfig = HHSiteConfig()
    trudvsem: TrudvsemConfig = TrudvsemConfig()
    rules: Rules = Rules()
    scoring: Scoring = Scoring()
    access: Access = Access()
    bot: BotConfig = BotConfig()

    def path(self, rel: str) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else ROOT / p


class Secrets(BaseModel):
    """Секреты из окружения. repr не показывает значения."""

    model_config = ConfigDict(frozen=True)

    telegram_bot_token: str = Field("", repr=False)
    owner_chat_id: int | None = None      # Егор: одобряет новых людей, видит сбои
    gigachat_credentials: str = Field("", repr=False)
    superjob_api_key: str = Field("", repr=False)
    firecrawl_api_key: str = Field("", repr=False)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Secrets":
        e = os.environ if env is None else env
        raw_chat = (e.get("OWNER_CHAT_ID") or "").strip()
        try:
            chat = int(raw_chat) if raw_chat else None
        except ValueError as exc:
            raise ConfigError(f"OWNER_CHAT_ID в .env должен быть числом, сейчас: {raw_chat!r}") from exc
        return cls(
            telegram_bot_token=(e.get("TELEGRAM_BOT_TOKEN") or "").strip(),
            owner_chat_id=chat,
            gigachat_credentials=(e.get("GIGACHAT_CREDENTIALS") or "").strip(),
            superjob_api_key=(e.get("SUPERJOB_API_KEY") or "").strip(),
            firecrawl_api_key=(e.get("FIRECRAWL_API_KEY") or "").strip(),
        )


def load_config(path: str | Path | None = None) -> AppConfig:
    p = Path(path) if path else ROOT / "config.yaml"
    if not p.exists():
        raise ConfigError(f"Нет файла {p}. Скопируй config.example.yaml в config.yaml и поправь.")
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{p}: ошибка YAML: {exc}") from exc
    try:
        return AppConfig.model_validate(data)
    except ValidationError as exc:
        lines = [f"  - {'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in exc.errors()]
        raise ConfigError(f"{p}: конфиг не прошёл проверку:\n" + "\n".join(lines)) from exc


def load_secrets(env_file: str | Path | None = None) -> Secrets:
    load_dotenv(Path(env_file) if env_file else ROOT / ".env", override=False)
    return Secrets.from_env()
