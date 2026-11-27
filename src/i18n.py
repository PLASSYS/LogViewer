# Copyright (C) 2026 Plassys — GPL-3.0-or-later
"""
i18n.py — Internationalisation (Crowdin translations, CSV files)
════════════════════════════════════════════════════════════════════════
Principle: the KEY of a text is the English source text itself
(+ a "context" that disambiguates it AND gives translators a hint). In code:

    tr("Load a log file", "Button in the top bar: opens a file dialog")
    tr("Points displayed: {count}", "Label; {count} = number of drawn points", count=12)
    tr("Min", "Row label in the statistics table")
    tr_noop("Text defined before loading", "Some context")   # module constant: translate later with tr(constant, SAME context)
    tr_n("{count} row", "{count} rows", n, "Context", count=n)  # singular / plural

Context guidelines:
    • describe WHERE the text appears (button, tooltip, dialog title, column header…)
      and WHAT it does;
    • explain every {placeholder} (what it contains, whether it must stay untranslated);
    • the context is part of the identifier: changing it re-creates the string in Crowdin.

The Crowdin identifier of a string is a stable hash of the (context, text)
pair — see make_id() — computed identically by i18n_extract.py (source CSV
generation) and here (lookup).

Robustness (the program NEVER crashes because of a translation):
    • missing / empty string → English text;
    • broken placeholders    → the English text is formatted instead;
    • obsolete CSV entries   → simply never looked up;
    • language added in Crowdin → new column/file detected automatically.

Files read (all *.csv of the folders below, merged; the highest-priority
folder wins):
    1. <user folder>/locales            (override without admin rights)
    2. <exe or script folder>/locales
    3. <PyInstaller resources>/locales  (embedded copy)
CSV layouts detected automatically (headers are case-insensitive):
    A. multilingual: identifier, source_phrase, context, fr, zh-CN, …
    B. one language per file with a "translation" column (file name = code)
    C. one language per file where the source column holds the translation
"""

from __future__ import annotations

import csv
import hashlib
import os
import re
import sys
from pathlib import Path

SOURCE_LANGUAGE = "en"

_ID_HEADERS     = ("identifier", "key", "id")
_SOURCE_HEADERS = ("source_phrase", "source phrase", "source string", "source_string", "source")
_TRANS_HEADERS  = ("translation", "target")
_META_HEADERS = set(_ID_HEADERS + _SOURCE_HEADERS + _TRANS_HEADERS) | {
    "context", "labels", "max. length", "max length", "max_length", "comment", "note"}
_LANG_RE = re.compile(r"^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})?$")

_catalogs: dict[str, dict[str, str]] = {}   # code → {id: translation}
_active: dict[str, str] = {}
_current: str = SOURCE_LANGUAGE

# Diagnostic: LOGVIEWER_I18N_DEBUG=1 prints (once per string, on stderr) every text
# that has NO translation in the active language, with its Crowdin identifier.
_DEBUG: bool = os.environ.get("LOGVIEWER_I18N_DEBUG", "0") == "1"
_reported: set[str] = set()


# ── Translation API ─────────────────────────────────────────────────────

def make_id(text: str, context: str = "") -> str:
    """Stable identifier of a string (identical to the one in the source CSV)."""
    return hashlib.sha1(f"{context}\x00{text}".encode("utf-8")).hexdigest()[:12]


def escape_text(text: str) -> str:
    """Text → ONE-line CSV cell: "\\" becomes "\\\\" and a line break becomes "\\n"."""
    return text.replace("\\", "\\\\").replace("\r\n", "\n").replace("\n", "\\n")


def unescape_text(cell: str) -> str:
    """Inverse of escape_text (CSV cell → real text)."""
    return re.sub(r"\\(n|\\)", lambda m: "\n" if m.group(1) == "n" else "\\", cell)


def _fmt(template: str, fallback: str, kwargs: dict) -> str:
    try:
        return template.format(**kwargs)
    except (KeyError, IndexError, ValueError, AttributeError):
        try:
            return fallback.format(**kwargs)
        except (KeyError, IndexError, ValueError, AttributeError):
            return fallback


def tr(text: str, context: str = "", **kwargs) -> str:
    """Translate `text` (key = English text). kwargs fill the {placeholders}
    (forbidden names: "text" and "context")."""
    key = make_id(text, context)
    out = _active.get(key)
    if not out:
        out = text
        if _DEBUG and _current != SOURCE_LANGUAGE and key not in _reported:
            _reported.add(key)
            print(f"[i18n] no '{_current}' translation: id={key} "
                  f"context={context!r} text={text!r}", file=sys.stderr)
    return _fmt(out, text, kwargs) if kwargs else out


