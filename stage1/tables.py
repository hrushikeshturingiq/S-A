"""Stage 1, build step 4: table extraction, three methods, switchable (config `tables.method`).

  ppstructure  PP-Structure (layout + SLANet table structure + its own OCR) on the preprocessed image.  OCR pages.
  position     Groups boxes into rows and columns by position. Works on OCR boxes (px) and on text-layer
               lines (pt), so it applies to both page kinds.
  pdfplumber   pdfplumber table finder on the PDF text layer (strategies from config, e.g. lines, then text).
               Text-layer pages only. Runs in a worker process with a time limit (untrusted PDFs).
  compare      runs every method that applies to the page and keeps all results side by side;
               `tables.primary` names the one later code should read until real samples decide.

Every table has the same shape, whatever the method:
  {"method", "bbox", "bbox_units", "n_rows", "n_cols", "confidence", "needs_review",
   "rows": [[{"row", "col", "rowspan", "colspan", "text", "bbox", "confidence", "confidence_source",
              "needs_review", "empty"}]]}
A non-empty cell always has a confidence; below ocr.confidence_threshold it is needs_review. An empty cell has
confidence None and empty True (there is no field to be confident about). Boxes keep their own unit
("px" for OCR / preprocessed image, "pt" for the text layer); conversion only in stage1/units.py.
No tuning here: the grouping factors in config are placeholders.
"""
from __future__ import annotations

import time
from html.parser import HTMLParser
from typing import Any

import numpy as np

from stage1.logging_setup import log_event

METHODS = ("ppstructure", "position", "pdfplumber")


# --------------------------------------------------------------------------- helpers
def _cell(row: int, col: int, text: str, bbox, units: str, conf: float | None, source: str, thr: float,
          rowspan: int = 1, colspan: int = 1) -> dict:
    text = (text or "").strip()
    empty = text == ""
    if empty:
        conf, source = None, "empty_cell"
    return {"row": row, "col": col, "rowspan": rowspan, "colspan": colspan, "text": text,
            "bbox": None if bbox is None else [round(float(v), 2) for v in bbox], "bbox_units": units,
            "confidence": None if conf is None else round(float(conf), 4), "confidence_source": source,
            "needs_review": (not empty) and (conf is None or conf < thr), "empty": empty}


def _drop_empty_rows(rows: list[list[dict]], enabled: bool) -> tuple[list[list[dict]], int]:
    """Remove rows whose every cell is empty (lossless: no text is removed). Row numbers are renumbered; the
    count is recorded on the table as empty_rows_dropped (user approval 2026-12-21)."""
    if not enabled:
        return rows, 0
    kept = [r for r in rows if not all(c["empty"] for c in r)]
    for ri, r in enumerate(kept):
        for c in r:
            c["row"] = ri
    return kept, len(rows) - len(kept)


def _finish_table(method: str, rows: list[list[dict]], bbox, units: str, thr: float, extra: dict | None = None,
                  drop_empty: bool = False) -> dict:
    rows, dropped = _drop_empty_rows(rows, drop_empty)
    confs = [c["confidence"] for r in rows for c in r if not c["empty"] and c["confidence"] is not None]
    n_cols = max((sum(c["colspan"] for c in r) for r in rows), default=0)
    conf = min(confs) if confs else None
    empty_rows = sum(1 for r in rows if all(c["empty"] for c in r))
    t = {"method": method, "empty_rows": empty_rows, "empty_rows_dropped": dropped, "bbox": None if bbox is None else [round(float(v), 2) for v in bbox], "bbox_units": units,
         "n_rows": len(rows), "n_cols": n_cols, "confidence": conf,
         "needs_review": any(c["needs_review"] for r in rows for c in r) or conf is None, "rows": rows}
    t.update(extra or {})
    return t


def _box_of(poly) -> list[float]:
    a = np.asarray(poly, dtype=float).reshape(-1, 2)
    return [float(a[:, 0].min()), float(a[:, 1].min()), float(a[:, 0].max()), float(a[:, 1].max())]


def _centre_in(b_item, b_cell) -> bool:
    cx, cy = (b_item[0] + b_item[2]) / 2, (b_item[1] + b_item[3]) / 2
    return b_cell[0] <= cx <= b_cell[2] and b_cell[1] <= cy <= b_cell[3]


