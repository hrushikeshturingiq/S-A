"""Stage 2 data contract: transaction records extracted from statement tables (user approval 2026-12-22).

One file per statement document: ``output/<doc_id>.transactions.json`` (CONTAINS TEXT, gitignored, no file name).
One audit file per document: ``output/<doc_id>.audit.jsonl`` (decision codes, row refs, numbers; NO narration text,
no names, no account numbers).
Rule hits: ``output/rule_hits.json`` (cross-document; flags for CA review, never findings of an offence).

Money is stored as integer PAISE (``*_paise``): exact, no float rounding, safe in JavaScript (< 2**53).
Direction is from the ACCOUNT HOLDER's view: ``credit`` = money in, ``debit`` = money out.
The money map is built only from this file: node = account_key / counterparty.key, edge = transaction
(credit: counterparty -> account, debit: account -> counterparty), weight = amount_paise, filter by date.

Keys (``acct_`` / ``cp_``) are 16 hex of SHA256 over a normalised identifier, so the same account or counterparty
found in two statements gets the same key without the identifier itself appearing in logs.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata

SCHEMA_VERSION = "2.0"

DIRECTIONS = ("credit", "debit")
CHANNELS = ("UPI", "NEFT", "RTGS", "IMPS", "CHEQUE", "CASH_DEPOSIT", "CASH_WITHDRAWAL", "ATM", "NACH", "POS",
            "CARD", "INTEREST", "CHARGES", "TRANSFER", "REVERSAL", "OTHER")
COLUMN_ROLES = ("date", "value_date", "narration", "ref", "debit", "credit", "amount", "drcr", "balance",
                "txn_type", "branch", "serial")
RECON_STATUS = ("ok", "break", "unchecked")      # per row and per statement
VERDICTS = ("ok", "needs_review")                # statement-level Stage 2 verdict

# ---------------------------------------------------------------------------------------------------------------
# Transaction record (one per statement line; continuation narration lines are joined into it)
TRANSACTION_FIELDS = {
    "txn_id": "str  <doc_id>:t<00001> — stable within the document",
    "doc_id": "str",
    "account_key": "str acct_<16hex> (from account number in statement header; doc-scoped key if not found)",
    "seq": "int  1-based order in the statement",
    "date": "str|null ISO yyyy-mm-dd (transaction date)",
    "date_raw": "str  as printed",
    "value_date": "str|null ISO",
    "date_ambiguous": "bool day/month order could not be proven from the document",
    "narration": "str  all narration lines joined with a single space",
    "ref": "str|null cheque / UTR / RRN / ref column",
    "cheque_no": "str|null",
    "direction": "credit|debit|null",
    "amount_paise": "int|null  always positive; sign is in direction",
    "amount_raw": "str",
    "balance_paise": "int|null  signed; negative = overdrawn (Dr balance)",
    "balance_raw": "str|null",
    "channel": "one of CHANNELS",
    "counterparty": "{key: cp_<16hex>|null, name: str|null, vpa: str|null, ifsc: str|null, "
                    "account_masked: str|null, bank: str|null, parse_rule: str|null}",
    "source": "{page: int, table_index: int, rows: [int], method: str, bbox: [x0,y0,x1,y1]|null, bbox_units: str}",
    "confidence": "float|null  min confidence of the cells used",
    "reconciliation": "{status: ok|break|unchecked, expected_balance_paise: int|null, diff_paise: int|null}",
    "needs_review": "bool",
    "reasons": "[reason codes]",
}

# Statement (document) level
STATEMENT_FIELDS = {
    "schema_version": "str",
    "doc_id": "str",
    "verdict": "ok|needs_review",
    "account": "{key, number_masked: str|null, ifsc: str|null, bank: str|null, holder: str|null}",
    "period": "{from: ISO|null, to: ISO|null}",
    "opening_balance_paise": "int|null (from opening row/summary, else first balance - first amount)",
    "closing_balance_paise": "int|null",
    "totals": "{credits_paise, debits_paise, n_credits, n_debits, printed_totals: {...}|null}",
    "reconciliation": "{status, opening + credits - debits = closing check: {expected_paise, closing_paise, "
                      "diff_paise}, row_breaks: int, break_txn_ids: [str]}",
    "column_maps": "[{page, table_index, roles: {role: col}, confidence, header_row: int|null, reasons}]",
    "rows_dropped": "{repeated_header, page_total, opening_row, closing_row, summary, blank} counts — never silent",
    "transactions": "[TRANSACTION]",
    "warnings": "[codes]",
    "reasons": "[codes]",
}

# Audit line (JSONL): {"ts", "doc_id", "step", "decision", "page"?, "table_index"?, "row"?, "txn_id"?,
#                      "rule_id"?, "codes": [...], "values": {numeric only}}
AUDIT_KEYS = ("ts", "doc_id", "step", "decision", "page", "table_index", "row", "txn_id", "rule_id", "codes",
              "values")

# Rule hit: {"hit_id", "rule_id", "rule_kind": statutory|heuristic, "severity", "account_key", "txn_ids": [...],
#            "window": {from, to}, "values": {numeric}, "source_law", "source_url", "verification",
#            "message": "<fixed template> — for CA review"}


# ---------------------------------------------------------------------------------------------------------------
def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").casefold()
    return re.sub(r"[^0-9a-z@.]+", "", s) if s.isascii() else re.sub(r"\s+", "", s)


def make_key(prefix: str, identifier: str) -> str:
    """acct_/cp_ key from a normalised identifier (account number, VPA, name)."""
    return f"{prefix}_" + hashlib.sha256(_norm(identifier).encode("utf-8")).hexdigest()[:16]


def account_key(account_number: str | None, doc_id: str) -> str:
    digits = re.sub(r"\D", "", account_number or "")
    return make_key("acct", digits) if len(digits) >= 6 else make_key("acct", "doc:" + doc_id)


def counterparty_key(vpa: str | None, account: str | None, ifsc: str | None, name: str | None) -> str | None:
    """Strongest identifier wins: VPA > account+IFSC > name. None when nothing usable."""
    if vpa:
        return make_key("cp", "vpa:" + vpa)
    if account and re.sub(r"\D", "", account) and ifsc:
        return make_key("cp", "acc:" + re.sub(r"\D", "", account) + ":" + ifsc.upper())
    if name and len(_norm(name)) >= 3:
        return make_key("cp", "name:" + name)
    return None


def validate_transaction(t: dict) -> list[str]:
    """Return a list of problems (empty = valid). Used by tests and before writing."""
    p = [f"missing:{k}" for k in TRANSACTION_FIELDS if k not in t]
    if t.get("direction") not in (*DIRECTIONS, None):
        p.append("bad_direction")
    if t.get("channel") not in CHANNELS:
        p.append("bad_channel")
    a = t.get("amount_paise")
    if a is not None and (not isinstance(a, int) or a < 0):
        p.append("bad_amount")
    if (t.get("reconciliation") or {}).get("status") not in RECON_STATUS:
        p.append("bad_recon_status")
    return p
