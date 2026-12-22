"""Table diagnostics: counts only (user rule 2026-12-21). REPORT ONLY: nothing here changes or drops a table.

Input: one table result in the common shape of stage1.tables (rows of cells with bbox, bbox_units, text, empty)
and the page's WORD BOXES (no word text) in the same unit as the table's boxes. Output: numbers and fixed
pattern codes only. Cell text is read here only to test for emptiness and for an internal line break; it is
never returned, printed or logged.

Checks per method on a page:
  rows       total, all-empty rows, empty rows between two non-empty rows, leading/trailing empty rows,
             pattern code: none | alternating | trailing_only | leading_only | edges_only | scattered
  columns    per-row column count (colspans summed): mode, min, max, rows that differ from the mode
  cut words  word boxes that cross an internal column line (and their share of the words inside the table);
             non-empty cells whose left or right edge falls inside a word box (cell starts/ends mid-word)
  merged     non-empty cells holding more than one text line (a line break in the cell text, or word boxes
             on more than one text line inside the cell box); rows with at least one such cell
Thresholds for the recommendation live in config `table_diagnostics:` (report-only placeholders).
"""
from __future__ import annotations

from collections import Counter
from typing import Any

import numpy as np

PATTERNS = ("none", "alternating", "trailing_only", "leading_only", "edges_only", "scattered")


# --------------------------------------------------------------------------- rows
def _row_empty(row: list[dict]) -> bool:
    return all(c.get("empty", not (c.get("text") or "").strip()) for c in row)


def row_stats(rows: list[list[dict]]) -> dict[str, Any]:
    flags = [_row_empty(r) for r in rows]
    n, n_empty = len(flags), sum(flags)
    filled = [i for i, e in enumerate(flags) if not e]
    if not filled:
        return {"rows": n, "empty_rows": n_empty, "empty_between": 0, "empty_leading": n_empty,
                "empty_trailing": 0, "empty_pattern": "none" if n_empty == 0 else "scattered"}
    first, last = filled[0], filled[-1]
    between = sum(1 for i, e in enumerate(flags) if e and first < i < last)
    leading, trailing = first, n - 1 - last
    if n_empty == 0:
        pattern = "none"
    elif between == 0:
        pattern = "edges_only" if leading and trailing else ("leading_only" if leading else "trailing_only")
    else:
        # alternating: inside the filled span, nearly every gap between two filled rows is exactly one empty row
        span = flags[first:last + 1]
        gaps = sum(1 for a, b in zip(span, span[1:]) if a != b)
        pattern = "alternating" if between >= 2 and gaps >= 0.8 * 2 * between and \
            between >= 0.5 * (len(filled) - 1) else "scattered"
    return {"rows": n, "empty_rows": n_empty, "empty_between": between, "empty_leading": leading,
            "empty_trailing": trailing, "empty_pattern": pattern}


# --------------------------------------------------------------------------- columns
def col_stats(rows: list[list[dict]]) -> dict[str, Any]:
    counts = [sum(int(c.get("colspan", 1) or 1) for c in r) for r in rows]
    if not counts:
        return {"cols_mode": 0, "cols_min": 0, "cols_max": 0, "rows_off_mode": 0}
    mode = Counter(counts).most_common(1)[0][0]
    return {"cols_mode": mode, "cols_min": min(counts), "cols_max": max(counts),
            "rows_off_mode": sum(1 for c in counts if c != mode)}


# --------------------------------------------------------------------------- geometry helpers
def column_lines(rows: list[list[dict]]) -> list[float]:
    """Internal column boundaries: for each column index > 0, the median left edge of its cells that have a box."""
    lefts: dict[int, list[float]] = {}
    for r in rows:
        for c in r:
            if c.get("bbox") and int(c.get("col", 0)) > 0:
                lefts.setdefault(int(c["col"]), []).append(float(c["bbox"][0]))
    return sorted(float(np.median(v)) for v in lefts.values())