# --------------------------------------------------------------------------- PP-Structure HTML
class _TableHTML(HTMLParser):
    """Reads SLANet's <table> HTML into rows of {text, rowspan, colspan}. Stdlib parser, no eval."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[list[dict]] = []
        self._cell: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "tr":
            self.rows.append([])
        elif tag in ("td", "th"):
            if not self.rows:
                self.rows.append([])
            self._cell = {"text": "", "rowspan": int(a.get("rowspan") or 1), "colspan": int(a.get("colspan") or 1)}

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            self.rows[-1].append(self._cell)
            self._cell = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell["text"] += data


def parse_table_html(html: str) -> list[list[dict]]:
    p = _TableHTML()
    p.feed(html or "")
    return [r for r in p.rows if r]


def _grid_positions(rows: list[list[dict]]) -> list[list[tuple[int, int]]]:
    """(row, col) start of every cell, honouring rowspan/colspan (HTML table layout)."""
    taken: set[tuple[int, int]] = set()
    out = []
    for r, row in enumerate(rows):
        c, pos = 0, []
        for cell in row:
            while (r, c) in taken:
                c += 1
            pos.append((r, c))
            for dr in range(cell["rowspan"]):
                for dc in range(cell["colspan"]):
                    taken.add((r + dr, c + dc))
            c += cell["colspan"]
        out.append(pos)
    return out


def _match_ocr_to_cells(structure_engine, res: dict) -> dict[int, list[tuple[float, list[float]]]]:
    """Cell index -> confidences of the OCR lines PP-Structure itself put in that cell. Uses PP-Structure's own
    matcher (same filter + IoU/L1 rule that builds the HTML text), so a cell's confidence comes from exactly the
    lines whose text it shows. Falls back to 'box centre inside cell' if the matcher is not reachable."""
    boxes = np.asarray(res.get("boxes", []), dtype=float).reshape(-1, 4)
    recs = list(res.get("rec_res", []))
    cells = np.asarray(res.get("cell_bbox", []), dtype=float)
    if len(boxes) == 0 or len(cells) == 0:
        return {}
    m = getattr(getattr(structure_engine, "table_system", None), "match", None)
    if m is not None and hasattr(m, "match_result"):
        if getattr(m, "filter_ocr_result", False):
            boxes, recs = m._filter_ocr_result(cells, boxes, recs)
        idx = m.match_result(boxes, cells)
    else:
        cb = [_box_of(c) for c in cells]
        idx: dict[int, list[int]] = {}
        for i, b in enumerate(boxes):
            for k, c in enumerate(cb):
                if _centre_in(b, c):
                    idx.setdefault(k, []).append(i)
                    break
    return {k: [(float(recs[i][1]), [float(x) for x in boxes[i]]) for i in v] for k, v in idx.items()}


def _stacked(boxes: list[list[float]]) -> bool:
    """True when the lines in one cell sit on different text rows (vertical centres apart by more than half a
    line height). Either a wrapped cell or merged table rows: the structure model cannot tell us which."""
    if len(boxes) < 2:
        return False
    h = float(np.median([b[3] - b[1] for b in boxes])) or 1.0
    cys = sorted((b[1] + b[3]) / 2 for b in boxes)
    return (cys[-1] - cys[0]) > 0.5 * h


def tables_ppstructure(structure_engine, img: np.ndarray, cfg: dict) -> list[dict]:
    """Run PP-Structure on the preprocessed image; return the table regions in the common shape (px)."""
    import cv2

    thr = float(cfg["ocr"]["confidence_threshold"])
    bgr = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR) if img.ndim == 2 else img
    regions = structure_engine(bgr, return_ocr_result_in_table=True)
    tables = []
    for reg in regions or []:
        if str(reg.get("type", "")).lower() != "table" or not isinstance(reg.get("res"), dict):
            continue
        res = reg["res"]
        x0, y0 = float(reg["bbox"][0]), float(reg["bbox"][1])
        html_rows = parse_table_html(res.get("html", ""))
        cell_boxes = [_box_of(b) for b in res.get("cell_bbox", [])]
        matched = _match_ocr_to_cells(structure_engine, res)
        positions = _grid_positions(html_rows)
        rows, k = [], 0
        for r, html_row in enumerate(html_rows):
            out_row = []
            for cell, (rr, cc) in zip(html_row, positions[r]):
                cb = cell_boxes[k] if k < len(cell_boxes) else None
                k += 1
                bbox = None if cb is None else [cb[0] + x0, cb[1] + y0, cb[2] + x0, cb[3] + y0]
                hits = matched.get(k - 1, [])
                if hits:
                    conf, src = min(h[0] for h in hits), "ocr_min_in_cell"
                else:                                   # text in the HTML but no OCR line assigned: not trusted
                    conf, src = 0.0, "text_without_ocr_box"
                c = _cell(rr, cc, cell["text"], bbox, "px", conf, src, thr, cell["rowspan"], cell["colspan"])
                if not c["empty"] and _stacked([h[1] for h in hits]):
                    # OCR confidence says the TEXT is right; it says nothing about the STRUCTURE
                    c["needs_review"], c["review_reason"] = True, "stacked_lines_in_cell"
                out_row.append(c)
            rows.append(out_row)
        tables.append(_finish_table("ppstructure", rows, reg["bbox"], "px", thr,
                                    {"layout_score": round(float(reg.get("score", 0.0)), 4),
                                     "stacked_line_cells": sum(1 for r in rows for c in r
                                                               if c.get("review_reason") == "stacked_lines_in_cell"),
                                     "cell_boxes_vs_cells": [len(cell_boxes), sum(len(r) for r in html_rows)]},
                                    drop_empty=bool(cfg["tables"].get("drop_empty_rows", False))))
    return tables


# --------------------------------------------------------------------------- position-based grouping
def group_rows(items: list[dict], row_tol: float) -> list[list[dict]]:
    """Group boxes into rows: same row when the vertical centre is within row_tol x median box height of the
    row's running mean centre. Rows sorted top to bottom, items left to right."""
    if not items:
        return []
    h = float(np.median([it["bbox"][3] - it["bbox"][1] for it in items])) or 1.0
    rows: list[list[dict]] = []
    centres: list[float] = []
    for it in sorted(items, key=lambda i: (i["bbox"][1] + i["bbox"][3]) / 2):
        cy = (it["bbox"][1] + it["bbox"][3]) / 2
        if rows and abs(cy - centres[-1]) < row_tol * h:
            rows[-1].append(it)
            centres[-1] = float(np.mean([(i["bbox"][1] + i["bbox"][3]) / 2 for i in rows[-1]]))
        else:
            rows.append([it])
            centres.append(cy)
    return [sorted(r, key=lambda i: i["bbox"][0]) for r in rows]


