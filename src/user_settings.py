# Copyright (C) 2026 Plassys — GPL-3.0-or-later
"""
user_settings.py — Persistent user settings (language, last folder, curve axes…).

Written to a PER-USER .ini file, never next to the executable (Program Files is
read-only; with --onefile the exe folder is a temporary folder erased on exit):
    Windows : %APPDATA%\\Plassys\\Plassys Log Viewer.ini
    Linux   : ~/.config/Plassys/Plassys Log Viewer.ini
    macOS   : ~/Library/Preferences/Plassys/Plassys Log Viewer.ini

Stored keys:
    language       UI language code.
    last_open_dir  folder of the last opened log file.
    last_export_dir  folder of the last export (CSV / XLSX).
    log_keywords   JSON list: keywords placing a curve on the LOG axis by default
                   (2-axis mode). Absent = the list defined in the code.
    curve_axes     JSON object {curve name: "lin" | "log"}: curves whose axis was
                   explicitly chosen by the user (differs from the default, or set
                   through the right-click menu).

NB: in an INI file, an unquoted value containing a comma comes back from QSettings
as a LIST. Lists / dicts are therefore stored as JSON text (Qt quotes it) and every
read goes through _read_str(), which also tolerates that list form.
"""
from __future__ import annotations

import json
from pathlib import Path

from PyQt6.QtCore import QSettings

_ORG, _APP = "Plassys", "Plassys Log Viewer"
_AXES = ("lin", "log")


def _qs() -> QSettings:
    return QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, _ORG, _APP)


def settings_file() -> Path:
    return Path(_qs().fileName())


def user_data_dir() -> Path:
    """User folder of the app (may contain a "locales" override sub-folder)."""
    return settings_file().parent / _APP


# ── Low-level helpers ────────────────────────────────────────────────────

def _read_str(key: str) -> str:
    value = _qs().value(key, "")
    if isinstance(value, (list, tuple)):        # INI: unquoted comma → QStringList
        value = ",".join(str(v) for v in value)
    return str(value or "")


def _read_json(key: str):
    text = _read_str(key)
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _write(key: str, value: str | None) -> None:
    """Write `value`; None removes the key."""
    qs = _qs()
    if value is None:
        qs.remove(key)
    else:
        qs.setValue(key, value)
    qs.sync()


# ── Language ─────────────────────────────────────────────────────────────

def get_language() -> str | None:
    return _read_str("language") or None


def set_language(code: str) -> None:
    _write("language", code)


# ── Last folder used to open a log file ──────────────────────────────────

def get_last_open_dir() -> str | None:
    """Last folder a log file was opened from (None if never stored)."""
    return _read_str("last_open_dir") or None


def set_last_open_dir(path: str) -> None:
    _write("last_open_dir", str(path))


# ── Last folder used to export data (CSV / XLSX) ─────────────────────────

def get_last_export_dir() -> str | None:
    """Last folder an export was saved to (None if never stored)."""
    return _read_str("last_export_dir") or None


def set_last_export_dir(path: str) -> None:
    _write("last_export_dir", str(path))


# ── Curve axes (2-axis mode) ─────────────────────────────────────────────

def get_log_keywords() -> list[str] | None:
    """Keyword list stored by the user, or None → use the default list of the code."""
    data = _read_json("log_keywords")
    if isinstance(data, list) and all(isinstance(k, str) for k in data):
        return data
    return None


def set_log_keywords(keywords: list[str] | None) -> None:
    """None = back to the default list of the code (the key is removed)."""
    _write("log_keywords", None if keywords is None else json.dumps(list(keywords)))


def get_curve_axes() -> dict[str, str]:
    """{curve name: "lin" | "log"} chosen explicitly by the user (invalid entries dropped)."""
    data = _read_json("curve_axes")
    if not isinstance(data, dict):
        return {}
    return {str(n): a for n, a in data.items() if a in _AXES}


def set_curve_axes(axes: dict[str, str]) -> None:
    _write("curve_axes", json.dumps(dict(axes)) if axes else None)
