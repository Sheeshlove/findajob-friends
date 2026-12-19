"""Тестовый бэкенд: отдаёт заранее заданные ответы по очереди. Для pytest и --dry-run."""

from __future__ import annotations

from dataclasses import dataclass, field

from app.llm.base import LLM, TextResult


@dataclass
class FakeLLM(LLM):
    responses: list[str] = field(default_factory=list)
    requests: list[dict] = field(default_factory=list)
    name: str = "fake"

    def _complete_text(self, system: str, user: str, *, model: str, schema: dict) -> TextResult:
        self.requests.append({"system": system, "user": user, "model": model})
        if self.responses:
            return TextResult(self.responses.pop(0), tokens=10)
        return TextResult('{"ok": true}', tokens=1)