def column_bands(rows: list[list[dict]], min_gap: float) -> list[list[float]]:
    """Column bands = union of the x-extents of boxes in multi-box rows, split where the gap between extents is
    >= min_gap x median box height. Single-box rows (titles, wrapped text) do not shape the columns."""
    boxes = [it["bbox"] for r in rows if len(r) >= 2 for it in r]
    if not boxes:
        return []
    h = float(np.median([b[3] - b[1] for b in boxes])) or 1.0
    bands: list[list[float]] = []
    for x0, _, x1, _ in sorted(boxes, key=lambda b: b[0]):
        if bands and x0 - bands[-1][1] < min_gap * h:
            bands[-1][1] = max(bands[-1][1], x1)
        else:
            bands.append([x0, x1])
    return bands


def _band_index(b, bands) -> int:
    """Band with the largest horizontal overlap; nearest centre if none overlaps."""
    best, best_ov = 0, -1.0
    for i, (x0, x1) in enumerate(bands):
        ov = min(b[2], x1) - max(b[0], x0)
        if ov > best_ov:
            best, best_ov = i, ov
    if best_ov <= 0:
        cx = (b[0] + b[2]) / 2
        best = int(np.argmin([abs(cx - (x0 + x1) / 2) for x0, x1 in bands]))
    return best


