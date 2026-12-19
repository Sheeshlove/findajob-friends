"""Промпты из prompts/*.md: версия из шапки, разбиение на SYSTEM/USER, подстановка {полей}.

В промптах есть JSON-схемы с фигурными скобками, поэтому str.format не годится:
подставляем только явно переданные ключи, остальное оставляем как есть.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from app import ROOT

_VERSION = re.compile(r"prompt_version:\s*([\w.\-]+)")
_FIELD = re.compile(r"\{([a-z_][a-z0-9_]*)\}")


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str
    system: str
    user: str

    def render(self, **fields: object) -> tuple[str, str]:
        def sub(text: str) -> str:
            return _FIELD.sub(lambda m: str(fields[m.group(1)]) if m.group(1) in fields else m.group(0), text)
        return sub(self.system), sub(self.user)

    def fields(self) -> set[str]:
        return set(_FIELD.findall(self.system)) | set(_FIELD.findall(self.user))


def load_prompt(name: str, base: Path | None = None) -> Prompt:
    path = (base or ROOT / "prompts") / f"{name}.md"
    text = path.read_text(encoding="utf-8")
    m = _VERSION.search(text)
    version = m.group(1) if m else f"{name}-unversioned"
    parts = re.split(r"^# (SYSTEM|USER)\s*$", text, flags=re.MULTILINE)
    sections = {parts[i]: parts[i + 1].strip() for i in range(1, len(parts) - 1, 2)}
    if "SYSTEM" not in sections or "USER" not in sections:
        raise ValueError(f"{path}: нужны разделы '# SYSTEM' и '# USER'")
    return Prompt(name=name, version=version, system=sections["SYSTEM"], user=sections["USER"])
