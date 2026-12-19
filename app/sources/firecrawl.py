"""Общий адаптер Firecrawl v2 API: Firecrawl Local, self-hosted и Cloud.

Не привязан к конкретному источнику вакансий: его можно использовать для
любых публичных страниц, которым не хватает обычного HTTP/Playwright.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx


class FirecrawlError(RuntimeError):
    """Ошибка запроса или ответа Firecrawl API."""


@dataclass(slots=True)
class FirecrawlResult:
    html: str = ""
    markdown: str = ""
    metadata: dict = field(default_factory=dict)


class FirecrawlClient:
    def __init__(
        self,
        api_url: str,
        api_key: str = "",
        *,
        timeout: float = 90,
        only_main_content: bool = False,
        transport: httpx.BaseTransport | None = None,
    ):
        base = api_url.strip().rstrip("/")
        parsed = urlsplit(base)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("firecrawl.api_url должен быть абсолютным HTTP(S)-адресом")
        if timeout <= 0:
            raise ValueError("timeout должен быть больше нуля")
        self.api_url = base
        self.endpoint = f"{base}/scrape" if base.endswith("/v2") else f"{base}/v2/scrape"
        self.only_main_content = only_main_content
        headers = {"Accept": "application/json", "User-Agent": "findajob/1.0"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self.client = httpx.Client(timeout=timeout, follow_redirects=True, headers=headers, transport=transport)

    @classmethod
    def from_config(cls, config, api_key: str = "") -> "FirecrawlClient":
        return cls(
            config.api_url,
            api_key,
            timeout=config.timeout_seconds,
            only_main_content=config.only_main_content,
        )

    def scrape(self, url: str) -> FirecrawlResult:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("URL для Firecrawl должен начинаться с http:// или https://")
        payload = {
            "url": url,
            "formats": ["html", "markdown"],
            "onlyMainContent": self.only_main_content,
        }
        try:
            response = self.client.post(self.endpoint, json=payload)
            if response.is_error:
                detail = response.text[:300].replace("\\n", " ")
                raise FirecrawlError(f"HTTP {response.status_code}: {detail}")
            body = response.json()
        except FirecrawlError:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            raise FirecrawlError(f"{type(exc).__name__}: {str(exc)[:250]}") from exc

        if not isinstance(body, dict):
            raise FirecrawlError("Firecrawl вернул неожиданный формат JSON")
        if body.get("success") is False:
            raise FirecrawlError(str(body.get("error") or body.get("message") or "запрос отклонён")[:300])
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        html = data.get("html") or data.get("rawHtml") or ""
        markdown = data.get("markdown") or ""
        metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        if not html and not markdown:
            raise FirecrawlError("Firecrawl ответил успешно, но не вернул HTML или Markdown")
        return FirecrawlResult(html=str(html), markdown=str(markdown), metadata=metadata)

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "FirecrawlClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