def tables_position(items: list[dict], units: str, cfg: dict) -> list[dict]:
    """Rows/columns from box positions. A table = a run of consecutive rows that each have >= min_cols boxes;
    runs with >= min_rows rows are reported. Boxes in the same row and column band are joined left to right
    and the cell confidence is the lowest of them."""
    p = cfg["tables"]["position"]
    thr = float(cfg["ocr"]["confidence_threshold"])
    whitespace = p.get("column_method", "extents") == "whitespace"
    # words closer than a word space are one phrase (a description stays together even when it spills over)
    join_gap = float(p.get("whitespace_min_gap", 0.6)) if whitespace else float(p["min_col_gap"])
    raw_rows = group_rows([it for it in items if it.get("text", "").strip()], float(p["row_tolerance"]))
    phrase_rows = [merge_phrases(r, join_gap) for r in raw_rows]
    runs = find_runs([len(r) for r in phrase_rows], int(p["min_cols"]), int(p["min_rows"]),
                     int(p.get("max_continuation_rows", 0)))
    tables = []
    for idx in runs:
        run = [phrase_rows[i] for i in idx]
        if whitespace:
            bands, gaps = whitespace_bands(run, float(p.get("max_cross_ratio", 0.1)),
                                           float(p.get("whitespace_min_gap", 0.6)))
            extra = {"column_method": "whitespace", "boxes_crossing_gaps": _crossing(run, gaps)}
        else:
            bands = column_bands(run, float(p["min_col_gap"]))
            extra = {"column_method": "extents"}
        extra["continuation_rows"] = sum(1 for i in idx if len(phrase_rows[i]) < int(p["min_cols"]))
        out_rows = []
        for ri, r in enumerate(run):
            cells: dict[int, list[dict]] = {}
            for it in sorted(r, key=lambda i: i["bbox"][0]):
                cells.setdefault(_centre_band(it["bbox"], bands) if whitespace else _band_index(it["bbox"], bands),
                                 []).append(it)
            out_row = []
            for ci in range(len(bands)):
                got = cells.get(ci, [])
                if got:
                    bb = [min(i["bbox"][0] for i in got), min(i["bbox"][1] for i in got),
                          max(i["bbox"][2] for i in got), max(i["bbox"][3] for i in got)]
                    confs = [i["confidence"] for i in got if i.get("confidence") is not None]
                    conf = min(confs) if confs else None
                    src = got[0].get("confidence_source", "ocr") if conf is not None else "no_confidence"
                    out_row.append(_cell(ri, ci, " ".join(i["text"] for i in got), bb, units, conf, src, thr))
                else:
                    out_row.append(_cell(ri, ci, "", None, units, None, "empty_cell", thr))
            out_rows.append(out_row)
        all_b = [it["bbox"] for r in run for it in r]
        bbox = [min(b[0] for b in all_b), min(b[1] for b in all_b), max(b[2] for b in all_b), max(b[3] for b in all_b)]
        tables.append(_finish_table("position", out_rows, bbox, units, thr, extra,
                                    drop_empty=bool(cfg["tables"].get("drop_empty_rows", False))))
    return tables


def whitespace_bands(rows: list[list[dict]], max_cross_ratio: float, min_gap: float
                     ) -> tuple[list[list[float]], list[list[float]]]:
    """Column boundaries from vertical whitespace (approved 2026-12-21). The x-axis is cut into small bins; a bin's
    coverage = number of rows with a box over it. Bins covered by <= max_cross_ratio of the rows are 'low'. A run
    of low bins is a column gap, EXCEPT where boxes lie entirely inside it: those are a rarely used column, so
    the gap is split around them. Gaps narrower than min_gap x median box height are ignored (word spacing).
    A box that crosses a gap (spill-over text) does not merge two columns; it goes to the column holding its
    centre. Returns (bands, gaps) as [x0, x1] lists."""
    boxes = [it["bbox"] for r in rows for it in r]
    if not boxes:
        return [], []
    h = float(np.median([b[3] - b[1] for b in boxes])) or 1.0
    x0, x1 = min(b[0] for b in boxes), max(b[2] for b in boxes)
    step = max(h / 4.0, 1e-3)
    n = int(np.ceil((x1 - x0) / step)) + 1

    def span(b):
        a = int(np.floor((b[0] - x0) / step))
        return a, max(a + 1, int(np.ceil((b[2] - x0) / step)))

    cover = np.zeros(n, dtype=np.int32)
    for r in rows:
        m = np.zeros(n, dtype=bool)
        for it in r:
            a, e = span(it["bbox"])
            m[a:e] = True
        cover += m
    low = cover <= max_cross_ratio * len(rows)
    gaps: list[list[float]] = []
    i = 0
    while i < n:
        if not low[i]:
            i += 1
            continue
        j = i
        while j < n and low[j]:
            j += 1
        # boxes entirely inside this low run = a rarely used column; cut the run around them
        blocks = sorted(span(b) for b in boxes if span(b)[0] >= i and span(b)[1] <= j)
        cuts, cur = [], i
        for a, e in blocks:
            if a > cur:
                cuts.append((cur, a))
            cur = max(cur, e)
        if cur < j:
            cuts.append((cur, j))
        for a, e in cuts:
            if a > 0 and e < n and (e - a) * step >= min_gap * h:      # interior gaps only, wide enough
                gaps.append([x0 + a * step, x0 + e * step])
        i = j
    edges = [x0] + [v for g in gaps for v in g] + [x1]
    bands = [[edges[k], edges[k + 1]] for k in range(0, len(edges), 2)]
    # keep only bands that hold at least one box centre
    bands = [bd for bd in bands if any(bd[0] <= (b[0] + b[2]) / 2 <= bd[1] for b in boxes)]
    return bands, gaps


