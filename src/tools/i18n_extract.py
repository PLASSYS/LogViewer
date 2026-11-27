#!/usr/bin/env python3
# Copyright (C) 2026 Plassys — GPL-3.0-or-later
"""
i18n_extract.py — Extract the tr()/tr_noop()/tr_n() texts from the code and
generate the SOURCE CSV to upload to Crowdin.

    python tools/i18n_extract.py            # writes i18n/source.csv
    python tools/i18n_extract.py --check    # checks: source.csv up to date? translations
                                            # complete? placeholders consistent? (exit code 1 on error)

Rules: the 1st argument must be a literal (no f-string nor concatenation with a
variable). The context (2nd argument of tr/tr_noop, 4th of tr_n) must also be a
string literal. A call with a variable (e.g. tr(CONSTANT, "context")) is
reported as a warning, unless it carries the comment "# i18n: ok".
Calls without context are reported as warnings so that none is forgotten.
"""
from __future__ import annotations

import argparse
import ast
import csv
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import i18n  # noqa: E402

SOURCE_CSV = ROOT / "i18n" / "source.csv"
COLUMNS = ("identifier", "source_phrase", "context", "translation")     # headers recognised by Crowdin
SKIP_DIRS = {"tools", "build", "dist", "venv", ".venv", "__pycache__", ".git"}
FUNCS = {"tr", "tr_noop", "tr_n"}
_PLACEHOLDER = re.compile(r"\{(\w*)\}")


def _name(func: ast.expr) -> str | None:
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None


def _const(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def extract() -> tuple[dict[str, dict], list[str], list[str]]:
    entries: dict[str, dict] = {}
    errors: list[str] = []
    warnings: list[str] = []
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if SKIP_DIRS & set(rel.parts) or path.name == "i18n.py":
            continue
        src = path.read_text(encoding="utf-8")
        lines = src.splitlines()
        for node in ast.walk(ast.parse(src, str(path))):
            if not isinstance(node, ast.Call) or _name(node.func) not in FUNCS:
                continue
            fn, where = _name(node.func), f"{rel}:{node.lineno}"
            n_text = 2 if fn == "tr_n" else 1
            ctx_pos = 3 if fn == "tr_n" else 1
            args = node.args
            ctx_node = args[ctx_pos] if len(args) > ctx_pos else next(
                (k.value for k in node.keywords if k.arg == "context"), None)
            context = _const(ctx_node) if ctx_node is not None else ""
            if context is None:
                errors.append(f"{where}: context must be a string literal")
                continue
            if not context:
                warnings.append(f"{where}: {fn}() has no context (add one to help translators)")
            for arg in args[:n_text]:
                text = _const(arg)
                if text is None:
                    ok_marker = "i18n: ok" in lines[node.lineno - 1]
                    if isinstance(arg, (ast.JoinedStr, ast.BinOp, ast.Call)):
                        errors.append(f"{where}: {fn}() needs a plain string literal (no f-string / concatenation / call)")
                    elif not ok_marker:
                        warnings.append(f"{where}: {fn}() called with a variable (add '# i18n: ok' if its value comes from tr_noop)")
                    continue
                key = i18n.make_id(text, context)
                e = entries.setdefault(key, {"text": text, "context": context, "files": [], "pos": (str(rel), node.lineno)})
                if str(rel) not in e["files"]:
                    e["files"].append(str(rel))
    seen: dict[str, tuple] = {}
    for key, e in entries.items():          # hash collisions (almost impossible): verify
        if key in seen and seen[key] != (e["text"], e["context"]):
            errors.append(f"hash collision on {key}")
        seen[key] = (e["text"], e["context"])
    return entries, errors, warnings


def write_source(entries: dict[str, dict], path: Path = SOURCE_CSV) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n", quoting=csv.QUOTE_ALL)
        w.writerow(COLUMNS)
        for key, e in sorted(entries.items(), key=lambda kv: kv[1]["pos"]):
            # The context column shown to translators = the context text + the files using the string.
            ctx = (f"[{e['context']}] " if e["context"] else "") + ", ".join(e["files"])
            # One CSV line per string: line breaks are written "\\n"; empty translation column.
            w.writerow([key, i18n.escape_text(e["text"]), ctx, ""])


def read_source(path: Path = SOURCE_CSV) -> dict[str, str]:
    if not path.exists():
        return {}
    with open(path, newline="", encoding="utf-8") as f:
        return {r["identifier"]: i18n.unescape_text(r["source_phrase"]) for r in csv.DictReader(f)}


def check(entries: dict[str, dict]) -> int:
    bad = 0
    current = {k: e["text"] for k, e in entries.items()}
    if read_source() != current:
        print(f"✗ {SOURCE_CSV.relative_to(ROOT)} is out of date → run without --check and re-upload it to Crowdin")
        bad = 1
    langs = i18n.load_catalogs()
    for code in langs:
        cat = i18n._catalogs[code]
        missing = [k for k in current if k not in cat]
        obsolete = [k for k in cat if k not in current]
        wrong = [k for k in current if k in cat and
                 sorted(_PLACEHOLDER.findall(current[k])) != sorted(_PLACEHOLDER.findall(cat[k]))]
        pct = 100 * (len(current) - len(missing)) / max(1, len(current))
        print(f"  {code}: {pct:.0f}% translated, {len(missing)} missing, {len(obsolete)} obsolete (ignored)")
        for k in wrong:
            print(f"    ✗ placeholders differ: {current[k]!r} → {cat[k]!r}")
            bad = 1
    return bad


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true")
    ns = ap.parse_args()
    entries, errors, warnings = extract()
    for w in warnings:
        print("warning:", w)
    for e in errors:
        print("ERROR:", e)
    if errors:
        return 1
    if ns.check:
        return check(entries)
    write_source(entries)
    print(f"{len(entries)} strings → {SOURCE_CSV.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
