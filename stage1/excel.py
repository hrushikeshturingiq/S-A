"""Excel reader (.xlsx / .xlsm via openpyxl 3.1.5, legacy .xls via xlrd 2.0.2). Untrusted input.

Rules:
- Stored cell values only. Formulas are NEVER calculated (openpyxl data_only=True returns the value Excel saved;
  a formula without a saved value is reported as type "formula_no_cached_value"). Macros are NEVER run
  (keep_vba=False; xlrd ignores VBA).
- External links ignored (keep_links=False). Hidden sheets / rows / columns are reported AND still read.
- Password-protected workbooks -> needs_password (OOXML encryption is caught in intake; .xls FILEPASS here).
- Limits: zip limits in intake; sheets / rows / columns / cells / time here. A limit hit -> needs_review.
- Each sheet is data: sheet name, 1-based row/col positions, typed values (number, string, bool, datetime,
  date, time, duration, error). Merged ranges are reported, never filled in or guessed.
- Language neutral: no header detection, no date parsing of text. Dates only come from Excel's own date
  formats (number format code), which do not depend on a language.
- No logging here; the caller logs counts and reason codes only (never cell values or sheet names).
- XML attack protection: openpyxl uses defusedxml (installed) -> entity bombs / external entities are refused.
"""
from __future__ import annotations

import datetime as _dt
import io
import warnings
from typing import Any

_OK, _REVIEW, _PASSWORD = "ok", "needs_review", "needs_password"


class _Limit(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _result(status: str, reasons: list[str] | None = None, warnings_: list[str] | None = None,
            sheets: list[dict] | None = None) -> dict:
    sheets = sheets or []
    return {
        "status": status,
        "reasons": reasons or [],
        "warnings": warnings_ or [],
        "sheets": sheets,
        "counts": {
            "sheets": len(sheets),
            "hidden_sheets": sum(1 for s in sheets if s["state"] != "visible"),
            "cells": sum(len(s["cells"]) for s in sheets),
            "merged_ranges": sum(len(s["merged_ranges"]) for s in sheets),
            "hidden_rows": sum(len(s["hidden_rows"]) for s in sheets),
            "hidden_cols": sum(len(s["hidden_cols"]) for s in sheets),
            "formula_no_cached_value": sum(1 for s in sheets for c in s["cells"]
                                           if c["type"] == "formula_no_cached_value"),
        },
    }


def _typed(value: Any) -> tuple[Any, str]:
    if isinstance(value, bool):
        return value, "bool"
    if isinstance(value, (int, float)):
        return value, "number"
    if isinstance(value, _dt.datetime):
        return value, "datetime"
    if isinstance(value, _dt.date):
        return value, "date"
    if isinstance(value, _dt.time):
        return value, "time"
    if isinstance(value, _dt.timedelta):
        return value, "duration"
    return str(value), "string"


def _check_sheet_limits(rows: int, cols: int, lim: dict) -> None:
    if rows > lim["max_rows_per_sheet"]:
        raise _Limit("too_many_rows")
    if cols > lim["max_cols_per_sheet"]:
        raise _Limit("too_many_cols")


# --------------------------------------------------------------------------- xlsx / xlsm
def _xlsx_prescan(data: bytes, lim: dict) -> set[tuple[int, int, int]]:
    """Streaming pass (read_only): enforce limits BEFORE the full load; collect formula cell positions."""
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(data), read_only=True, keep_vba=False, data_only=False, keep_links=False)
    formulas: set[tuple[int, int, int]] = set()
    try:
        if len(wb.sheetnames) > lim["max_sheets"]:
            raise _Limit("too_many_sheets")
        total = 0
        for si, ws in enumerate(wb.worksheets):
            if not hasattr(ws, "iter_rows"):          # chartsheet: no cells
                continue
            for r, row in enumerate(ws.iter_rows(), start=1):
                _check_sheet_limits(r, len(row), lim)
                for cell in row:
                    if cell.value is None:
                        continue
                    total += 1
                    if total > lim["max_cells"]:
                        raise _Limit("too_many_cells")
                    if cell.data_type == "f":            # Excel's own cell type, not "text starting with ="
                        formulas.add((si, cell.row, cell.column))
    finally:
        wb.close()
    return formulas