def _centre_band(b, bands) -> int:
    c = (b[0] + b[2]) / 2
    for i, (a, e) in enumerate(bands):
        if a <= c <= e:
            return i
    return min(range(len(bands)), key=lambda i: min(abs(c - bands[i][0]), abs(c - bands[i][1])))


def _crossing(rows: list[list[dict]], gaps: list[list[float]]) -> int:
    """Boxes that reach across a whole column gap (spill-over text)."""
    return sum(1 for r in rows for it in r
               if any(it["bbox"][0] < g[0] and it["bbox"][2] > g[1] for g in gaps))


def merge_phrases(row: list[dict], min_gap: float) -> list[dict]:
    """Join neighbouring boxes of one row whose horizontal gap is < min_gap x median box height (word spacing)
    into one phrase box, so a sentence counts as ONE box and only column-sized gaps separate cells.
    Text joined with a space, bbox = union, confidence = lowest."""
    if len(row) < 2:
        return row
    h = float(np.median([it["bbox"][3] - it["bbox"][1] for it in row])) or 1.0
    out = [dict(row[0])]
    for it in row[1:]:
        last = out[-1]
        if it["bbox"][0] - last["bbox"][2] < min_gap * h:
            confs = [c for c in (last.get("confidence"), it.get("confidence")) if c is not None]
            last.update(text=last["text"] + " " + it["text"],
                        bbox=[min(last["bbox"][0], it["bbox"][0]), min(last["bbox"][1], it["bbox"][1]),
                              max(last["bbox"][2], it["bbox"][2]), max(last["bbox"][3], it["bbox"][3])],
                        confidence=min(confs) if confs else None)
        else:
            out.append(dict(it))
    return out


def find_runs(counts: list[int], min_cols: int, min_rows: int, max_cont: int) -> list[list[int]]:
    """Row indices of each table. A table starts and ends on a row with >= min_cols boxes. Up to max_cont
    consecutive rows with fewer boxes (e.g. a wrapped description line) may sit inside it; a longer gap ends it.
    Leading/trailing short rows (titles, footers) are never part of a table. Runs need >= min_rows full rows."""
    runs, cur, gap = [], [], []
    for i, n in enumerate(counts):
        if n >= min_cols:
            if cur and gap and len(gap) <= max_cont:
                cur += gap
            elif cur and gap:
                if sum(1 for j in cur if counts[j] >= min_cols) >= min_rows:
                    runs.append(cur)
                cur = []
            cur.append(i)
            gap = []
        elif cur:
            gap.append(i)
    if cur and sum(1 for j in cur if counts[j] >= min_cols) >= min_rows:
        runs.append(cur)
    return runs


# --------------------------------------------------------------------------- pdfplumber (text-layer pages)
def _usual_cols(rows: list[list[dict]]) -> int:
    counts = [sum(1 for c in r if c["bbox"] is not None) for r in rows]
    counts = [c for c in counts if c]
    return max(set(counts), key=lambda v: (counts.count(v), v)) if counts else 0


