"""Безголовый Chromium для страниц, которым требуется выполнение JavaScript.

Playwright — необязательная зависимость: если пакет или Chromium не установлены,
`available()` вернёт False. Для каждой страницы запускается отдельный браузер;
картинки, шрифты и видео не загружаются.
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)

NAV_TIMEOUT_MS = 30_000
SETTLE_MS = 2_500
_BLOCKED = {"image", "media", "font"}
_available: bool | None = None
_why_unavailable = ""


class BrowserUnavailable(RuntimeError):
    pass


def available() -> bool:
    """Есть ли Playwright и скачанный Chromium. Проверяем один раз за процесс."""
    global _available, _why_unavailable
    if _available is None:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                p.chromium.launch(headless=True).close()
            _available = True
        except Exception as exc:  # нет пакета, нет Chromium, нет системных библиотек
            _available, _why_unavailable = False, f"{type(exc).__name__}: {str(exc).splitlines()[0][:150]}"
            log.info("Браузер для JS-страниц недоступен: %s", _why_unavailable)
    return _available


def why_unavailable() -> str:
    return _why_unavailable


def render(url: str, user_agent: str) -> str:
    """HTML страницы после выполнения JavaScript."""
    if not available():
        raise BrowserUnavailable(f"браузер для JS-страниц не установлен ({_why_unavailable})")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(user_agent=user_agent, locale="ru-RU")
            page.route("**/*", lambda route: route.abort() if route.request.resource_type in _BLOCKED
                       else route.continue_())
            page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            try:
                page.wait_for_load_state("networkidle", timeout=NAV_TIMEOUT_MS // 2)
            except Exception:
                pass  # у страниц с вечными опросами сети networkidle не наступает — берём что есть
            page.wait_for_timeout(SETTLE_MS)
            return page.content()
        finally:
            browser.close()
