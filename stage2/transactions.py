"""Stage 2: Stage 1 statement tables -> transaction records + reconciliation + audit trail.

Order (each step records its decisions in the audit list; nothing is dropped silently):
 1. column-role mapping from the header row (synonyms in config stage2.header_synonyms); tables without a header
    inherit the previous table's map when the column count matches (continuation pages)
 2. row assembly: repeated headers, opening/closing rows, page totals, summary rows and blank rows are dropped and
    COUNTED; narration continuation lines are joined to their transaction; amounts with no date inherit the date
 3. parsing: amounts -> integer paise, Dr/Cr, dates (day-first unless the statement proves otherwise)
 4. direction from columns / Dr-Cr; when unknown, from the balance change
 5. reconciliation row by row (prev balance +/- amount = printed balance) and for the statement
    (opening + credits - debits = closing); newest-first statements detected and re-ordered (recorded)
 6. narration -> channel + counterparty
Privacy: this module never logs text. Audit entries carry codes, row refs and numbers only.
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from stage1.logging_setup import log_event
from stage2.amounts import parse_amount, parse_date, resolve_dayfirst
from stage2.narration import load_patterns, parse_narration
from stage2.schema import SCHEMA_VERSION, account_key, validate_transaction

ROOT = Path(__file__).resolve().parents[1]
AMOUNT_ROLES = ("debit", "credit", "amount")
_ACCT_RE = re.compile(r"(?i)\b(?:a/?c|account)\s*(?:no|number|num)?\.?\s*[:\-]?\s*([Xx*\d][Xx*\d\s\-]{5,24}\d)")
_IFSC_RE = re.compile(r"\b([A-Z]{4}0[A-Z0-9]{6})\b")
_HOLDER_RE = re.compile(r"(?im)^\s*(?:account\s+holder|customer\s+name|a/?c\s+name|account\s+name|name)\s*:\s*(.{2,80}?)\s*$")
_BANK_RE = re.compile(r"(?i)^\s*([A-Z][A-Z .&\-]{1,60}\bBANK(?:\s+(?:LTD|LIMITED))?\.?)\s*$")
_PERIOD_LINE = re.compile(r"(?i)\b(?:statement\s+)?period\b|\bfrom\b.*\b(?:to|till)\b")
_DATE_TOKEN = re.compile(r"\b(\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[-/. ](?:\d{1,2}|[A-Za-z]{3,9})[-/., ]+\d{2,4})\b")
_LABELS = {"opening": re.compile(r"(?i)^\s*opening\s+bal(?:ance)?\s*[:\-]?\s*$"),
           "closing": re.compile(r"(?i)^\s*closing\s+bal(?:ance)?\s*[:\-]?\s*$"),
           "debits": re.compile(r"(?i)^\s*total\s+(?:debits?|withdrawals?)\s*[:\-]?\s*$"),
           "credits": re.compile(r"(?i)^\s*total\s+(?:credits?|deposits?)\s*[:\-]?\s*$")}
_INLINE = {"debits": re.compile(r"(?i)\btotal\s+(?:debits?|withdrawals?)\s*[:\-]?\s*([₹A-Za-z.]*\s*[\d,]+\.\d{2}\s*(?:dr|cr)?)"),
           "credits": re.compile(r"(?i)\btotal\s+(?:credits?|deposits?)\s*[:\-]?\s*([₹A-Za-z.]*\s*[\d,]+\.\d{2}\s*(?:dr|cr)?)")}
_OPEN_SUM_RE = re.compile(r"(?i)\bopening\s+bal(?:ance)?\b\s*[:\-]?\s*([₹A-Za-z.]*\s*[\d,]+\.\d{2}\s*(?:dr|cr)?)")
_CLOSE_SUM_RE = re.compile(r"(?i)\bclosing\s+bal(?:ance)?\b\s*[:\-]?\s*([₹A-Za-z.]*\s*[\d,]+\.\d{2}\s*(?:dr|cr)?)")


# --------------------------------------------------------------------------------------------- helpers
def _norm_header(s: str) -> str:
    s = re.sub(r"\s+", " ", (s or "").lower()).strip()
    s = re.sub(r"\s*\((?:inr|rs\.?|₹|in rs\.?|in inr)\)\s*$", "", s)
    return s.rstrip(".: ").strip()


class _Audit:
    def __init__(self, doc_id: str):
        self.doc_id, self.lines = doc_id, []

    def add(self, step: str, decision: str, codes: list[str] | None = None, **kw: Any) -> None:
        line = {"ts": round(time.time(), 3), "doc_id": self.doc_id, "step": step, "decision": decision,
                "codes": list(codes or [])}
        values = kw.pop("values", None)
        for k in ("page", "table_index", "row", "txn_id", "rule_id"):
            if kw.get(k) is not None:
                line[k] = kw[k]
        if values:
            line["values"] = {k: v for k, v in values.items() if isinstance(v, (int, float, bool)) or v is None}
        self.lines.append(line)


def _grid(table: dict) -> list[list[dict]]:
    """Table -> rows of per-column cell dicts {text, conf, bbox}; colspans keep text in their first column."""
    n = int(table.get("n_cols") or 0)
    out = []
    for row in table.get("rows", []):
        cells = [{"text": "", "conf": None, "bbox": None} for _ in range(n)]
        for c in row:
            ci = int(c.get("col", 0))
            if 0 <= ci < n:
                prev = cells[ci]["text"]
                cells[ci] = {"text": (prev + " " + (c.get("text") or "")).strip(), "conf": c.get("confidence"),
                             "bbox": c.get("bbox")}
        out.append(cells)
    return out


class _HeaderMatcher:
    def __init__(self, synonyms: dict[str, list[str]]):
        self.exact: dict[str, list[str]] = {}
        for role, words in synonyms.items():
            for w in words:
                self.exact.setdefault(_norm_header(str(w)), []).append(role)
        self.by_len = sorted(self.exact, key=len, reverse=True)

    def roles(self, text: str) -> list[str]:
        h = _norm_header(text)
        if not h:
            return []
        if h in self.exact:
            return list(self.exact[h])
        for w in self.by_len:          # longest synonym contained as whole words
            if len(w) >= 4 and re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", h):
                return list(self.exact[w])
        return []

    def map_row(self, texts: list[str]) -> dict[str, int]:
        cands = [self.roles(t) for t in texts]
        has = lambda r: any(r in c for c in cands)  # noqa: E731
        roles: dict[str, int] = {}
        for ci, c in enumerate(cands):
            if not c:
                continue
            pick = c[0]
            if len(c) > 1:  # 'type' is drcr or txn_type; 'dr' is debit or drcr ...
                if "drcr" in c and has("amount") and not (has("debit") and has("credit")):
                    pick = "drcr"
                elif "txn_type" in c:
                    pick = "txn_type"
            if pick in roles:      # keep the first; a second 'balance'-like column is ignored
                continue
            roles[pick] = ci
        return roles


def _header_ok(roles: dict[str, int], min_roles: int) -> bool:
    return (len(roles) >= min_roles and "date" in roles
            and (any(r in roles for r in AMOUNT_ROLES) or "balance" in roles))


def _marker(text: str, rx_list: list[re.Pattern]) -> bool:
    return any(r.search(text) for r in rx_list)


def _cell_text(v) -> str:
    """Excel typed value -> statement text. Integral numbers stay integral (cheque / ref numbers), others keep
    their decimals exactly (repr of the float, never rounded through float formatting)."""
    from decimal import Decimal

    if v is None:
        return ""
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        d = Decimal(repr(v))
        return str(int(d)) if d == d.to_integral_value() else format(d, "f")
    s = str(v)
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})[T ]00:00(:00)?(\.0+)?", s)
    return m.group(1) if m else s


def sheets_as_pages(stage1_result: dict) -> list[dict]:
    """Excel statements: each sheet becomes one 'page' with one table (cell grid), so the same column mapping,
    row assembly and reconciliation run on it. Hidden sheets are included (reported by Stage 1)."""
    pages = []
    for si, sh in enumerate(stage1_result.get("sheets") or [], start=1):
        cells = sh.get("cells") or []
        if not cells:
            continue
        n_rows = max(c["row"] for c in cells)
        n_cols = max(c["col"] for c in cells)
        grid = [[None] * n_cols for _ in range(n_rows)]
        for c in cells:
            grid[c["row"] - 1][c["col"] - 1] = c.get("value")
        rows = []
        for ri, r in enumerate(grid):
            rows.append([{"row": ri, "col": ci, "text": _cell_text(v), "confidence": 1.0, "bbox": None,
                          "colspan": 1} for ci, v in enumerate(r)])
        top = [" ".join(_cell_text(v) for v in r if _cell_text(v)) for r in grid[:15]]
        pages.append({"page": si, "items": [{"text": t, "bbox": None} for t in top if t], "extraction_method": "excel",
                      "tables": {"tables": [{"method": "excel_cells", "n_cols": n_cols, "rows": rows,
                                             "bbox": None, "bbox_units": "cell"}]}})
    return pages


# --------------------------------------------------------------------------------------------- main
def extract_statement(stage1_result: dict, cfg: dict) -> dict:
    s2 = cfg.get("stage2", {})
    doc_id = stage1_result["doc_id"]
    audit = _Audit(doc_id)
    thr = float(s2.get("confidence_threshold", 0.85))
    matcher = _HeaderMatcher(s2.get("header_synonyms", {}))
    markers = {k: [re.compile(x, re.IGNORECASE) for x in v] for k, v in (s2.get("row_markers") or {}).items()}
    pat_path = s2.get("narration_patterns", "rules/narration_patterns.yaml")
    patterns = load_patterns(str(Path(pat_path) if Path(pat_path).is_absolute() else ROOT / pat_path))
    min_roles = int(s2.get("header_min_roles", 3))
    scan_rows = int(s2.get("header_scan_rows", 8))
    max_cont = int(s2.get("max_continuation_rows", 4))

    dropped = {"repeated_header": 0, "page_total": 0, "opening_row": 0, "closing_row": 0, "summary": 0,
               "blank": 0, "pre_header": 0, "unmapped_table": 0, "no_amount": 0}
    warnings: list[str] = []
    column_maps: list[dict] = []
    raw_rows: list[dict] = []           # assembled transaction candidates (still raw strings)
    opening_row_bal = closing_row_bal = None
    printed_totals: dict[str, int] = {}
    header_text_items: list[str] = []
    all_items: list[dict] = []          # text items, every page (summary block, footer totals)
    header_boxes: list[tuple[int, list]] = []   # mapped table-header cells: never read as summary labels
    prev_map: dict | None = None
    prev_ncols = None

    src_pages = stage1_result.get("pages") or []
    if not any((p.get("tables") or {}).get("tables") for p in src_pages) and stage1_result.get("sheets"):
        src_pages = sheets_as_pages(stage1_result)
        audit.add("source", "excel_sheets", [], values={"sheets": len(src_pages)})
    for pg in src_pages:
        page = int(pg.get("page", 0))
        header_text_items += [it.get("text", "") for it in (pg.get("items") or [])][:80] if page <= 1 else []
        all_items += [dict(it, _page=page) for it in (pg.get("items") or []) if it.get("text")]
        tset = pg.get("tables") or {}
        for ti, table in enumerate(tset.get("tables") or []):
            grid = _grid(table)
            if not grid:
                continue
            ncols = len(grid[0])
            roles, header_row, inherited = {}, None, False
            for ri in range(min(scan_rows, len(grid))):
                cand = matcher.map_row([c["text"] for c in grid[ri]])
                if ri + 1 < len(grid):   # header split over two lines ("Withdrawal" / "Amt")
                    joined = matcher.map_row([(a["text"] + " " + b["text"]).strip()
                                              for a, b in zip(grid[ri], grid[ri + 1])])
                    if len(joined) > len(cand) and _header_ok(joined, min_roles):
                        cand, header_rows = joined, 2
                    else:
                        header_rows = 1
                else:
                    header_rows = 1
                if _header_ok(cand, min_roles):
                    roles, header_row = cand, ri
                    break
            if header_row is None and prev_map is not None and prev_ncols == ncols:
                roles, inherited, header_rows = dict(prev_map), True, 0
            cm = {"page": page, "table_index": ti, "roles": roles, "header_row": header_row,
                  "n_cols": ncols, "method": table.get("method"), "reasons": ["header_inherited"] if inherited else []}
            if not roles:
                cm["reasons"].append("no_header_found")
                dropped["unmapped_table"] += 1
                column_maps.append(cm)
                audit.add("column_map", "table_skipped", ["no_header_found"], page=page, table_index=ti,
                          values={"rows": len(grid), "cols": ncols})
                continue
            if header_row is not None:
                for hr in range(header_row, header_row + header_rows):
                    header_boxes.extend((page, c["bbox"]) for c in grid[hr] if c["bbox"])
            hconf = [grid[header_row][c]["conf"] for c in roles.values()] if header_row is not None else []
            hconf = [x for x in hconf if x is not None]
            cm["confidence"] = round(min(hconf), 4) if hconf else None
            for need in ("narration", "balance"):
                if need not in roles:
                    cm["reasons"].append(f"no_{need}_column")
            if not any(r in roles for r in AMOUNT_ROLES):
                cm["reasons"].append("no_amount_column")
            column_maps.append(cm)
            audit.add("column_map", "inherited" if inherited else "mapped", cm["reasons"], page=page, table_index=ti,
                      values={"roles": len(roles), "cols": ncols,
                              **{f"col_{k}": v for k, v in roles.items()}})
            prev_map, prev_ncols = roles, ncols

            start = 0 if header_row is None else header_row + header_rows
            if header_row is not None and any(c2["roles"] for c2 in column_maps[:-1]):
                dropped["repeated_header"] += 1      # header printed again on a later page / table
                audit.add("row", "dropped", ["repeated_header"], page=page, table_index=ti, row=header_row)
            if header_row:
                dropped["pre_header"] += header_row
            cont_count = 0
            for ri in range(start, len(grid)):
                cells = grid[ri]
                get = lambda role: cells[roles[role]]["text"] if role in roles else ""  # noqa: E731
                texts = [c["text"] for c in cells]
                joined = " ".join(t for t in texts if t).strip()
                rowref = {"page": page, "table_index": ti, "row": ri}
                if not joined:
                    dropped["blank"] += 1
                    continue
                first = get("narration") or get("date") or joined
                if _header_ok(matcher.map_row(texts), int(s2.get("repeated_header_min_roles", 3))):
                    dropped["repeated_header"] += 1
                    audit.add("row", "dropped", ["repeated_header"], **rowref)
                    continue
                if _marker(first, markers.get("opening", [])) or _marker(joined, markers.get("opening", [])[:1]):
                    b, dc, _ = parse_amount(get("balance") or _last_amount(texts))
                    if b is not None:
                        opening_row_bal = -b if dc == "Dr" else b
                    dropped["opening_row"] += 1
                    audit.add("row", "dropped", ["opening_row"], **rowref, values={"balance_paise": opening_row_bal})
                    continue
                if _marker(first, markers.get("closing", [])):
                    b, dc, _ = parse_amount(get("balance") or _last_amount(texts))
                    if b is not None:
                        closing_row_bal = -b if dc == "Dr" else b
                    dropped["closing_row"] += 1
                    audit.add("row", "dropped", ["closing_row"], **rowref, values={"balance_paise": closing_row_bal})
                    continue
                if _marker(first, markers.get("page_total", [])) or _marker(joined, markers.get("summary_block", [])):
                    kind = "page_total" if _marker(first, markers.get("page_total", [])) else "summary"
                    for r in ("debit", "credit"):
                        v, _, _ = parse_amount(get(r))
                        if v is not None:
                            printed_totals[f"{kind}_{r}_paise_p{page}"] = v
                    dropped[kind] += 1
                    audit.add("row", "dropped", [kind], **rowref)
                    continue

                date_raw = get("date")
                d_iso, _, d_reasons = parse_date(date_raw)
                amt_cells = {r: get(r) for r in AMOUNT_ROLES if r in roles}
                has_amt = any(parse_amount(v)[0] is not None for v in amt_cells.values())
                bal_raw = get("balance")
                conf_cells = [c["conf"] for c in cells if c["text"] and c["conf"] is not None]
                bboxes = [c["bbox"] for c in cells if c["text"] and c["bbox"]]
                rec_src = {"page": page, "table_index": ti, "rows": [ri], "method": table.get("method"),
                           "bbox": _union(bboxes), "bbox_units": table.get("bbox_units")}
                if d_iso is None and not has_amt:
                    # continuation line (narration / ref spill-over) -> previous transaction
                    if raw_rows and cont_count < max_cont and (get("narration") or get("ref") or joined):
                        tgt = raw_rows[-1]
                        add = get("narration") or ("" if get("ref") else joined)
                        if add:
                            tgt["narration"] = (tgt["narration"] + " " + add).strip()
                        if get("ref") and not tgt["ref"]:
                            tgt["ref"] = get("ref")
                        tgt["source"]["rows"].append(ri)
                        if tgt["source"]["page"] == page and tgt["source"]["table_index"] == ti:
                            tgt["source"]["bbox"] = _union([tgt["source"]["bbox"], rec_src["bbox"]])
                        else:
                            tgt["reasons"].append("narration_continues_next_page")
                        tgt["confs"] += conf_cells
                        tgt["n_lines"] += 1
                        cont_count += 1
                        audit.add("row", "joined_to_previous", ["continuation_line"], **rowref)
                    else:
                        dropped["no_amount"] += 1
                        audit.add("row", "dropped", ["no_date_no_amount"], **rowref)
                    continue
                cont_count = 0
                if d_iso is not None and not has_amt:
                    # date + narration but amount on a later line: keep as pending transaction
                    pass
                if d_iso is None and has_amt and raw_rows and raw_rows[-1]["pending_amount"]:
                    tgt = raw_rows[-1]   # amount line completing a pending transaction
                    tgt.update(amounts=amt_cells, balance_raw=bal_raw or tgt["balance_raw"], pending_amount=False)
                    if get("narration"):
                        tgt["narration"] = (tgt["narration"] + " " + get("narration")).strip()
                    tgt["source"]["rows"].append(ri)
                    tgt["confs"] += conf_cells
                    audit.add("row", "joined_to_previous", ["amount_line"], **rowref)
                    continue
                reasons = []
                if d_iso is None:
                    if s2.get("inherit_date_when_missing", True) and raw_rows:
                        date_raw = raw_rows[-1]["date_raw"]
                        reasons.append("date_inherited")
                    else:
                        reasons.append("date_missing")
                raw_rows.append({"date_raw": date_raw, "value_date_raw": get("value_date"),
                                 "narration": get("narration"), "ref": get("ref") or None,
                                 "amounts": amt_cells, "drcr_raw": get("drcr"), "balance_raw": bal_raw,
                                 "txn_type_raw": get("txn_type"), "source": rec_src, "confs": conf_cells,
                                 "reasons": reasons, "pending_amount": not has_amt, "n_lines": 1, "rowref": rowref})
                audit.add("row", "transaction", reasons, **rowref)

    # ------------------------------------------------------------------------------------ parse + direction
    dayfirst, proven = resolve_dayfirst([r["date_raw"] for r in raw_rows] +
                                        [r["value_date_raw"] for r in raw_rows if r["value_date_raw"]])
    if not proven:
        dayfirst = bool(s2.get("dayfirst_default", True))
    audit.add("dates", "dayfirst" if dayfirst else "monthfirst", [] if proven else ["day_month_order_not_proven"])
    txns: list[dict] = []
    for r in raw_rows:
        reasons = list(r["reasons"])
        d_iso, amb, dr = parse_date(r["date_raw"], dayfirst)
        amb = amb and not proven
        reasons += [x for x in dr if x not in ("ambiguous_day_month",) or amb]
        vd_iso, _, _ = parse_date(r["value_date_raw"], dayfirst) if r["value_date_raw"] else (None, False, [])
        direction, amount, amount_raw = None, None, ""
        a = r["amounts"]
        deb = parse_amount(a.get("debit")) if "debit" in a else (None, None, ["empty"])
        cre = parse_amount(a.get("credit")) if "credit" in a else (None, None, ["empty"])
        if deb[0] is not None and cre[0] is not None and deb[0] and cre[0]:
            reasons.append("both_debit_and_credit")
        if deb[0]:
            direction, amount, amount_raw = "debit", deb[0], a.get("debit", "")
        elif cre[0]:
            direction, amount, amount_raw = "credit", cre[0], a.get("credit", "")
        elif deb[0] == 0 or cre[0] == 0:
            direction, amount = ("debit", 0) if deb[0] == 0 else ("credit", 0)
            amount_raw = a.get("debit") if deb[0] == 0 else a.get("credit")
            reasons.append("zero_amount")
        elif "amount" in a:
            v, dc, ar = parse_amount(a["amount"])
            amount, amount_raw = v, a["amount"]
            ind = (r["drcr_raw"] or r["txn_type_raw"] or "").strip().lower()
            if ind in ("dr", "d", "debit", "withdrawal", "dr.", "w"):
                direction = "debit"
            elif ind in ("cr", "c", "credit", "deposit", "cr.", "d/c"):
                direction = "credit" if ind != "d/c" else None
            elif dc:
                direction = "debit" if dc == "Dr" else "credit"
                if "negative_sign" in ar:
                    reasons.append("direction_from_sign")
        if amount is None:
            reasons.append("amount_missing")
        bal, bdc, br = parse_amount(r["balance_raw"]) if r["balance_raw"] else (None, None, ["empty"])
        if bal is not None and bdc == "Dr":
            bal = -bal
        for code in ("irregular_grouping", "more_than_2_decimals", "sign_conflicts_drcr"):
            if code in (deb[2] + cre[2] + br):
                reasons.append(code)
        conf = round(min(r["confs"]), 4) if r["confs"] else None
        np_ = parse_narration(r["narration"], patterns)
        reasons += np_["reasons"]
        txns.append({"txn_id": "", "doc_id": doc_id, "account_key": "", "seq": 0, "date": d_iso,
                     "date_raw": r["date_raw"], "value_date": vd_iso, "date_ambiguous": bool(amb),
                     "narration": re.sub(r"\s+", " ", r["narration"]).strip(), "ref": r["ref"] or np_["ref"],
                     "cheque_no": np_["cheque_no"], "direction": direction, "amount_paise": amount,
                     "amount_raw": amount_raw or "", "balance_paise": bal, "balance_raw": r["balance_raw"] or None,
                     "channel": np_["channel"], "tags": np_["tags"], "counterparty": np_["counterparty"],
                     "source": r["source"], "confidence": conf,
                     "reconciliation": {"status": "unchecked", "expected_balance_paise": None, "diff_paise": None},
                     "needs_review": False, "reasons": reasons, "n_lines": r["n_lines"], "_rowref": r["rowref"]})

    _resolve_aliases(txns, audit)

    # ------------------------------------------------------------------------------------ order + reconciliation
    order = "printed"
    if s2.get("check_reverse_order", True) and len(txns) >= 3:
        fwd = _recon_score(txns)
        rev = _recon_score(list(reversed(txns)))
        if rev > fwd:
            txns.reverse()
            order = "reversed_newest_first"
            warnings.append("statement_newest_first_reordered")
            audit.add("order", "reversed", ["newest_first_detected"], values={"fwd_ok": fwd, "rev_ok": rev})

    # direction from balance where columns did not decide it
    prev_bal = opening_row_bal
    for t in txns:
        if t["direction"] is None and t["amount_paise"] is not None and t["balance_paise"] is not None \
                and prev_bal is not None:
            delta = t["balance_paise"] - prev_bal
            if delta == t["amount_paise"]:
                t["direction"] = "credit"
            elif delta == -t["amount_paise"]:
                t["direction"] = "debit"
            if t["direction"]:
                t["reasons"].append("direction_from_balance")
        if t["balance_paise"] is not None:
            prev_bal = t["balance_paise"]

    opening, opening_src = opening_row_bal, "opening_row" if opening_row_bal is not None else None
    hdr_open = _summary_amount(header_text_items, _OPEN_SUM_RE)
    hdr_close = _summary_amount(header_text_items, _CLOSE_SUM_RE)
    summ = _summary_block([it for it in all_items if not _inside_any(
        it.get("bbox"), [b for pgn, b in header_boxes if pgn == it["_page"]])])
    if hdr_open is None:
        hdr_open = summ.get("opening")
    if hdr_close is None:
        hdr_close = summ.get("closing")
    for k in ("debits", "credits"):
        if summ.get(k) is not None:
            printed_totals[f"{k}_paise"] = summ[k]
    if printed_totals:
        audit.add("printed_totals", "found", sorted(printed_totals), values=dict(printed_totals))
    if opening is None and hdr_open is not None:
        opening, opening_src = hdr_open, "header_summary"
    first = next((t for t in txns if t["balance_paise"] is not None and t["amount_paise"] is not None
                  and t["direction"]), None)
    if opening is None and first is not None and first is txns[0]:
        opening = first["balance_paise"] - _signed(first)
        opening_src = "derived_from_first_row"
        warnings.append("opening_balance_derived")

    run = opening
    breaks: list[str] = []
    for i, t in enumerate(txns, 1):
        t["seq"] = i
        t["txn_id"] = f"{doc_id}:t{i:05d}"
        rc = t["reconciliation"]
        if run is not None and t["amount_paise"] is not None and t["direction"]:
            run = run + _signed(t)
            if t["balance_paise"] is not None:
                rc["expected_balance_paise"] = run
                rc["diff_paise"] = t["balance_paise"] - run
                rc["status"] = "ok" if rc["diff_paise"] == 0 else "break"
                if rc["status"] == "break":
                    breaks.append(t["txn_id"])
                    t["reasons"].append("balance_break")
                    run = t["balance_paise"]          # resync so one error does not cascade
        else:
            if t["balance_paise"] is not None:
                run = t["balance_paise"]
            t["reasons"].append("reconciliation_unchecked")
        rr = t.pop("_rowref")
        audit.add("reconcile", rc["status"], [x for x in t["reasons"] if x in ("balance_break",
                  "direction_from_balance", "date_inherited", "reconciliation_unchecked")],
                  page=rr["page"], table_index=rr["table_index"], row=rr["row"], txn_id=t["txn_id"],
                  values={"diff_paise": rc["diff_paise"]})

    closing, closing_src = closing_row_bal, "closing_row" if closing_row_bal is not None else None
    if closing is None and hdr_close is not None:
        closing, closing_src = hdr_close, "header_summary"
    last_bal = next((t["balance_paise"] for t in reversed(txns) if t["balance_paise"] is not None), None)
    if closing is None and last_bal is not None:
        closing, closing_src = last_bal, "last_row_balance"
    credits = sum(t["amount_paise"] for t in txns if t["direction"] == "credit" and t["amount_paise"])
    debits = sum(t["amount_paise"] for t in txns if t["direction"] == "debit" and t["amount_paise"])
    expected = None if opening is None else opening + credits - debits
    diff = None if (expected is None or closing is None) else closing - expected
    unchecked = sum(1 for t in txns if t["reconciliation"]["status"] == "unchecked")
    if diff is None:
        st = "unchecked"
    elif diff != 0 or breaks:
        st = "break"
    else:
        st = "ok"
    if last_bal is not None and closing is not None and closing_src != "last_row_balance" and last_bal != closing:
        warnings.append("closing_differs_from_last_row_balance")
        if st == "ok":
            st = "break"
    audit.add("reconcile_statement", st, [c for c in (opening_src, closing_src) if c],
              values={"opening_paise": opening, "credits_paise": credits, "debits_paise": debits,
                      "expected_paise": expected, "closing_paise": closing, "diff_paise": diff,
                      "row_breaks": len(breaks), "unchecked_rows": unchecked})

    # ------------------------------------------------------------------------------------ account + finish
    acct = _account_info(header_text_items)
    akey = account_key(acct.pop("_number", None), doc_id)
    acct["key"] = akey
    for t in txns:
        t["account_key"] = akey
        if t["confidence"] is not None and t["confidence"] < thr:
            t["reasons"].append("low_confidence")
        hard = {"balance_break", "amount_missing", "date_missing", "both_debit_and_credit", "low_confidence",
                "sign_conflicts_drcr", "irregular_grouping", "more_than_2_decimals", "invalid_date"}
        t["needs_review"] = bool(hard & set(t["reasons"])) or t["direction"] is None or t["date_ambiguous"] \
            or t["date"] is None
        t["reasons"] = list(dict.fromkeys(t["reasons"]))
        bad = validate_transaction(t)
        if bad:
            t["needs_review"] = True
            t["reasons"].append("schema_problem")
    if not txns:
        warnings.append("no_transactions_found")
    dates = sorted(t["date"] for t in txns if t["date"])
    period = acct.pop("_period", None) or {"from": dates[0] if dates else None, "to": dates[-1] if dates else None}
    verdict = "ok" if (st == "ok" and not any(t["needs_review"] for t in txns) and txns) else "needs_review"
    reasons = []
    if st != "ok":
        reasons.append("reconciliation_" + st)
    if any(t["needs_review"] for t in txns):
        reasons.append("transactions_need_review")
    result = {
        "schema_version": SCHEMA_VERSION, "doc_id": doc_id, "verdict": verdict, "account": acct,
        "period": period, "order": order, "dayfirst": dayfirst, "dayfirst_proven": proven,
        "opening_balance_paise": opening, "opening_source": opening_src,
        "closing_balance_paise": closing, "closing_source": closing_src,
        "totals": {"credits_paise": credits, "debits_paise": debits,
                   "n_credits": sum(t["direction"] == "credit" for t in txns),
                   "n_debits": sum(t["direction"] == "debit" for t in txns),
                   "printed_totals": printed_totals or None},
        "reconciliation": {"status": st, "check": {"expected_paise": expected, "closing_paise": closing,
                                                   "diff_paise": diff},
                           "row_breaks": len(breaks), "break_txn_ids": breaks, "unchecked_rows": unchecked},
        "column_maps": column_maps, "rows_dropped": dropped, "transactions": txns,
        "warnings": warnings, "reasons": reasons,
        "accuracy_note": "extracted automatically; reconciliation breaks and needs_review rows must be checked",
    }
    result["_audit"] = audit.lines
    log_event("stage2_extract", doc=doc_id, status=verdict, reasons=reasons[:5], transactions=len(txns),
              row_breaks=len(breaks), needs_review_rows=sum(t["needs_review"] for t in txns),
              unchecked_rows=unchecked, tables_mapped=sum(1 for c in column_maps if c["roles"]))
    return result


def _signed(t: dict) -> int:
    return t["amount_paise"] if t["direction"] == "credit" else -t["amount_paise"]


def _recon_score(txns: list[dict]) -> int:
    """Rows where prev balance +/- amount = balance (direction known) or |delta| = amount (direction unknown)."""
    ok, prev = 0, None
    for t in txns:
        b, a = t["balance_paise"], t["amount_paise"]
        if b is None or a is None:
            continue
        if prev is not None:
            if t["direction"]:
                ok += (prev + _signed(t)) == b
            else:
                ok += abs(b - prev) == a
        prev = b
    return ok


def _union(boxes: list) -> list[float] | None:
    boxes = [b for b in boxes if b]
    if not boxes:
        return None
    return [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]


def _last_amount(texts: list[str]) -> str:
    for t in reversed(texts):
        if parse_amount(t)[0] is not None:
            return t
    return ""


def _summary_amount(items: list[str], rx: re.Pattern) -> int | None:
    for s in items:
        m = rx.search(s or "")
        if m:
            v, dc, _ = parse_amount(m.group(1))
            if v is not None:
                return -v if dc == "Dr" else v
    return None


def _inside_any(b, boxes: list) -> bool:
    """Item centre inside a table box (table text is never read as a summary/footer value)."""
    if not b:
        return False
    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    return any(t[0] <= cx <= t[2] and t[1] <= cy <= t[3] for t in boxes)


def _resolve_aliases(txns: list[dict], audit: "_Audit") -> int:
    """Within ONE statement: a name seen with exactly one strong identifier (VPA / account) gives that identifier's
    key to the same name where it appears alone (e.g. IMPS rows without the VPA). Ambiguous names (two different
    strong keys) are left alone. Cross-statement merges are NOT done here (they need CA confirmation)."""
    from stage2.schema import _norm

    strong: dict[str, set] = {}
    for t in txns:
        c = t["counterparty"]
        if c.get("name") and (c.get("vpa") or (c.get("account_masked") and c.get("ifsc"))) and c.get("key"):
            strong.setdefault(_norm(c["name"]), set()).add(c["key"])
    n = 0
    for t in txns:
        c = t["counterparty"]
        if c.get("name") and not c.get("vpa") and not (c.get("account_masked") and c.get("ifsc")):
            keys = strong.get(_norm(c["name"]))
            if keys and len(keys) == 1:
                c["key"] = next(iter(keys))
                c["key_source"] = "name_alias_in_statement"
                t["reasons"].append("counterparty_key_from_alias")
                n += 1
    if n:
        audit.add("counterparty", "alias_resolved", [], values={"transactions": n})
    return n


def _summary_block(items: list[dict]) -> dict:
    """Opening / closing / total debits / total credits printed OUTSIDE the table: either 'Label : amount' on one
    line, or a label with its value directly below it (same column). Values from the last page win for totals."""
    found: dict[str, int] = {}
    for it in items:
        t = it.get("text") or ""
        for k, rx in _INLINE.items():
            m = rx.search(t)
            if m:
                v, dc, _ = parse_amount(m.group(1))
                if v is not None:
                    found[k] = -v if dc == "Dr" else v
    for it in items:
        t, b = it.get("text") or "", it.get("bbox")
        if not b:
            continue
        for k, rx in _LABELS.items():
            if not rx.match(t) or k in found:
                continue
            h = max(b[3] - b[1], 1.0)
            below = [o for o in items if o is not it and o.get("bbox") and o["_page"] == it["_page"]
                     and 0 <= o["bbox"][1] - b[3] <= 1.5 * h and abs(o["bbox"][0] - b[0]) <= 2 * h]
            below.sort(key=lambda o: o["bbox"][1])
            for o in below:
                v, dc, _ = parse_amount(o["text"])
                if v is not None:
                    found[k] = -v if dc == "Dr" else v
                    break
    return found


def _account_info(items: list[str]) -> dict:
    text = "\n".join(items)
    out: dict[str, Any] = {"number_masked": None, "ifsc": None, "bank": None, "holder": None}
    m = _ACCT_RE.search(text)
    if m:
        num = re.sub(r"[\s\-]", "", m.group(1))
        out["_number"] = num if re.fullmatch(r"\d{6,18}", num) else None
        digits = re.sub(r"\D", "", num)
        out["number_masked"] = ("XXXX" + digits[-4:]) if len(digits) >= 4 else None
    m = _IFSC_RE.search(text.upper())
    if m:
        out["ifsc"] = m.group(1)
    m = _HOLDER_RE.search(text)
    if m and not re.search(r"\d{4,}", m.group(1)):
        out["holder"] = m.group(1).strip()
    for line in items[:6]:
        mb = _BANK_RE.match(line or "")
        if mb:
            out["bank"] = mb.group(1).strip().upper()
            break
    for line in items:
        if not _PERIOD_LINE.search(line or ""):
            continue
        toks = _DATE_TOKEN.findall(line)
        if len(toks) >= 2:
            a, _, _ = parse_date(toks[0])
            b, _, _ = parse_date(toks[1])
            if a and b and a <= b:
                out["_period"] = {"from": a, "to": b}
                break
    return out


def write_outputs(result: dict, out_dir: str | Path) -> tuple[Path, Path]:
    """Write <doc_id>.transactions.json and <doc_id>.audit.jsonl (audit: codes + numbers only)."""
    import json

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    audit = result.pop("_audit", [])
    tp = out / f"{result['doc_id']}.transactions.json"
    ap = out / f"{result['doc_id']}.audit.jsonl"
    tp.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    with ap.open("w", encoding="utf-8") as f:
        for line in audit:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    result["_audit"] = audit
    return tp, ap