def _pdfplumber_worker(data: bytes, page_index: int, strategies: list[str], min_data_rows: int = 2,
                       min_cols: int = 1) -> dict:
    """Runs in a worker process. Tries the strategies in order. A strategy is accepted when its largest table has
    at least min_data_rows rows below the first (header) row AND its usual column count is >= min_cols
    (approved 2026-12-21: a 1-column boxed area is not a transaction table); otherwise the next strategy is tried too (e.g. a
    ruled header box over an unruled body). If none is accepted, the result with the most rows is kept.
    Returns raw tables: cells (bbox in pt, top-left origin) + text, and which strategies were tried."""
    import io

    import pdfplumber

    tried, best = [], None
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        page = pdf.pages[page_index]
        for strat in strategies:
            found = page.find_tables({"vertical_strategy": strat, "horizontal_strategy": strat})
            out = []
            for t in found:
                text_rows = t.extract()
                rows = []
                for r_obj, r_txt in zip(t.rows, text_rows):
                    rows.append([{"bbox": None if cb is None else list(cb), "text": tx or ""}
                                 for cb, tx in zip(r_obj.cells, r_txt)])
                out.append({"bbox": list(t.bbox), "rows": rows})
            largest = max(out, key=lambda t: len(t["rows"])) if out else None
            most = len(largest["rows"]) if largest else 0
            ucols = _usual_cols(largest["rows"]) if largest else 0
            tried.append({"strategy": strat, "tables": len(out), "max_rows": most, "usual_cols": ucols})
            if out and (best is None or most > best[2]):
                best = (strat, out, most)
            if out and most - 1 >= min_data_rows and ucols >= min_cols:
                return {"strategy": strat, "tables": out, "tried": tried, "accepted": True}
    if best is None:
        return {"strategy": None, "tables": [], "tried": tried, "accepted": False}
    return {"strategy": best[0], "tables": best[1], "tried": tried, "accepted": False}


def tables_pdfplumber(data: bytes, page_index: int, page_conf: float, cfg: dict) -> tuple[list[dict], str | None]:
    """pdfplumber cells get the page's text-layer cleanliness as confidence (a text layer has no OCR score).
    Cells that pdfplumber reports as None (covered by a merged cell) are left out; their area is the span."""
    from stage1.worker import run_isolated

    thr = float(cfg["ocr"]["confidence_threshold"])
    pc = cfg["tables"].get("pdfplumber", {})
    raw = run_isolated(_pdfplumber_worker, (data, page_index, list(pc.get("strategies", ["lines", "text"])),
                                            int(pc.get("min_data_rows", 2)), int(pc.get("min_cols", 1))),
                       float(pc.get("timeout_s", 60)), cfg, cfg["pdf_limits"]["use_worker_process"])
    tables = []
    for t in raw["tables"]:
        rows = []
        for ri, r in enumerate(t["rows"]):
            rows.append([_cell(ri, ci, c["text"], c["bbox"], "pt", page_conf, "text_layer_cleanliness", thr)
                         for ci, c in enumerate(r) if c["bbox"] is not None])
        tables.append(_finish_table("pdfplumber", rows, t["bbox"], "pt", thr,
                                    {"strategy": raw["strategy"], "strategies_tried": raw["tried"],
                                     "strategy_accepted": raw["accepted"]},
                                    drop_empty=bool(cfg["tables"].get("drop_empty_rows", False))))
    return tables, raw["strategy"]


def _pdf_words_worker(data: bytes, page_index: int) -> list[dict]:
    """Worker process: pdfplumber words (text + bbox in pt, top-left origin) of one page."""
    import io

    import pdfplumber

    with pdfplumber.open(io.BytesIO(data)) as pdf:
        return [{"text": w["text"], "bbox": [round(float(w["x0"]), 2), round(float(w["top"]), 2),
                                             round(float(w["x1"]), 2), round(float(w["bottom"]), 2)]}
                for w in pdf.pages[page_index].extract_words()]


def pdf_word_items(data: bytes, page_index: int, page_conf: float, cfg: dict) -> list[dict]:
    """Word boxes of a text-layer page for position grouping (user approval 2026-12-21: PyMuPDF LINE boxes join a
    whole table row into one box, so columns cannot be found from them). Confidence = page cleanliness."""
    from stage1.worker import run_isolated

    words = run_isolated(_pdf_words_worker, (data, page_index),
                         float(cfg["tables"]["pdfplumber"].get("timeout_s", 60)), cfg,
                         cfg["pdf_limits"]["use_worker_process"])
    return [dict(w, bbox_units="pt", confidence=round(float(page_conf), 4),
                 confidence_source="text_layer_cleanliness") for w in words]


