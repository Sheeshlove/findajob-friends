"""Бэкенд GigaChat через официальный SDK `gigachat` (он сам получает и обновляет OAuth-токен).

Нужно: GIGACHAT_CREDENTIALS в .env (ключ авторизации из личного кабинета developers.sber.ru)
и корневой сертификат Минцифры на машине (путь в llm.gigachat.ca_bundle_file),
иначе TLS падает с CERTIFICATE_VERIFY_FAILED. Отключать проверку сертификата нельзя.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.config import GigaChatSettings
from app.llm.base import LLM, LLMError, TextResult


@dataclass
class GigaChatLLM(LLM):
    credentials: str = field(default="", repr=False)
    settings: GigaChatSettings = field(default_factory=GigaChatSettings)
    client: Any = None  # можно подменить в тестах
    name: str = "gigachat"

    def _get_client(self):
        if self.client is None:
            from gigachat import GigaChat

            kwargs: dict[str, Any] = dict(
                credentials=self.credentials,
                scope=self.settings.scope,
                timeout=self.settings.timeout,
                verify_ssl_certs=True,
            )
            if self.settings.base_url:
                kwargs["base_url"] = self.settings.base_url
            if self.settings.auth_url:
                kwargs["auth_url"] = self.settings.auth_url
            if self.settings.ca_bundle_file:
                kwargs["ca_bundle_file"] = self.settings.ca_bundle_file
            self.client = GigaChat(**kwargs)
        return self.client

    def _complete_text(self, system: str, user: str, *, model: str, schema: dict) -> TextResult:
        from gigachat.models import Chat, JsonSchemaResponseFormat, Messages, MessagesRole

        chat = Chat(
            model=model,
            messages=[
                Messages(role=MessagesRole.SYSTEM, content=system),
                Messages(role=MessagesRole.USER, content=user),
            ],
            temperature=self.temperature,
            response_format=JsonSchemaResponseFormat(schema=schema, strict=True),
        )
        resp = self._get_client().chat(chat)
        if not resp.choices:
            raise LLMError("gigachat: пустой ответ")
        choice = resp.choices[0]
        if getattr(choice, "finish_reason", None) == "length":
            raise LLMError("gigachat: ответ обрезан по длине (finish_reason=length)")
        tokens = getattr(getattr(resp, "usage", None), "total_tokens", 0) or 0
        return TextResult(choice.message.content or "", tokens=tokens)
