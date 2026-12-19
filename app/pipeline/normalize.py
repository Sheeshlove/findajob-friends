"""Нормализация названий, компаний и ссылок; отпечаток вакансии для дедупа (SPEC, раздел 4)."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_LEGAL = re.compile(r"\b(ооо|оао|зао|пао|ао|ип|нко|ано|фгбоу|гбоу|llc|ltd|inc|gmbh)\b\.?", re.IGNORECASE)
_QUOTES = re.compile(r"[«»\"'“”„]")
_GRADE_PARENS = re.compile(r"\((?:[^()]*?(?:junior|middle|senior|стаж[её]р|младший|старший|intern)[^()]*?)\)", re.IGNORECASE)
_SPACES = re.compile(r"\s+")
_TRACKING = {"utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term", "from", "hhtmfrom",
             "hhtmfromlabel", "query", "ref", "yclid", "gclid", "fbclid", "_openstat"}
_HH_VACANCY = re.compile(r"(?:^|\.)hh\.ru$")


def norm_company(name: str | None) -> str:
    if not name:
        return ""
    s = _QUOTES.sub("", name.lower().replace("ё", "е"))
    s = _LEGAL.sub(" ", s)
    s = re.sub(r"[^\w\s\-]", " ", s)
    return _SPACES.sub(" ", s).strip()


def norm_title(title: str | None) -> str:
    if not title:
        return ""
    s = _GRADE_PARENS.sub(" ", title.lower().replace("ё", "е"))
    s = _QUOTES.sub("", s)
    s = re.sub(r"[^\w\s\-/+]", " ", s)
    return _SPACES.sub(" ", s).strip()


def canonical_url(url: str | None) -> str | None:
    """Убирает трекинг, фрагмент и хвостовой слэш; hh.ru/vacancy/<id> приводит к одному виду."""
    if not url:
        return None
    url = url.strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not parts.scheme or not parts.netloc:
        return url
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    m = re.search(r"/vacancy/(\d+)", parts.path)
    if _HH_VACANCY.search(host.split(":")[0]) and m:
        return f"https://hh.ru/vacancy/{m.group(1)}"
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                       if k.lower() not in _TRACKING])
    path = parts.path.rstrip("/") or "/"
    return urlunsplit(("https", host, path, query, ""))


def url_domain(url: str | None) -> str:
    c = canonical_url(url)
    if not c or "://" not in c:
        return ""
    return urlsplit(c).netloc


def fingerprint(company: str | None, title: str | None, url: str | None) -> str:
    return f"{norm_company(company)}|{norm_title(title)}|{url_domain(url)}"


def company_key(company: str | None) -> str:
    return norm_company(company)