def _read_xlsx(data: bytes, cfg: dict) -> dict:
    from openpyxl import load_workbook
    from openpyxl.utils import column_index_from_string

    lim = cfg["excel_limits"]
    warns: list[str] = []
    formulas = _xlsx_prescan(data, lim)
    wb = load_workbook(io.BytesIO(data), read_only=False, keep_vba=False, data_only=True, keep_links=False,
                       rich_text=False)
    sheets = []
    try:
        for si, ws in enumerate(wb.worksheets):
            sheet: dict[str, Any] = {"index": si + 1, "name": ws.title, "state": ws.sheet_state,
                                     "max_row": ws.max_row, "max_col": ws.max_column, "cells": [],
                                     "merged_ranges": [], "hidden_rows": [], "hidden_cols": []}
            if getattr(ws, "protection", None) is not None and ws.protection.sheet:
                warns.append("sheet_protected")       # protection is not encryption: values are readable
            for row in ws.iter_rows():
                for cell in row:
                    pos = (si, cell.row, cell.column)
                    if cell.value is None:
                        if pos in formulas:
                            sheet["cells"].append({"row": cell.row, "col": cell.column, "value": None,
                                                   "type": "formula_no_cached_value"})
                        continue
                    if cell.data_type == "e":
                        value, typ = str(cell.value), "error"
                    else:
                        value, typ = _typed(cell.value)
                    item = {"row": cell.row, "col": cell.column, "value": value, "type": typ}
                    if pos in formulas:
                        item["from_formula"] = True     # value is what Excel stored, not recalculated
                    sheet["cells"].append(item)
            for rng in ws.merged_cells.ranges:
                sheet["merged_ranges"].append({"first_row": rng.min_row, "first_col": rng.min_col,
                                               "last_row": rng.max_row, "last_col": rng.max_col})
            sheet["hidden_rows"] = sorted(r for r, d in ws.row_dimensions.items() if d.hidden)
            hidden_cols: set[int] = set()
            for key, d in ws.column_dimensions.items():
                if d.hidden:
                    lo = d.min or column_index_from_string(key)
                    hi = d.max or lo
                    hidden_cols.update(range(lo, min(hi, lim["max_cols_per_sheet"]) + 1))
            sheet["hidden_cols"] = sorted(hidden_cols)
            sheets.append(sheet)
        for cs in getattr(wb, "chartsheets", []):
            warns.append("chartsheet_not_read")
    finally:
        wb.close()
    if any(s["state"] != "visible" for s in sheets):
        warns.append("hidden_sheets")
    if any(s["hidden_rows"] or s["hidden_cols"] for s in sheets):
        warns.append("hidden_rows_or_cols")
    if any(s["merged_ranges"] for s in sheets):
        warns.append("merged_cells")
    if formulas:
        warns.append("formulas_not_recalculated")
    return _result(_OK, [], sorted(set(warns)), sheets)


