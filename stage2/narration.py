"""Narration -> channel + counterparty (name, VPA, IFSC, account, bank, ref). Patterns in rules/narration_patterns.yaml.

Best effort: when no pattern matches, counterparty fields stay empty (never guessed); a channel keyword found anywhere
in the text still sets the channel with reason `channel_keyword_only`.
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

import yaml

from stage2.schema import counterparty_key

_IFSC = re.compile(r"\b([A-Z]{4}0[A-Z0-9]{6})\b")
_VPA = re.compile(r"\b([\w.\-]{2,}@[a-zA-Z][\w.\-]{1,})\b")
_MASKED_ACC = re.compile(r"\b([Xx*]{2,}\d{3,6})\b")
_KEYWORDS = [  # (regex, channel) tried when no pattern matched; order matters
    (r"\bUPI\b", "UPI"), (r"\bNEFT\b", "NEFT"), (r"\bRTGS\b", "RTGS"), (r"\bIMPS\b|\bMMT\b", "IMPS"),
    (r"\b(?:NACH|ECS|ACH)\b", "NACH"), (r"\b(?:ATM|ATW|NWD)\b", "ATM"),
    (r"\bCASH\b.*\b(?:DEP|DEPOSIT)\b|\bCDM\b|\bBY CASH\b", "CASH_DEPOSIT"),
    (r"\bCASH\b.*\b(?:WDL|WITHDRAWAL)\b|\bSELF\b", "CASH_WITHDRAWAL"),
    (r"\b(?:CHQ|CHEQUE|CLG|CTS)\b", "CHEQUE"), (r"\b(?:POS|ECOM)\b", "POS"),
    (r"\b(?:INT\.?\s*PD|INTEREST)\b", "INTEREST"), (r"\b(?:TRF|TRANSFER|TFR)\b", "TRANSFER"),
]
_BAD_NAME = re.compile(r"^[\d\s/\-.*:]*$")


@lru_cache(maxsize=4)
def load_patterns(path: str) -> list[dict]:
    rows = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or []
    for r in rows:
        r["_re"] = re.compile(r["pattern"], re.IGNORECASE)
    return rows


def _clean(s: str | None) -> str | None:
    if not s:
        return None
    s = re.sub(r"\s+", " ", s).strip(" -/*:")
    return None if not s or _BAD_NAME.match(s) else s


def parse_narration(text: str, patterns: list[dict]) -> dict:
    """Return {channel, tags, counterparty{...}, ref, cheque_no, parse_rule, reasons}."""
    t = re.sub(r"\s+", " ", text or "").strip()
    out = {"channel": "OTHER", "tags": [], "ref": None, "cheque_no": None, "reasons": [],
           "counterparty": {"key": None, "name": None, "vpa": None, "ifsc": None, "account_masked": None,
                            "bank": None, "parse_rule": None}}
    cp = out["counterparty"]
    matched_channel = None
    for p in patterns:
        m = p["_re"].search(t)
        if not m:
            continue
        if p["channel"] is None:          # tag-only pattern (salary, EMI)
            if p["tag"] not in out["tags"]:
                out["tags"].append(p["tag"])
            continue
        if matched_channel:
            continue
        matched_channel = p["channel"]
        g = m.groupdict()
        cp["parse_rule"] = p["id"]
        cp["name"] = _clean(g.get("name"))
        cp["vpa"] = (g.get("vpa") or "").lower() or None
        if cp["vpa"] and "@" not in cp["vpa"]:
            cp["vpa"] = None
        cp["ifsc"] = (g.get("ifsc") or "").upper() or None
        cp["bank"] = _clean(g.get("bank"))
        acct = g.get("acct")
        cp["account_masked"] = _clean(acct)
        out["ref"] = _clean(g.get("ref"))
        if p["channel"] == "CHEQUE" and out["ref"] and re.fullmatch(r"\d{6}", out["ref"]):
            out["cheque_no"] = out["ref"]
    if matched_channel:
        out["channel"] = matched_channel
    else:
        for rx, ch in _KEYWORDS:
            if re.search(rx, t, re.IGNORECASE):
                out["channel"] = ch
                out["reasons"].append("channel_keyword_only")
                break
        else:
            out["reasons"].append("narration_unparsed")
    # identifiers anywhere in the text (only when the pattern did not give them)
    if not cp["vpa"]:
        m = _VPA.search(t)
        cp["vpa"] = m.group(1).lower() if m else None
    if not cp["ifsc"]:
        m = _IFSC.search(t.upper())
        cp["ifsc"] = m.group(1) if m else None
    if not cp["account_masked"]:
        m = _MASKED_ACC.search(t)
        cp["account_masked"] = m.group(1) if m else None
    cp["key"] = counterparty_key(cp["vpa"], cp["account_masked"], cp["ifsc"], cp["name"])
    return out
