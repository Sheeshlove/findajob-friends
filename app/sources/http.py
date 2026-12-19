"""HTTP-клиент источников с TLS-проверкой и обработкой цепочек сертификатов."""

from __future__ import annotations

import logging
import ssl
import time
from pathlib import Path
from urllib.parse import urlsplit

import certifi
import httpx

log = logging.getLogger(__name__)

USER_AGENT = "job-assistant/1.0"
MIN_DELAY = 4.0  # секунд между запросами к одному сайту (Егор вернул паузы 13.12.2026)


_EXTRA_CA: str | None = None


def set_extra_ca(path: str | None) -> None:
    """Дополнительный корневой сертификат (Минцифры) для всех запросов источников.
    Без него сайты российских банков и компаний на сертификатах НУЦ не открываются."""
    global _EXTRA_CA
    _EXTRA_CA = path if path and Path(path).expanduser().is_file() else None
    if path and _EXTRA_CA is None:
        log.warning("Файл сертификата %s не найден — сайты на сертификатах Минцифры не откроются", path)


_CA_OID = bytes.fromhex("06082b06010505073002")  # id-ad-caIssuers (1.3.6.1.5.5.7.48.2)


def ca_cache_dir() -> Path:
    from app import ROOT
    return ROOT / "data" / "ca_cache"


def ca_issuer_urls(der: bytes) -> list[str]:
    """Адреса промежуточного сертификата из расширения AIA (caIssuers) сертификата сайта."""
    out, i = [], der.find(_CA_OID)
    while i != -1:
        j = i + len(_CA_OID)
        if j + 2 <= len(der) and der[j] == 0x86 and der[j + 1] < 0x80:  # URI, короткая длина
            out.append(der[j + 2: j + 2 + der[j + 1]].decode("ascii", "replace"))
        i = der.find(_CA_OID, j)
    return [u for u in out if u.startswith(("http://", "https://"))]


def fetch_intermediate(host: str, *, get_peer_der=None, download=None) -> bool:
    """Сайт не прислал промежуточный сертификат («unable to get local issuer certificate»).
    Как браузер: берём адрес издателя из сертификата сайта (AIA) и скачиваем его в data/ca_cache.
    Доверие не ослабляется: цепочка всё равно должна дойти до корня из certifi или Минцифры."""
    def _peer(h: str) -> bytes:
        import socket
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE  # только прочитать сертификат, данных не шлём
        with socket.create_connection((h, 443), timeout=15) as sock, ctx.wrap_socket(sock, server_hostname=h) as tls:
            return tls.getpeercert(binary_form=True)

    def _download(url: str) -> bytes:
        r = httpx.get(url, timeout=15, follow_redirects=True)
        r.raise_for_status()
        return r.content

    try:
        der = (get_peer_der or _peer)(host)
        for url in ca_issuer_urls(der):
            data = (download or _download)(url)
            pem = data.decode("ascii") if data.lstrip().startswith(b"-----BEGIN") else ssl.DER_cert_to_PEM_cert(data)
            d = ca_cache_dir()
            d.mkdir(parents=True, exist_ok=True)
            (d / f"{host}.pem").write_text(pem, encoding="ascii")
            log.info("Докачал промежуточный сертификат для %s: %s", host, url)
            return True
    except Exception as exc:
        log.warning("Не удалось докачать промежуточный сертификат для %s: %s", host, exc)
    return False


def ssl_context() -> ssl.SSLContext:
    """certifi + сертификаты Минцифры: корневой из конфига и все .crt/.pem из той же папки
    (туда же кладём промежуточный russian_trusted_sub_ca — не все сайты присылают цепочку целиком)."""
    ctx = ssl.create_default_context(cafile=certifi.where())
    if _EXTRA_CA:
        main = Path(_EXTRA_CA).expanduser()
        files = {main, *main.parent.glob("*.crt"), *main.parent.glob("*.pem")}
        for f in sorted(files):
            try:
                ctx.load_verify_locations(cafile=str(f))
            except (ssl.SSLError, OSError) as exc:
                log.warning("Сертификат %s не загрузился: %s", f, exc)
    cache = ca_cache_dir()
    if cache.is_dir():
        for f in sorted(cache.glob("*.pem")):
            try:
                ctx.load_verify_locations(cafile=str(f))
            except (ssl.SSLError, OSError) as exc:
                log.warning("Сертификат %s не загрузился: %s", f, exc)
    return ctx


class PoliteClient:
    def __init__(self, *, transport: httpx.BaseTransport | None = None, user_agent: str = USER_AGENT,
                 delay: float = MIN_DELAY, sleep=time.sleep, clock=time.monotonic):
        self.user_agent = user_agent
        self._transport = transport
        self.client = self._make_client()
        self._aia_tried: set[str] = set()
        self.delay, self.sleep, self.clock = delay, sleep, clock
        self._last: dict[str, float] = {}

    def wait(self, host: str) -> None:
        """Пауза между запросами к одному сайту."""
        last = self._last.get(host)
        if last is not None:
            gap = self.clock() - last
            if gap < self.delay:
                self.sleep(self.delay - gap)
        self._last[host] = self.clock()

    def _make_client(self) -> httpx.Client:
        return httpx.Client(timeout=30, follow_redirects=True, transport=self._transport, verify=ssl_context(),
                            headers={"User-Agent": self.user_agent, "Accept-Language": "ru,en;q=0.8"})

    def get(self, url: str, *, params=None, headers: dict[str, str] | None = None) -> httpx.Response:
        host = urlsplit(url).netloc
        self.wait(host)
        try:
            r = self.client.get(url, params=params, headers=headers)
        except httpx.ConnectError as exc:
            if "unable to get local issuer" not in str(exc) or host in self._aia_tried:
                raise
            self._aia_tried.add(host)
            if not fetch_intermediate(host.split(":")[0]):
                raise
            self.client.close()
            self.client = self._make_client()  # пересобрать TLS с докачанным сертификатом и повторить
            self.wait(host)
            r = self.client.get(url, params=params, headers=headers)
        r.raise_for_status()
        return r

    def close(self) -> None:
        self.client.close()
