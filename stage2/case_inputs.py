"""Case inputs the investigator supplies (corporate data / tax records / case intelligence) and CA decisions.

Saved under the case-inputs dir (default output/case_inputs/, gitignored). CSV in, validated, stored as JSON.
Every save and decision is appended to decisions_audit.jsonl (ids, codes, counts, timestamps — no names).
"""
from __future__ import annotations

import csv
import io
import json
import re
import time
from pathlib import Path

from stage1.logging_setup import log_event

KINDS = {
    "related_parties": ["name_or_vpa_or_account", "relation", "note"],
    "declared_income": ["account_key_or_masked", "financial_year", "declared_income_inr", "source"],
    "entity_links": ["entity_a", "entity_b", "relation", "source"],
}
EXAMPLES = {
    "related_parties": "RAVI KUMAR,brother,from case file",
    "declared_income": "XXXX1234,FY2025-26,850000,ITR",
    "entity_links": "ACME TRADERS,RAVI KUMAR,director_of,corporate registry",
}
FLAG_STATUS = ("open", "explained", "follow_up", "not_relevant")
MERGE_STATUS = ("accepted", "rejected", "proposed")
_FY = re.compile(r"^FY\d{4}-\d{2}$")
MAX_ROWS = 20000


def _audit(inputs_dir: Path, line: dict) -> None:
    inputs_dir.mkdir(parents=True, exist_ok=True)
    line = {"ts": round(time.time(), 3), **line}
    with (inputs_dir / "decisions_audit.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")


def save_input(kind: str, csv_text: str, inputs_dir: Path) -> dict:
    if kind not in KINDS:
        return {"ok": False, "rows": 0, "errors": ["unknown_kind"]}
    rows = list(csv.reader(io.StringIO(csv_text.lstrip("\ufeff"))))
    if not rows:
        return {"ok": False, "rows": 0, "errors": ["empty"]}
    head = [h.strip().lower() for h in rows[0]]
    if head != KINDS[kind]:
        return {"ok": False, "rows": 0, "errors": ["bad_header_expected:" + ",".join(KINDS[kind])]}
    out, errors = [], []
    for i, r in enumerate(rows[1:MAX_ROWS + 1], start=2):
        if not any(c.strip() for c in r):
            continue
        if len(r) != len(head):
            errors.append(f"row{i}:wrong_column_count")
            continue
        rec = {h: c.strip() for h, c in zip(head, r)}
        if kind == "declared_income":
            if not _FY.match(rec["financial_year"]):
                errors.append(f"row{i}:bad_financial_year")
                continue
            try:
                rec["declared_income_paise"] = int(round(float(rec.pop("declared_income_inr").replace(",", "")) * 100))
            except ValueError:
                errors.append(f"row{i}:bad_amount")
                continue
        if kind == "entity_links" and (not rec["entity_a"] or not rec["entity_b"]):
            errors.append(f"row{i}:missing_entity")
            continue
        if kind == "related_parties" and not rec["name_or_vpa_or_account"]:
            errors.append(f"row{i}:missing_party")
            continue
        out.append(rec)
    if len(rows) - 1 > MAX_ROWS:
        errors.append("too_many_rows_truncated")
    inputs_dir.mkdir(parents=True, exist_ok=True)
    (inputs_dir / f"{kind}.json").write_text(json.dumps({"updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                                         "rows": out}, ensure_ascii=False, indent=1),
                                             encoding="utf-8")
    _audit(inputs_dir, {"step": "case_input", "decision": "saved", "kind": kind, "rows": len(out),
                        "errors": len(errors)})
    log_event("case_input", status="done", reasons=[kind], rows=len(out), errors=len(errors))
    return {"ok": not errors or bool(out), "rows": len(out), "errors": errors[:50]}


def load_input(kind: str, inputs_dir: Path | None) -> dict:
    if not inputs_dir:
        return {"updated": None, "rows": []}
    p = Path(inputs_dir) / f"{kind}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"updated": None, "rows": []}


def load_decisions(inputs_dir: Path | None) -> dict:
    p = Path(inputs_dir) / "decisions.json" if inputs_dir else None
    if p and p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {"merge": {}, "flag": {}}


def save_decision(kind: str, payload: dict, inputs_dir: Path) -> dict:
    """kind merge: {proposal_id, keys: [k1, k2], decision: accepted|rejected, note}
    kind flag:  {hit_id, status: open|explained|follow_up|not_relevant, note}"""
    d = load_decisions(inputs_dir)
    note = str(payload.get("note") or "")[:2000]
    ts = time.strftime("%Y-%m-%dT%H:%M:%S")
    if kind == "merge":
        pid, dec = str(payload.get("proposal_id") or ""), payload.get("decision")
        keys = payload.get("keys") or []
        if not re.fullmatch(r"mp_[0-9a-f]{12}", pid) or dec not in MERGE_STATUS or \
                not (isinstance(keys, list) and len(keys) == 2 and all(re.fullmatch(r"cp_[0-9a-f]{16}", str(k))
                                                                          for k in keys)):
            return {"ok": False, "errors": ["bad_merge_decision"]}
        d["merge"][pid] = {"keys": keys, "status": dec, "note": note, "ts": ts}
        _audit(inputs_dir, {"step": "merge_decision", "decision": dec, "proposal_id": pid})
    elif kind == "flag":
        hid, st = str(payload.get("hit_id") or ""), payload.get("status")
        if not re.fullmatch(r"h_[0-9a-f]{12}", hid) or st not in FLAG_STATUS:
            return {"ok": False, "errors": ["bad_flag_decision"]}
        d["flag"][hid] = {"status": st, "note": note, "ts": ts}
        _audit(inputs_dir, {"step": "flag_decision", "decision": st, "hit_id": hid})
    else:
        return {"ok": False, "errors": ["unknown_kind"]}
    Path(inputs_dir).mkdir(parents=True, exist_ok=True)
    (Path(inputs_dir) / "decisions.json").write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    log_event("case_decision", status="done", reasons=[kind])
    return {"ok": True}
