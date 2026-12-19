"""Текст из присланного резюме: PDF, DOCX или TXT. Файл не сохраняем — только извлечённый текст в анкету."""

from __future__ import annotations

import io
import re
import zipfile

MAX_CHARS = 12000


class UnsupportedFile(Exception):
    pass


def extract_text(filename: str, data: bytes) -> str:
    name = (filename or "").lower()
    if name.endswith(".pdf"):
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        text = "\n".join((p.extract_text() or "") for p in reader.pages[:10])
    elif name.endswith(".docx"):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            xml = z.read("word/document.xml").decode("utf-8", "ignore")
        xml = re.sub(r"</w:p>", "\n", xml)
        text = re.sub(r"<[^>]+>", "", xml)
    elif name.endswith((".txt", ".md")):
        text = data.decode("utf-8", "ignore")
    else:
        raise UnsupportedFile("Пришли PDF, DOCX или TXT — или вставь текст сообщением.")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        raise UnsupportedFile("Не получилось достать текст (скан?). Вставь текст сообщением.")
    return text[:MAX_CHARS]
