"""`python -m app check`: доступы и конфиг без вывода секретов."""

from __future__ import annotations

from app.catalog import load_catalog
from app.config import AppConfig, Secrets


def run_check(cfg: AppConfig, secrets: Secrets) -> int:
    ok = True

    def line(good: bool, text: str) -> None:
        nonlocal ok
        ok &= good
        print(("✓ " if good else "✗ ") + text)

    line(bool(secrets.telegram_bot_token), "TELEGRAM_BOT_TOKEN задан")
    line(secrets.owner_chat_id is not None, "OWNER_CHAT_ID задан (кто одобряет новых людей)")
    cat = load_catalog(cfg.path(cfg.catalog_path))
    line(bool(cat.spheres), f"каталог: сфер {len(cat.spheres)}, каналов "
                            f"{len({c.name for s in cat.spheres.values() for c in s.channels})}, страниц {len(cat.pages)}")
    print(("✓ " if secrets.superjob_api_key else "· ") + "SUPERJOB_API_KEY " +
          ("задан" if secrets.superjob_api_key else "не задан — SuperJob пропускается"))
    if cfg.llm.backend == "gigachat":
        try:
            from app.llm.base import build_llm
            from app.models import Ping
            llm = build_llm(cfg, secrets)
            llm.complete_json("Ответь JSON.", 'Верни {"ok": true}', Ping, tier="cheap")
            line(True, f"GigaChat отвечает ({cfg.llm.models.cheap})")
        except Exception as exc:
            line(False, f"GigaChat: {type(exc).__name__}: {str(exc)[:200]}")
    return 0 if ok else 1