def tr_noop(text: str, context: str = "") -> str:
    """Mark a string for extraction without translating it (translate later with tr(), same context)."""
    return text


def tr_n(singular: str, plural: str, n: int, context: str = "", **kwargs) -> str:
    """Simple singular/plural form (2 forms; both are extracted)."""
    return tr(singular if n == 1 else plural, context, **kwargs)


# ── Language management ──────────────────────────────────────────────────

def _norm(code: str) -> str:
    return code.strip().replace("_", "-")


def locale_dirs(user_dir: Path | None = None) -> list[Path]:
    """Translation folders, from highest to lowest priority."""
    dirs: list[Path] = []
    if user_dir is not None:
        dirs.append(Path(user_dir) / "locales")
    if getattr(sys, "frozen", False):
        dirs.append(Path(sys.executable).resolve().parent / "locales")
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            dirs.append(Path(meipass) / "locales")
    else:
        dirs.append(Path(__file__).resolve().parent / "locales")
    return dirs


def _col(headers: dict[str, str], names) -> str | None:
    return next((headers[n] for n in names if n in headers), None)


def _read_csv(path: Path) -> dict[str, dict[str, str]]:
    """Read a Crowdin CSV → {language_code: {id: translation}}."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        first_line = f.readline()
        f.seek(0)
        # Only the DELIMITER is guessed (from the header line); csv.Sniffer gets
        # confused by the quotes of long texts.
        delimiter = max(",;\t", key=first_line.count)
        reader = csv.DictReader(f, delimiter=delimiter)
        fields = reader.fieldnames or []
        headers = {h.strip().lower(): h for h in fields if h}
        id_col = _col(headers, _ID_HEADERS) or (fields[0] if fields else None)
        if id_col is None:
            return {}
        lang_cols = {h: _norm(h) for h in fields
                     if h and h.strip().lower() not in _META_HEADERS and _LANG_RE.match(h.strip())}
        if not lang_cols:                           # layouts B / C: language = file name
            stem = _norm(path.stem)
            col = _col(headers, _TRANS_HEADERS) or _col(headers, _SOURCE_HEADERS)
            if col is None or not _LANG_RE.match(stem):
                return {}
            lang_cols = {col: stem}
        result: dict[str, dict[str, str]] = {c: {} for c in lang_cols.values()}
        for row in reader:
            key = (row.get(id_col) or "").strip()
            if not key:
                continue
            for col, code in lang_cols.items():
                value = row.get(col)
                if value:
                    result[code][key] = unescape_text(value)
        return result


def load_catalogs(user_dir: Path | None = None) -> list[str]:
    """(Re)load all CSV files; return the available language codes (source excluded)."""
    _catalogs.clear()
    for d in reversed(locale_dirs(user_dir)):       # the highest priority overwrites
        if not d.is_dir():
            continue
        for path in sorted(d.glob("*.csv")):
            try:
                for code, entries in _read_csv(path).items():
                    _catalogs.setdefault(code, {}).update(entries)
            except (OSError, csv.Error, UnicodeDecodeError) as exc:
                print(f"[i18n] ignored {path}: {exc}", file=sys.stderr)
    _catalogs.pop(SOURCE_LANGUAGE, None)
    return available_languages()[1:]


def available_languages() -> list[str]:
    """['en', then the languages having at least one translation, sorted]."""
    return [SOURCE_LANGUAGE] + sorted(c for c in _catalogs if c.lower() != SOURCE_LANGUAGE)


def match_language(wanted: str | None, available: list[str] | None = None) -> str | None:
    """Best available language for `wanted` ("fr_FR", "zh-TW"…): exact match, else same base language."""
    if not wanted:
        return None
    available = available or available_languages()
    w = _norm(wanted).lower()
    for c in available:
        if c.lower() == w:
            return c
    base = w.split("-")[0]
    for c in available:
        if c.lower().split("-")[0] == base:
            return c
    return None


def set_language(code: str) -> str:
    """Activate a language (falls back to English if unknown); return the code actually active."""
    global _active, _current
    found = match_language(code)
    if found is None or found.lower() == SOURCE_LANGUAGE:
        _active, _current = {}, SOURCE_LANGUAGE
    else:
        _active, _current = _catalogs.get(found, {}), found
    return _current


def current_language() -> str:
    return _current
