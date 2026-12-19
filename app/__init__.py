"""Бот поиска работы для друзей: регистрация, профиль каждого пользователя, ежедневный сбор вакансий.

Ответвление личного ассистента Егора (Sheeshlove/findajob) с несколькими пользователями. Спецификация: docs/SPEC.md.
"""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def version() -> str:
    """Короткий хэш коммита, из которого запущен код."""
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or "dev"
    except Exception:
        return "dev"