# --------------------------------------------------------------------------- legacy xls
def _read_xls(data: bytes, cfg: dict) -> dict:
    import xlrd
    from xlrd.biffh import XLRDError, error_text_from_code

    lim = cfg["excel_limits"]
    warns: list[str] = []
    log = io.StringIO()   # xlrd writes diagnostics here instead of stdout
    try:
        book = xlrd.open_workbook(file_contents=data, formatting_info=True, logfile=log, verbosity=0,
                                  ragged_rows=True)
        formatting = True
    except XLRDError as e:
        if "encrypted" in str(e).lower():
            return _result(_PASSWORD, ["encrypted_workbook"])
        raise
    except Exception:  # noqa: BLE001 - formatting records damaged/missing: read values only
        book = xlrd.open_workbook(file_contents=data, formatting_info=False, logfile=log, verbosity=0,
                                  ragged_rows=True)
        formatting = False
        warns.append("xls_formatting_unavailable")   # hidden rows/cols + merged cells cannot be reported
    try:
        if book.nsheets > lim["max_sheets"]:
            raise _Limit("too_many_sheets")
        total = 0
        sheets = []
        for si in range(book.nsheets):
            sh = book.sheet_by_index(si)
            _check_sheet_limits(sh.nrows, sh.ncols, lim)
            state = {0: "visible", 1: "hidden", 2: "veryHidden"}.get(sh.visibility, "hidden")
            sheet: dict[str, Any] = {"index": si + 1, "name": sh.name, "state": state, "max_row": sh.nrows,
                                     "max_col": sh.ncols, "cells": [], "merged_ranges": [],
                                     "hidden_rows": [], "hidden_cols": []}
            for r in range(sh.nrows):
                for c in range(sh.row_len(r)):
                    cell = sh.cell(r, c)
                    t = cell.ctype
                    if t in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                        continue
                    total += 1
                    if total > lim["max_cells"]:
                        raise _Limit("too_many_cells")
                    if t == xlrd.XL_CELL_TEXT:
                        value, typ = cell.value, "string"
                    elif t == xlrd.XL_CELL_NUMBER:
                        value, typ = cell.value, "number"
                    elif t == xlrd.XL_CELL_DATE:
                        if 0 <= cell.value < 1:
                            dt = xlrd.xldate.xldate_as_datetime(cell.value, book.datemode)
                            value, typ = dt.time(), "time"
                        else:
                            value, typ = xlrd.xldate.xldate_as_datetime(cell.value, book.datemode), "datetime"
                    elif t == xlrd.XL_CELL_BOOLEAN:
                        value, typ = bool(cell.value), "bool"
                    elif t == xlrd.XL_CELL_ERROR:
                        value, typ = error_text_from_code.get(cell.value, "#ERR"), "error"
                    else:
                        value, typ = str(cell.value), "string"
                    sheet["cells"].append({"row": r + 1, "col": c + 1, "value": value, "type": typ})
            if formatting:
                for rlo, rhi, clo, chi in sh.merged_cells:          # half-open -> 1-based inclusive
                    sheet["merged_ranges"].append({"first_row": rlo + 1, "first_col": clo + 1,
                                                   "last_row": rhi, "last_col": chi})
                sheet["hidden_rows"] = sorted(r + 1 for r, info in sh.rowinfo_map.items() if info.hidden)
                sheet["hidden_cols"] = sorted(c + 1 for c, info in sh.colinfo_map.items() if info.hidden)
            sheets.append(sheet)
    finally:
        book.release_resources()
    if any(s["state"] != "visible" for s in sheets):
        warns.append("hidden_sheets")
    if any(s["hidden_rows"] or s["hidden_cols"] for s in sheets):
        warns.append("hidden_rows_or_cols")
    if any(s["merged_ranges"] for s in sheets):
        warns.append("merged_cells")
    return _result(_OK, [], sorted(set(warns)), sheets)


# --------------------------------------------------------------------------- entry point
def read_workbook(data: bytes, kind: str, cfg: dict) -> dict:
    """kind: "xlsx" (also .xlsm) or "xls". Never raises for bad input; returns status/reasons/warnings/sheets.
    Runs inside the caller's worker process (intake applies the time limit)."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")      # library warnings can quote workbook parts: never print them
            return _read_xlsx(data, cfg) if kind == "xlsx" else _read_xls(data, cfg)
    except _Limit as e:
        return _result(_REVIEW, [e.code])
    except Exception as e:  # noqa: BLE001
        if _is_hostile_xml(e):
            return _result(_REVIEW, ["hostile_content"])
        return _result(_REVIEW, ["damaged_workbook"])


_HOSTILE = ("EntitiesForbidden", "DTDForbidden", "ExternalReferenceForbidden", "NotSupportedError")


def _is_hostile_xml(e: BaseException) -> bool:
    """defusedxml refusals, also when a library re-raises them wrapped (openpyxl raises ValueError
    'from' the defusedxml error), so walk __cause__ / __context__."""
    seen = set()
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if type(e).__name__ in _HOSTILE or type(e).__module__.startswith("defusedxml"):
            return True
        e = e.__cause__ or e.__context__
    return False