def _inside(word, box, frac: float = 0.5) -> bool:
    """Word box mostly (by area) inside box."""
    ix = max(0.0, min(word[2], box[2]) - max(word[0], box[0]))
    iy = max(0.0, min(word[3], box[3]) - max(word[1], box[1]))
    area = max(1e-9, (word[2] - word[0]) * (word[3] - word[1]))
    return ix * iy / area >= frac


def _v_overlap(word, box) -> bool:
    cy = (word[1] + word[3]) / 2
    return box[1] <= cy <= box[3]


def _lines_in(words: list[list[float]]) -> int:
    """Number of text lines among word boxes (vertical centres more than half a word height apart)."""
    if not words:
        return 0
    h = float(np.median([w[3] - w[1] for w in words])) or 1.0
    cys = sorted((w[1] + w[3]) / 2 for w in words)
    lines, last = 1, cys[0]
    for cy in cys[1:]:
        if cy - last > 0.5 * h:
            lines += 1
            last = cy
    return lines


def cut_stats(rows: list[list[dict]], table_bbox, words: list[list[float]] | None) -> dict[str, Any]:
    if words is None or table_bbox is None:
        return {"words_in_table": None, "words_cut": None, "words_cut_pct": None, "cells_mid_word": None,
                "cells_mid_word_pct": None}
    tb = [float(v) for v in table_bbox]
    in_table = [w for w in words if _inside(w, tb)]
    lines = column_lines(rows)
    hs = [w[3] - w[1] for w in in_table] or [1.0]
    tol = 0.15 * float(np.median(hs))               # a box must cross a line by more than this on both sides
    cut = sum(1 for w in in_table if any(w[0] < x - tol and w[2] > x + tol for x in lines))
    cells = [c for r in rows for c in r if not c.get("empty") and c.get("bbox")]
    mid = 0
    for c in cells:
        b = [float(v) for v in c["bbox"]]
        # the cell's left or right edge falls inside a word on the same text line (word parts on both sides)
        if any(_v_overlap(w, b) and any(w[0] < e - tol and w[2] > e + tol for e in (b[0], b[2])) for w in in_table):
            mid += 1
    n_w, n_c = len(in_table), len(cells)
    return {"words_in_table": n_w, "words_cut": cut, "words_cut_pct": round(100.0 * cut / n_w, 2) if n_w else 0.0,
            "cells_mid_word": mid, "cells_mid_word_pct": round(100.0 * mid / n_c, 2) if n_c else 0.0}


def merged_stats(rows: list[list[dict]], words: list[list[float]] | None) -> dict[str, Any]:
    multi_cells, rows_with = 0, 0
    nonempty = 0
    for r in rows:
        row_hit = False
        for c in r:
            if c.get("empty") or not (c.get("text") or "").strip():
                continue
            nonempty += 1
            multi = "\n" in (c.get("text") or "").strip()
            if not multi and words is not None and c.get("bbox"):
                b = [float(v) for v in c["bbox"]]
                multi = _lines_in([w for w in words if _inside(w, b)]) > 1
            if not multi and c.get("review_reason") == "stacked_lines_in_cell":
                multi = True
            if multi:
                multi_cells += 1
                row_hit = True
        rows_with += row_hit
    return {"multiline_cells": multi_cells,
            "multiline_cells_pct": round(100.0 * multi_cells / nonempty, 2) if nonempty else 0.0,
            "rows_with_multiline_cell": rows_with}


