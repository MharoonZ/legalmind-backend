"""Suggest a law's title and type from its PDF, so a bulk upload needs no typing.

The suggestion is a starting point that the administrator can correct. When it
could only be guessed from the file name, the document is flagged and its
chunks (which embed the title) wait until someone confirms it.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import fitz

_KINDS = r"ACT|ORDINANCE|RULES|REGULATIONS|REGULATION|ORDER|CODE|CONSTITUTION"
_BODY = r"[A-Za-z0-9 ,.'’()&/\-]{2,180}?"
_DATED = r"\s*,?\s*\(?(?:1[6-9]|20)\d{2}\)?"
# "THE PUNJAB ARMS ORDINANCE, 1965" as printed at the top of an official copy.
# A title that ends in its year is tried first, so "THE PRISONS ACT (EXTENSION)
# ORDINANCE, 1958" is not cut short at the first type word.
_PATTERNS = tuple(
    re.compile(rf"\b({article}\s+[A-Z]{_BODY}\b(?:{_KINDS})\b{tail})", flags)
    for tail in (_DATED, "")
    for article, flags in (("THE", 0), ("The", re.IGNORECASE)))
# "THE CODE OF CIVIL PROCEDURE, 1908": the type word leads instead of closing the title.
_LEADING = re.compile(rf"\b(THE\s+(?:CODE|CONSTITUTION)\s+OF\s+[A-Za-z ,.'’()&\-]{{3,120}}?{_DATED})", re.IGNORECASE)
_SMALL = {"of", "and", "the", "for", "in", "to", "on", "by", "at", "with", "a", "an", "or", "under", "from"}
_YEAR = re.compile(r"\b((?:1[6-9]|20)\d{2})\b")
_TYPES = (("ordinance", "ordinance"), ("rules", "rule"), ("rule", "rule"), ("regulation", "regulation"),
          ("act", "act"), ("code", "act"), ("constitution", "act"), ("order", "other"))


@dataclass(frozen=True, slots=True)
class SuggestedMetadata:
    title: str
    instrument_type: str
    citation_key: str
    year: int | None
    # "document_text", "pdf_properties" or "file_name" (a guess that must be confirmed).
    source: str

    @property
    def confident(self) -> bool:
        return self.source != "file_name"


def slugify(value: str, limit: int = 160) -> str:
    ascii_text = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return slug[:limit].strip("-") or "document"


def citation_key(title: str) -> str:
    return slugify(re.sub(r"^the\s+", "", title.strip(), flags=re.IGNORECASE))


def instrument_type(title: str) -> str:
    words = set(re.findall(r"[a-z]+", title.lower()))
    # The last type word names the instrument: "Prisons Act (Amendment) Ordinance" is an ordinance.
    last = max(((title.lower().rfind(word), kind) for word, kind in _TYPES if word in words),
               default=(-1, "other"))
    return last[1]


def _display_case(title: str) -> str:
    words = re.sub(r"\s+", " ", title).strip(" ,.-").split(" ")
    result = []
    for position, word in enumerate(words):
        lower = word.lower()
        if position and lower in _SMALL:
            result.append(lower)
        elif word.isupper() or word.islower():
            # Capitalise after an opening bracket or hyphen: "(Special", "Anti-Corruption".
            result.append(re.sub(r"(^|[(\-/])([a-z])", lambda m: m.group(1) + m.group(2).upper(), lower))
        else:
            result.append(word)
    text = " ".join(result)
    return re.sub(r"\s+,", ",", text)


def _clean(candidate: str) -> str | None:
    title = _display_case(candidate)
    title = re.sub(r"\(\s*((?:1[6-9]|20)\d{2})\s*\)$", r"\1", title)
    if not 8 <= len(title) <= 300 or len(title.split()) < 3:
        return None
    return title


def title_from_text(text: str) -> str | None:
    head = re.sub(r"[ \t\r\n]+", " ", text[:6000])
    for pattern in (*_PATTERNS[:2], _LEADING, *_PATTERNS[2:]):
        for match in pattern.finditer(head):
            title = _clean(match.group(1))
            if title:
                return title
    return None


def _from_properties(document: fitz.Document) -> str | None:
    value = (document.metadata or {}).get("title") or ""
    value = re.sub(r"\s+", " ", value).strip()
    if re.search(r"microsoft word|untitled|\.docx?$|\.pdf$", value, re.IGNORECASE):
        return None
    if not re.search(rf"\b(?:{_KINDS})\b", value, re.IGNORECASE):
        return None
    return _clean(value)


def _from_file_name(filename: str) -> str:
    stem = re.sub(r"[_\-.]+", " ", Path(filename).stem).strip()
    return (_display_case(stem) if stem else "Untitled document")[:300]


def suggest(path: Path, original_filename: str) -> SuggestedMetadata:
    """Blocking (opens the PDF): call it from a worker thread."""
    title, source = None, "file_name"
    try:
        with fitz.open(path) as document:
            text = "\n".join(document.load_page(index).get_text("text")
                             for index in range(min(2, document.page_count)))
            title = title_from_text(text)
            if title:
                source = "document_text"
            else:
                title = _from_properties(document)
                if title:
                    source = "pdf_properties"
    except Exception:  # noqa: BLE001 - a suggestion must never fail an upload
        title = None
    title = title or _from_file_name(original_filename)
    year = _YEAR.findall(title)
    return SuggestedMetadata(title=title, instrument_type=instrument_type(title),
                             citation_key=citation_key(title),
                             year=int(year[-1]) if year else None, source=source)
