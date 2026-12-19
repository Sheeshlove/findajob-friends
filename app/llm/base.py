"""Сменный LLM-слой (SPEC, раздел 6).

Бэкенд реализует только `_complete_text` (один запрос → текст ответа).
Всё общее — здесь: выбор модели по tier, JSON по pydantic-схеме, один повтор при
невалидном ответе, кэш по хэшу (prompt_version + вход), лимит вызовов и учёт токенов.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Literal, TypeVar

from pydantic import BaseModel, ValidationError

log = logging.getLogger(__name__)

Tier = Literal["cheap", "strong"]
T = TypeVar("T", bound=BaseModel)


_ONE_STREAM = threading.Lock()
_TOO_MANY = re.compile(r"\b429\b|Too Many Requests|RateLimit", re.I)
RETRY_429_SECONDS = 5.0


class LLMError(Exception):
    """Бэкенд недоступен, лимит исчерпан или ответ так и не стал валидным JSON."""


class LLMLimitError(LLMError):
    """Исчерпан лимит вызовов за прогон: не сбой, остаток обработаем в следующий прогон."""


class LLMRefusal(LLMError):
    """Модель отказалась отвечать на этот текст или вернула ответ, который SDK не разобрал.
    Повтор того же текста не поможет — такой пост/страницу пропускаем."""


@dataclass
class Usage:
    calls: int = 0          # все вызовы
    cheap_calls: int = 0    # массовые (разбор, оценка) — на них лимит за прогон
    tokens: int = 0
    cache_hits: int = 0


@dataclass
class TextResult:
    text: str
    tokens: int = 0


_REFUSAL = re.compile(r"генеративные языковые модели|не могу (?:помочь|ответить)|к сожалению", re.IGNORECASE)
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def extract_json(text: str) -> str:
    """Достаёт JSON-объект из ответа: срезает ```-обёртку и текст вокруг фигурных скобок."""
    t = _FENCE.sub("", text.strip())
    start, end = t.find("{"), t.rfind("}")
    if start != -1 and end > start:
        return t[start : end + 1]
    return t


@dataclass
class LLM:
    """База для бэкендов. Подклассы переопределяют `name` и `_complete_text`."""

    models: dict[str, str]
    max_calls_per_run: int = 400
    temperature: float = 0.2
    cache_conn: sqlite3.Connection | None = None
    usage: Usage = field(default_factory=Usage)
    name: str = "base"
    fallback_models: dict[str, str] = field(default_factory=dict)  # tier → запасная модель
    last_model: str = ""

    # --- что реализует бэкенд ---
    def _one_stream(self, system: str, user: str, *, model: str, schema: dict) -> TextResult:
        """По одному запросу за раз на весь процесс: у Freemium GigaChat один поток, параллельный запрос
        (письмо по кнопке во время сбора) получил бы 429. На 429 ждём и пробуем ещё дважды."""
        for attempt in range(3):
            with _ONE_STREAM:
                try:
                    return self._complete_text(system, user, model=model, schema=schema)
                except Exception as exc:
                    if attempt == 2 or not _TOO_MANY.search(f"{type(exc).__name__} {exc}"):
                        raise
            time.sleep(RETRY_429_SECONDS * (attempt + 1))
        raise AssertionError("unreachable")

    def _complete_text(self, system: str, user: str, *, model: str, schema: dict) -> TextResult:
        raise NotImplementedError

    # --- общий интерфейс ---
    def model_for(self, tier: Tier) -> str:
        m = self.models.get(tier) or ""
        if not m:
            raise LLMError(f"В config.yaml не задана модель llm.models.{tier}")
        return m

    def reset_run(self) -> None:
        """Начало нового прогона: обнуляет счётчики (лимит вызовов — на прогон)."""
        self.usage = Usage()

    def complete_json(
        self,
        system: str,
        user: str,
        schema: type[T],
        *,
        tier: Tier,
        prompt_version: str = "",
    ) -> T:
        model = self.model_for(tier)
        fallback = (self.fallback_models or {}).get(tier) or ""
        try:
            return self._complete_json_on(model, system, user, schema, tier=tier, prompt_version=prompt_version)
        except LLMLimitError:
            raise
        except LLMError as exc:
            if not fallback or fallback == model:
                raise
            # GigaChat-3-Ultra новее, и схему ответа она может принять не так, как Max: тогда — запасная модель
            log.warning("%s: %s не справилась (%s) — пробую %s", self.name, model, exc, fallback)
            return self._complete_json_on(fallback, system, user, schema, tier=tier, prompt_version=prompt_version)

    def _complete_json_on(self, model: str, system: str, user: str, schema: type[T], *, tier: Tier,
                          prompt_version: str) -> T:
        self.last_model = model
        key = self._cache_key(model, prompt_version, system, user, schema)
        cached = self._cache_get(key)
        if cached is not None:
            try:
                self.usage.cache_hits += 1
                return schema.model_validate_json(cached)
            except ValidationError:
                pass  # схема поменялась — пересчитаем

        json_schema = schema.model_json_schema()
        prompt = user
        last_error = ""
        for attempt in range(2):  # исходный запрос + один повтор
            # Лимит — только на массовые вызовы (tier=cheap). Письма и ответы (strong) идут по одному на
            # карточку или по нажатию Егора, их не режем: иначе карточки ломаются после большого сбора.
            if tier == "cheap":
                if self.usage.cheap_calls >= self.max_calls_per_run:
                    raise LLMLimitError(f"Достигнут лимит вызовов за прогон: {self.max_calls_per_run}")
                self.usage.cheap_calls += 1
            self.usage.calls += 1
            try:
                res = self._one_stream(system, prompt, model=model, schema=json_schema)
            except LLMError:
                raise
            except ValidationError as exc:  # SDK не разобрал ответ сервера (так выглядят ответы фильтра)
                raise LLMRefusal(f"{self.name}: ответ модели в неожиданном формате — пропускаю этот текст") from exc
            except Exception as exc:  # сеть, авторизация, 5xx — наружу единым типом
                raise LLMError(f"{self.name}: запрос не прошёл: {type(exc).__name__}: {exc}") from exc
            self.usage.tokens += res.tokens
            if "{" not in res.text and _REFUSAL.search(res.text):
                # фильтр GigaChat («Генеративные языковые модели не обладают…») — повтор не поможет
                raise LLMRefusal(f"{self.name}: ИИ отказался разбирать этот текст (фильтр модели)")
            raw = extract_json(res.text)
            try:
                obj = schema.model_validate_json(raw)
            except ValidationError as exc:
                last_error = str(exc)[:1500]
                log.warning("%s: невалидный JSON (попытка %d): %s", self.name, attempt + 1, last_error)
                prompt = (
                    f"{user}\n\n---\nТвой прошлый ответ не прошёл проверку схемы:\n{last_error}\n"
                    "Верни только исправленный JSON-объект по схеме, без текста вокруг."
                )
                continue
            self._cache_put(key, model, obj.model_dump_json())
            return obj
        raise LLMError(f"{self.name}: ответ не соответствует схеме {schema.__name__}: {last_error}")

    # --- кэш ---
    @staticmethod
    def _cache_key(model: str, prompt_version: str, system: str, user: str, schema: type[BaseModel]) -> str:
        blob = json.dumps(
            [model, prompt_version, system, user, schema.__name__, schema.model_json_schema()],
            ensure_ascii=False, sort_keys=True,
        )
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def _cache_get(self, key: str) -> str | None:
        if self.cache_conn is None:
            return None
        row = self.cache_conn.execute("SELECT response FROM llm_cache WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def _cache_put(self, key: str, model: str, response: str) -> None:
        if self.cache_conn is None:
            return
        with self.cache_conn:
            self.cache_conn.execute(
                "INSERT OR REPLACE INTO llm_cache (key, model, response) VALUES (?, ?, ?)",
                (key, model, response),
            )


def build_llm(cfg, secrets, cache_conn: sqlite3.Connection | None = None) -> LLM:
    """Фабрика по config.llm.backend."""
    llm_cfg = cfg.llm
    common = dict(
        models={"cheap": llm_cfg.models.cheap, "strong": llm_cfg.models.strong},
        fallback_models={"strong": llm_cfg.models.strong_fallback} if llm_cfg.models.strong_fallback else {},
        max_calls_per_run=llm_cfg.max_calls_per_run,
        temperature=llm_cfg.temperature,
        cache_conn=cache_conn if llm_cfg.cache else None,
    )
    if llm_cfg.backend == "gigachat":
        from app.llm.gigachat_api import GigaChatLLM

        if not secrets.gigachat_credentials:
            raise LLMError("В .env не задан GIGACHAT_CREDENTIALS (ключ авторизации с developers.sber.ru)")
        return GigaChatLLM(credentials=secrets.gigachat_credentials, settings=llm_cfg.gigachat, **common)
    if llm_cfg.backend == "fake":
        from app.llm.fake import FakeLLM

        return FakeLLM(**common)
    raise LLMError(
        f"Бэкенд {llm_cfg.backend!r} ещё не реализован. Сейчас доступен: gigachat (и fake для тестов)."
    )