# --------------------------------------------------------------------------- one method on one page
def diagnose_tables(tables: list[dict], words: list[list[float]] | None) -> dict[str, Any]:
    """Aggregate counts over every table a method returned on a page."""
    out: dict[str, Any] = {"tables": len(tables),
                           "empty_rows_dropped": sum(int(t.get("empty_rows_dropped", 0) or 0) for t in tables)}
    if not tables:
        return out
    per = []
    for t in tables:
        rows = t.get("rows") or []
        d = {**row_stats(rows), **col_stats(rows), **cut_stats(rows, t.get("bbox"), words),
             **merged_stats(rows, words)}
        per.append(d)
    for k in ("rows", "empty_rows", "empty_between", "empty_leading", "empty_trailing", "rows_off_mode",
              "multiline_cells", "rows_with_multiline_cell"):
        out[k] = sum(d[k] for d in per)
    for k in ("words_in_table", "words_cut", "cells_mid_word"):
        vals = [d[k] for d in per if d[k] is not None]
        out[k] = sum(vals) if vals else None
    out["words_cut_pct"] = round(100.0 * out["words_cut"] / out["words_in_table"], 2) \
        if out.get("words_in_table") else (None if out.get("words_in_table") is None else 0.0)
    cells = sum(1 for t in tables for r in t.get("rows") or [] for c in r if not c.get("empty"))
    out["cells_nonempty"] = cells
    out["cells_mid_word_pct"] = round(100.0 * out["cells_mid_word"] / cells, 2) \
        if out.get("cells_mid_word") is not None and cells else (None if out.get("cells_mid_word") is None else 0.0)
    out["multiline_cells_pct"] = round(100.0 * out["multiline_cells"] / cells, 2) if cells else 0.0
    out["cols_mode"] = Counter(d["cols_mode"] for d in per).most_common(1)[0][0]
    out["cols_min"] = min(d["cols_min"] for d in per)
    out["cols_max"] = max(d["cols_max"] for d in per)
    pats = Counter(d["empty_pattern"] for d in per)
    out["empty_pattern"] = pats.most_common(1)[0][0] if len(pats) == 1 else "mixed:" + "+".join(sorted(pats))
    return out


# --------------------------------------------------------------------------- recommendation (counts only)
def recommend(method: str, agg: dict[str, Any], th: dict[str, float]) -> str:
    """One plain line from aggregated counts. Report only; never applied."""
    if not agg.get("tables"):
        return f"{method}: no table found on the analysed pages"
    notes = []
    cut_pct = agg.get("words_cut_pct")
    mid_pct = agg.get("cells_mid_word_pct")
    if (cut_pct or 0) > th["max_words_cut_pct"] or (mid_pct or 0) > th["max_cells_mid_word_pct"]:
        notes.append(f"column boundaries need a different method ({cut_pct}% of words cut, "
                     f"{mid_pct}% of cells start or end mid-word)")
    if agg.get("multiline_cells_pct", 0) > th["max_multiline_cells_pct"]:
        notes.append(f"row boundaries need checking ({agg['multiline_cells_pct']}% of cells hold several lines)")
    rows = agg.get("rows", 0) or 0
    if rows and 100.0 * agg.get("rows_off_mode", 0) / rows > th["max_rows_off_mode_pct"]:
        notes.append(f"column count is unstable ({agg['rows_off_mode']} of {rows} rows differ from the usual count)")
    if agg.get("empty_rows"):
        safe = "safe to drop (every cell in them is empty)" if not notes else \
            "safe to drop as rows (every cell empty), but the problems above remain"
        notes.append(f"{agg['empty_rows']} empty rows ({agg['empty_between']} between filled rows) are {safe}")
    if agg.get("empty_rows_dropped"):
        notes.append(f"{agg['empty_rows_dropped']} all-empty rows were already dropped by the pipeline")
    if not notes or all("already dropped" in n for n in notes):
        notes.insert(0, "structure looks consistent on these counts")
    return f"{method}: " + "; ".join(notes)


def sum_aggregates(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Sum per-page results of one method into one aggregate (percentages recomputed from the sums)."""
    keys = ("tables", "empty_rows_dropped", "rows", "empty_rows", "empty_between", "rows_off_mode", "multiline_cells", "cells_nonempty",
            "words_in_table", "words_cut", "cells_mid_word")
    out: dict[str, Any] = {k: sum((d.get(k) or 0) for d in items) for k in keys}
    out["words_cut_pct"] = round(100.0 * out["words_cut"] / out["words_in_table"], 2) if out["words_in_table"] else 0.0
    out["cells_mid_word_pct"] = round(100.0 * out["cells_mid_word"] / out["cells_nonempty"], 2) \
        if out["cells_nonempty"] else 0.0
    out["multiline_cells_pct"] = round(100.0 * out["multiline_cells"] / out["cells_nonempty"], 2) \
        if out["cells_nonempty"] else 0.0
    return out