# --------------------------------------------------------------------------- page level
def methods_for(cfg: dict) -> list[str]:
    m = cfg["tables"]["method"]
    return list(METHODS) if m == "compare" else [m]


def extract_page_tables(cfg: dict, doc_id: str, page: int, *, ocr_items: list[dict] | None = None,
                        image: np.ndarray | None = None, structure_engine=None,
                        text_items: list[dict] | None = None, pdf_bytes: bytes | None = None,
                        page_index: int | None = None, page_conf: float | None = None) -> dict[str, Any]:
    """Run the configured method(s). Each method reports status ok / not_applicable / error with reason codes;
    nothing is skipped silently."""
    out: dict[str, Any] = {"method": cfg["tables"]["method"], "primary": cfg["tables"]["primary"], "by_method": {}}
    is_ocr = ocr_items is not None
    for m in methods_for(cfg):
        t0 = time.perf_counter()
        r: dict[str, Any] = {"status": "ok", "reasons": [], "tables": []}
        try:
            if m == "ppstructure":
                if not is_ocr or image is None:
                    r.update(status="not_applicable", reasons=["text_layer_page"])
                elif structure_engine is None:
                    r.update(status="not_applicable", reasons=["model_not_installed"])
                else:
                    r["tables"] = tables_ppstructure(structure_engine, image, cfg)
            elif m == "position":
                src = ocr_items if is_ocr else text_items
                if not is_ocr and pdf_bytes is not None and page_index is not None and \
                        cfg["tables"]["position"].get("text_layer_boxes", "lines") == "words":
                    src = pdf_word_items(pdf_bytes, page_index, float(page_conf or 0), cfg)
                    r["box_source"] = "pdf_words"
                else:
                    r["box_source"] = "ocr_lines" if is_ocr else "text_layer_lines"
                r["tables"] = tables_position(src or [], "px" if is_ocr else "pt", cfg)
            elif m == "pdfplumber":
                if is_ocr or pdf_bytes is None or page_index is None:
                    r.update(status="not_applicable", reasons=["no_text_layer" if is_ocr else "no_pdf_source"])
                else:
                    r["tables"], r["strategy"] = tables_pdfplumber(pdf_bytes, page_index, float(page_conf or 0), cfg)
        except Exception as e:  # noqa: BLE001 - one method failing must not lose the others
            from stage1.worker import WorkerTimeout

            r.update(status="error", reasons=["timeout" if isinstance(e, WorkerTimeout) else "method_failed"],
                     tables=[])
        r["ms"] = round((time.perf_counter() - t0) * 1000, 1)
        if r["status"] == "ok" and not r["tables"]:
            r["reasons"].append("no_table_found")
        out["by_method"][m] = r
        log_event("table_" + m, doc=doc_id, page=page,
                  status={"ok": "done", "not_applicable": "skipped", "error": "error"}[r["status"]],
                  reasons=r["reasons"], tables=len(r["tables"]),
                  rows=sum(t["n_rows"] for t in r["tables"]), cols=max((t["n_cols"] for t in r["tables"]), default=0),
                  low_confidence_cells=sum(c["needs_review"] for t in r["tables"] for row in t["rows"] for c in row),
                  ms=r["ms"])
    # primary_used: which method's tables later code reads; the choice and its reason are recorded, never hidden
    bm = out["by_method"]
    used, why = None, None
    if not is_ocr and cfg["tables"].get("text_layer_primary") == "pdfplumber_lines_else_position":
        pp = bm.get("pdfplumber", {})
        if pp.get("status") == "ok" and any(t.get("strategy") == "lines" and t.get("strategy_accepted")
                                            for t in pp.get("tables", [])):
            used, why = "pdfplumber", "pdfplumber_lines_accepted"
        elif bm.get("position", {}).get("status") == "ok":
            used, why = "position", "pdfplumber_lines_not_accepted"
    if used is None:
        order = [out["primary"]] + [m for m in METHODS if m != out["primary"]]
        used = next((m for m in order if bm.get(m, {}).get("status") == "ok"), None)
        why = None if used is None else ("configured_primary" if used == out["primary"] else "first_available")
    out["primary_used"], out["primary_reason"] = used, why
    out["tables"] = out["by_method"][used]["tables"] if used else []
    return out
