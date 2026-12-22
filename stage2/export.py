"""Excel / CSV exports and the case-wide search (offline). Everything is computed from the loaded Case.

Money is read from integer paise and written as rupees with exactly 2 decimals (Decimal / integer arithmetic, never a
float calculation). Text cells that a spreadsheet could run as a formula (start with = + - @ TAB CR) get a leading
apostrophe. With redact=True the same pseudonyms as the redacted PDF reports are used (stage2.case_report._Redactor).
Every flag export carries the note "Flag for CA review, not a finding". Contains document content: returned to the local
UI only, never logged (only counts).
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

from stage2.labels import label

NOTE = "Flag for CA review, not a finding"
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
MAX_Q, MAX_LIMIT, DEFAULT_LIMIT = 200, 1000, 200

TXN_HEADERS = ["Statement file", "Account", "Holder", "Bank", "Date", "Narration", "Ref", "Cheque no", "Debit (Rs)",
               "Credit (Rs)", "Balance (Rs)", "Channel", "Counterparty", "Flags", "Needs review (reason)",
               "Source page / row"]
FLAG_HEADERS = ["Flag number", "Title", "Type", "Law / source", "URL", "Verified", "Account", "Transactions cited",
                "CA decision", "Note"]
TRAIL_HEADERS = ["Step", "Statement file", "Account", "Date", "Direction", "Amount (Rs)", "Amount traced (Rs)",
                 "Channel", "Counterparty", "Matched by", "Follows step", "Source page / row"]


class BadParam(ValueError):
    """Raised for invalid request parameters (the server answers 400)."""


# ------------------------------------------------------------------------------------------------ small helpers
def safe_text(v):
    """Neutralise spreadsheet formulas: a text starting with = + - @ TAB CR gets a leading apostrophe."""
    if isinstance(v, str) and v.startswith(FORMULA_START):
        return "'" + v
    return v


def rupees(p):
    """Integer paise -> Decimal rupees with 2 decimals (None stays None)."""
    if p is None:
        return None
    return (Decimal(int(p)) / 100).quantize(Decimal("0.01"))


def rupees_text(p) -> str:
    if p is None:
        return ""
    p = int(p)
    sign = "-" if p < 0 else ""
    return f"{sign}{abs(p) // 100}.{abs(p) % 100:02d}"


def parse_iso(s: str, name: str) -> str:
    if not ISO_RE.match(s or ""):
        raise BadParam(f"bad_{name}")
    try:
        date.fromisoformat(s)
    except ValueError:
        raise BadParam(f"bad_{name}") from None
    return s


def rule_catalogue(root: Path) -> list[dict]:
    """Rule titles and sources from rules/transaction_rules.yaml (the catalogue the rules engine runs from)."""
    try:
        import yaml
        data = yaml.safe_load((Path(root) / "rules" / "transaction_rules.yaml").read_text(encoding="utf-8"))
    except Exception:  # missing / unreadable catalogue: the UI falls back to the titles on the hits
        return []
    rules = data["rules"] if isinstance(data, dict) else data
    return [{"rule_id": r["id"], "title": r.get("title"), "kind": r.get("kind"), "verification": r.get("verification"),
             "source_law": r.get("source_law"), "source_url": r.get("source_url"),
             "applicable_act": r.get("applicable_act")} for r in rules if isinstance(r, dict) and r.get("id")]


# ------------------------------------------------------------------------------------------------ context (names, redaction)
class _View:
    """Readable (optionally redacted) names for statements, accounts and counterparties."""

    def __init__(self, case, file_names: dict | None, redact: bool):
        self.case, self.redact = case, redact
        names = file_names or {}
        self.files = {s["doc_id"]: names.get(s["doc_id"]) or f"Statement {i}" for i, s in enumerate(case.statements, 1)}
        self.hits = case._hits()
        self.flag_no = {h["hit_id"]: i for i, h in enumerate(self.hits, 1)}
        self.titles = {}
        self.by_txn: dict[str, list[dict]] = {}
        for h in self.hits:
            self.titles[h["hit_id"]] = h.get("rule_title") or label(h["rule_id"])
            for tid in h["txn_ids"]:
                self.by_txn.setdefault(tid, []).append(h)
        self.holder = {}
        for s in case.statements:
            self.holder.setdefault(s["account"]["key"], s["account"].get("holder") or s["account"].get("name"))
        self.red = None
        if redact:
            from stage2.case_report import _Redactor
            self.red = _Redactor()
            self.red.learn(case)
            self.files = {d: self.red.r_file(n or d) for d, n in self.files.items()}

    def clean(self, d: dict) -> dict:
        return self.red.clean(d) if self.red else d

    def txn_cells(self, t: dict) -> dict:
        a = self.case.account_meta.get(t["account_key"], {})
        cp = t.get("counterparty") or {}
        raw = {"masked": a.get("masked"), "holder": self.holder.get(t["account_key"]), "narration": t.get("narration"),
               "ref": t.get("ref"), "cheque_no": t.get("cheque_no"),
               "counterparty": {"name": cp.get("name"), "vpa": cp.get("vpa")}}
        c = self.clean(raw)
        cpn = c["counterparty"]
        src = t.get("source") or {}
        rows = src.get("rows") or []
        return {"file": self.files.get(t["doc_id"], "Statement"), "account": c["masked"] or "", "holder": c["holder"] or "",
                "bank": a.get("bank") or "", "narration": c["narration"] or "", "ref": c["ref"] or "",
                "cheque": c["cheque_no"] or "", "counterparty": cpn.get("name") or cpn.get("vpa") or "",
                "source": f"page {src.get('page', '?')}, row {t['seq']}" + (f" (table rows {rows[0]}-{rows[-1]})" if rows else "")}

    def flags_of(self, tid: str) -> list[str]:
        return [self.titles[h["hit_id"]] for h in self.by_txn.get(tid, [])]

    def review_reason(self, t: dict) -> str:
        if not t.get("needs_review"):
            return ""
        rs = [label(r) for r in t.get("reasons") or []]
        if t.get("date_ambiguous"):
            rs.append(label("ambiguous_day_month"))
        return "; ".join(dict.fromkeys(rs)) or "Needs a manual check"


# ------------------------------------------------------------------------------------------------ table builders
def transactions_table(case, file_names=None, account=None, dfrom=None, dto=None, redact=False):
    v = _View(case, file_names, redact)
    if account is not None and account not in case.by_account:
        raise BadParam("unknown_account")
    if dfrom:
        parse_iso(dfrom, "from")
    if dto:
        parse_iso(dto, "to")
    if dfrom and dto and dfrom > dto:
        raise BadParam("bad_range")
    rows = []
    keys = [account] if account else sorted(case.by_account)
    for k in keys:
        for t in case.by_account[k]:
            if (dfrom and (not t.get("date") or t["date"] < dfrom)) or (dto and (not t.get("date") or t["date"] > dto)):
                continue
            c = v.txn_cells(t)
            amt = t.get("amount_paise")
            rows.append([c["file"], c["account"], c["holder"], c["bank"], t.get("date") or t.get("date_raw") or "",
                         c["narration"], c["ref"], c["cheque"],
                         rupees(amt) if t["direction"] == "debit" else None,
                         rupees(amt) if t["direction"] == "credit" else None, rupees(t.get("balance_paise")),
                         label(t.get("channel")), c["counterparty"], "; ".join(v.flags_of(t["txn_id"])),
                         v.review_reason(t), c["source"]])
    return TXN_HEADERS, rows, {"money_cols": [8, 9, 10]}


def flags_table(case, file_names=None, redact=False):
    v = _View(case, file_names, redact)
    dec = case.decisions.get("flag", {}) if isinstance(getattr(case, "decisions", None), dict) else {}
    rows = []
    for h in v.hits:
        d = dec.get(h["hit_id"]) or {}
        c = v.clean({"masked": case.account_meta.get(h["account_key"], {}).get("masked"),
                     "holder": v.holder.get(h["account_key"]), "note": d.get("note")})
        who = " - ".join(x for x in (c["holder"], c["masked"]) if x)
        cited = []
        for tid in h["txn_ids"]:
            doc, _, n = tid.partition(":t")
            cited.append(f"{v.files.get(doc, 'Statement')} row {int(n) if n.isdigit() else '?'}")
        rows.append([v.flag_no[h["hit_id"]], v.titles[h["hit_id"]], label(h.get("rule_kind")),
                     h.get("source_law") or "", h.get("source_url") or "",
                     "Verified" if h.get("verification") == "verified" else "Not verified", who,
                     "; ".join(cited), label(d.get("status", "open")), (c["note"] or "") + (" | " if c["note"] else "") + NOTE])
    return FLAG_HEADERS, rows, {"money_cols": []}


def trail_table(case, txn_id, file_names=None, depth=4, direction="forward", redact=False):
    if txn_id not in case.txns:
        raise BadParam("unknown_txn")
    if direction not in ("forward", "backward") or not 1 <= int(depth) <= 6:
        raise BadParam("bad_trace_args")
    v = _View(case, file_names, redact)
    tr = case.trace(txn_id, int(depth), direction)
    nodes = tr.get("nodes") or []
    if not any(n["txn_id"] == txn_id for n in nodes):
        nodes = [{"txn_id": txn_id, "hop": 0, "parent": None, "match": "start", "traced_paise": None}] + nodes
    step = {n["txn_id"]: i for i, n in enumerate(nodes, 1)}
    rows = []
    for n in nodes:
        t = case.txns[n["txn_id"]]
        c = v.txn_cells(t)
        who = " - ".join(x for x in (c["holder"], c["account"]) if x)
        rows.append([step[n["txn_id"]], c["file"], who, t.get("date") or "", label(t["direction"]) if t.get("direction") else "",
                     rupees(t.get("amount_paise")), rupees(n.get("traced_paise")), label(t.get("channel")), c["counterparty"],
                     "Start of the trail" if n.get("match") == "start" else label(n.get("match")),
                     step.get(n.get("parent")) or "", c["source"]])
    return TRAIL_HEADERS, rows, {"money_cols": [5, 6]}


# ------------------------------------------------------------------------------------------------ writers
def to_csv(headers, rows, meta=None) -> bytes:
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(headers)
    for r in rows:
        out = []
        for x in r:
            if x is None:
                out.append("")
            elif isinstance(x, Decimal):
                out.append(f"{x:.2f}")
            else:
                out.append(safe_text(x) if isinstance(x, str) else x)
        w.writerow(out)
    return ("\ufeff" + buf.getvalue()).encode("utf-8")      # BOM so Excel reads UTF-8 names correctly


def to_xlsx(headers, rows, meta=None, sheet="Export") -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    meta = meta or {}
    wb = Workbook()
    ws = wb.active
    ws.title = sheet[:31]
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True)
    money = set(meta.get("money_cols") or [])
    for r in rows:
        ws.append([safe_text(x) if isinstance(x, str) else x for x in r])
    for row in ws.iter_rows(min_row=2):
        for i, c in enumerate(row):
            if isinstance(c.value, str):
                c.data_type = "s"                      # always a string, never a formula
            elif i in money and c.value is not None:
                c.number_format = "#,##0.00"
    ws.freeze_panes = "A2"
    for i, h in enumerate(headers, 1):
        width = max([len(str(h))] + [len(str(r[i - 1])) for r in rows[:200] if r[i - 1] is not None] + [8])
        ws.column_dimensions[ws.cell(1, i).column_letter].width = min(width + 2, 60)
    info = wb.create_sheet("About")
    info.append([NOTE])
    info.append(["Amounts are in rupees, computed from whole paise. Generated offline on this computer."])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# ------------------------------------------------------------------------------------------------ search
_AMT = r"\d[\d,]*(?:\.\d{1,2})?"


def _paise(s: str) -> int | None:
    s = s.replace(",", "")
    if not re.fullmatch(r"\d+(\.\d{1,2})?", s):
        return None
    r, _, f = s.partition(".")
    return int(r) * 100 + int((f + "00")[:2])


def parse_query(q: str) -> dict:
    q = (q or "").strip()
    if not q:
        raise BadParam("empty_query")
    if len(q) > MAX_Q:
        raise BadParam("query_too_long")
    spec = {"text": [], "amount": None, "range": None, "date": None}
    m = re.fullmatch(rf"({_AMT})\s*(?:-|to)\s*({_AMT})", q)
    if m and _paise(m.group(1)) is not None and _paise(m.group(2)) is not None:
        lo, hi = sorted((_paise(m.group(1)), _paise(m.group(2))))
        spec["range"] = (lo, hi)
        return spec
    if ISO_RE.match(q):
        spec["date"] = q
        return spec
    m = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})", q)
    if m:
        spec["date"] = f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
        spec["text"] = [q.lower()]
        return spec
    if re.fullmatch(_AMT, q) and _paise(q) is not None:
        spec["amount"] = _paise(q)
    spec["text"] = q.lower().split()
    return spec


def search(case, q: str, limit=DEFAULT_LIMIT, file_names=None) -> dict:
    spec = parse_query(q)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise BadParam("bad_limit") from None
    if limit < 1:
        raise BadParam("bad_limit")
    limit = min(limit, MAX_LIMIT)
    v = _View(case, file_names, False)
    found = []
    for t in case.txns.values():
        amt = t.get("amount_paise")
        hit = False
        if spec["range"] and amt is not None and spec["range"][0] <= amt <= spec["range"][1]:
            hit = True
        elif spec["date"] and t.get("date") == spec["date"]:
            hit = True
        elif spec["amount"] is not None and amt == spec["amount"]:
            hit = True
        if not hit and spec["text"] and not spec["range"] and not (spec["date"] and not spec["text"]):
            cp = t.get("counterparty") or {}
            hay = " ".join(str(x) for x in (cp.get("name"), cp.get("vpa"), t.get("narration"), t.get("ref"),
                                            t.get("cheque_no"), t.get("date_raw"), cp.get("account_masked")) if x).lower()
            hit = all(w in hay for w in spec["text"]) if not spec["date"] else any(w in hay for w in spec["text"])
        if hit:
            found.append(t)
    found.sort(key=lambda t: (t.get("date") or "", t["doc_id"], t["seq"]))
    out = []
    for t in found[:limit]:
        cp = t.get("counterparty") or {}
        out.append({"txn_id": t["txn_id"], "doc_id": t["doc_id"], "file_name": v.files.get(t["doc_id"], "Statement"),
                    "account_key": t["account_key"], "seq": t["seq"], "date": t.get("date"),
                    "counterparty": cp.get("name") or cp.get("vpa") or "", "narration": t.get("narration") or "",
                    "amount_paise": t.get("amount_paise"), "direction": t.get("direction"),
                    "channel": t.get("channel"), "flags": v.flags_of(t["txn_id"])})
    return {"q": q, "total": len(found), "shown": len(out), "truncated": len(found) > len(out), "limit": limit,
            "results": out}
