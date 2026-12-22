"""CSV / TSV reader (stdlib only). Untrusted input.

Rules (same spirit as stage1/excel.py):
- Detection is by CONTENT: decodes as text (UTF-8 BOM, UTF-8, else cp1252), no NUL / control bytes, and a consistent
  delimiter (, ; tab |) gives >= 2 columns on (nearly) every line of the first lines. The extension never decides.
- Stored text only. Nothing is evaluated. A cell that starts with = + - @ (and is not a plain number such as
  "-500.00" or "+91 ...") is kept as TEXT and flagged `formula_like_text` (CSV-injection guard for later exports).
- Cell values stay raw strings (no number / date parsing; language neutral). Empty cells are omitted.
- Output has the Excel shape (`sheets` with 1-based `cells`) so Stage 2 `sheets_as_pages` turns it into one table.
- No logging here; the caller logs codes and counts only (never cell values).
"""
from __future__ import annotations

import csv
import io
import re
from typing import Any

DELIMS = {",": "comma", ";": "semicolon", "\t": "tab", "|": "pipe"}
_PROBE_BYTES = 65536
_PROBE_ROWS = 50
_NUMBERISH = re.compile(r"^[+\-]?\(?[\d][\d,\s]*(\.\d+)?\)?$|^[+\-]?\.\d+$|^[+\-]\d[\d\s\-]*$")


def decode_text(data: bytes) -> tuple[str, str] | None:
    """-> (text, encoding_code) or None when the bytes are not text."""
    if b"\x00" in data[:_PROBE_BYTES * 4]:
        return None
    if data.startswith(b"\xef\xbb\xbf"):
        try:
            return data[3:].decode("utf-8"), "utf8_bom"
        except UnicodeDecodeError:
            return None
    try:
        return data.decode("utf-8"), "utf8"
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp1252"), "cp1252"
    except UnicodeDecodeError:
        return None


def _control_ratio(text: str) -> float:
    head = text[:_PROBE_BYTES]
    if not head:
        return 1.0
    bad = sum(1 for ch in head if ord(ch) < 32 and ch not in "\r\n\t")
    return bad / len(head)


def _best_delimiter(text: str) -> str | None:
    head = text[:_PROBE_BYTES]
    best, best_score = None, (0, 0)
    for d in DELIMS:
        try:
            rows = list(csv.reader(io.StringIO(head), delimiter=d))
        except csv.Error:
            continue
        if len(head) >= _PROBE_BYTES and rows:
            rows = rows[:-1]                      # last row may be cut mid-way
        rows = [r for r in rows if any(c.strip() for c in r)][:_PROBE_ROWS]
        if len(rows) < 2:
            continue
        counts = [len(r) for r in rows]
        modal = max(set(counts), key=counts.count)
        share = counts.count(modal) / len(counts)
        if modal >= 2 and share >= 0.6:
            score = (modal, int(share * 100))
            if score > best_score:
                best, best_score = d, score
    return best


def detect_csv(data: bytes) -> dict | None:
    """Content test used by intake. -> {"encoding","delimiter","text"} or None (not CSV/TSV)."""
    dec = decode_text(data)
    if dec is None:
        return None
    text, enc = dec
    if _control_ratio(text) > 0.001:
        return None
    d = _best_delimiter(text)
    if d is None:
        return None
    return {"encoding": enc, "delimiter": d, "text": text}


def _formula_like(s: str) -> bool:
    return s[:1] in ("=", "+", "-", "@") and not _NUMBERISH.match(s.strip())


def _result(status: str, reasons=None, warns=None, sheets=None, extra=None) -> dict:
    sheets = sheets or []
    counts = {"sheets": len(sheets), "hidden_sheets": 0,
              "cells": sum(len(s["cells"]) for s in sheets), "merged_ranges": 0, "hidden_rows": 0,
              "hidden_cols": 0, "formula_no_cached_value": 0,
              "formula_like_cells": sum(1 for s in sheets for c in s["cells"] if c.get("formula_like"))}
    return {"status": status, "reasons": reasons or [], "warnings": sorted(set(warns or [])),
            "sheets": sheets, "counts": counts}


def read_csv(data: bytes, cfg: dict, detected: dict | None = None) -> dict:
    """Never raises for bad input. Returns the same dict shape as stage1.excel.read_workbook."""
    lim = cfg.get("csv_limits", {})
    max_rows, max_cols = int(lim.get("max_rows", 200000)), int(lim.get("max_cols", 200))
    max_chars = int(lim.get("max_cell_chars", 5000))
    det = detected or detect_csv(data)
    if det is None:
        return _result("needs_review", ["unsupported_content"])
    warns = ["csv_encoding_" + det["encoding"], "csv_delimiter_" + DELIMS[det["delimiter"]]]
    old_limit = csv.field_size_limit()
    csv.field_size_limit(max(max_chars * 4, 1024))
    cells: list[dict] = []
    n_rows = n_cols = 0
    try:
        reader = csv.reader(io.StringIO(det["text"], newline=""), delimiter=det["delimiter"])
        for r_i, row in enumerate(reader, start=1):
            if r_i > max_rows:
                return _result("needs_review", ["csv_too_many_rows"], warns)
            if len(row) > max_cols:
                return _result("needs_review", ["csv_too_many_cols"], warns)
            n_rows = r_i
            for c_i, raw in enumerate(row, start=1):
                if len(raw) > max_chars:
                    return _result("needs_review", ["csv_cell_too_long"], warns)
                if raw.strip() == "":
                    continue
                n_cols = max(n_cols, c_i)
                cell: dict[str, Any] = {"row": r_i, "col": c_i, "value": raw, "type": "string"}
                if _formula_like(raw):
                    cell["formula_like"] = True
                    warns.append("formula_like_text")
                cells.append(cell)
    except csv.Error as e:
        return _result("needs_review", ["csv_cell_too_long" if "field larger" in str(e) else "damaged_csv"], warns)
    finally:
        csv.field_size_limit(old_limit)
    if not cells:
        return _result("needs_review", ["csv_no_data"], warns)
    sheet = {"index": 1, "name": "csv", "state": "visible", "max_row": n_rows, "max_col": n_cols,
             "cells": cells, "merged_ranges": [], "hidden_rows": [], "hidden_cols": []}
    return _result("ok", [], warns, [sheet])
