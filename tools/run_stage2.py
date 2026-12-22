"""Stage 2 runner: Stage 1 document JSONs -> transaction records, reconciliation, audit log, rule hits.

Usage (from the project root, after tools/run_stage1.py):
    .venv\\Scripts\\python.exe tools\\run_stage2.py [--output-dir output] [--no-rules]

Reads   output/<doc_id>.json            (Stage 1 result; only PDFs/text pages with tables are used)
Writes  output/<doc_id>.transactions.json, output/<doc_id>.audit.jsonl, output/rule_hits.json,
        output/stage2_summary.csv (numbers + codes only)
Prints only doc IDs, counts and codes. Network guard on.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


DOC_RE = __import__("re").compile(r"^doc_[0-9a-f]{16}$")


def _extract_one(p: Path, cfg: dict, out_dir: Path, di: int, dn, statements: list, rows: list, emit) -> None:
    from stage2.transactions import extract_statement, write_outputs

    s1 = json.loads(p.read_text(encoding="utf-8"))
    emit("stage2", "extracting", doc_i=di, doc_n=dn, doc=s1.get("doc_id"))
    if not any((pg.get("tables") or {}).get("tables") for pg in s1.get("pages", [])) and not s1.get("sheets"):
        rows.append({"doc_id": s1["doc_id"], "verdict": "", "reason": "no_tables"})
        emit("stage2", "skipped", doc_i=di, doc_n=dn, doc=s1.get("doc_id"), reason="no_tables")
        return
    res = extract_statement(s1, cfg)
    if not res["transactions"]:
        rows.append({"doc_id": s1["doc_id"], "verdict": res["verdict"], "reason": "no_transactions_found"})
        emit("stage2", "skipped", doc_i=di, doc_n=dn, doc=s1.get("doc_id"), reason="no_transactions_found")
        return
    write_outputs(res, out_dir)
    res.pop("_audit", None)
    statements.append(res)
    rc = res["reconciliation"]
    rows.append({"doc_id": res["doc_id"], "verdict": res["verdict"], "reason": "|".join(res["reasons"]),
                 "transactions": len(res["transactions"]), "reconciliation": rc["status"],
                 "row_breaks": rc["row_breaks"], "unchecked_rows": rc["unchecked_rows"],
                 "statement_diff_paise": rc["check"]["diff_paise"],
                 "needs_review_rows": sum(t["needs_review"] for t in res["transactions"]),
                 "order": res["order"], "dayfirst_proven": res["dayfirst_proven"],
                 **{f"dropped_{k}": v for k, v in res["rows_dropped"].items()}})
    emit("stage2", "extracted", doc_i=di, doc_n=dn, doc=res["doc_id"],
         transactions=len(res["transactions"]), recon=rc["status"], row_breaks=rc["row_breaks"])
    print(f"{res['doc_id']}: {len(res['transactions'])} transactions, reconciliation {rc['status']}"
          f" ({rc['row_breaks']} row breaks, {rc['unchecked_rows']} unchecked), verdict {res['verdict']}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    ap.add_argument("--output-dir", "--output", default=None,
                    help="folder with the Stage 1 results (default: config paths.output_dir, else asked)")
    ap.add_argument("--no-rules", action="store_true", help="skip the rules engine")
    ap.add_argument("--follow", action="store_true",
                    help="pipeline mode: read doc IDs from stdin as Stage 1 finishes them; END runs the rules")
    args = ap.parse_args()

    from stage1 import netguard
    from stage1.config import load_config
    from stage1.logging_setup import setup_logging

    from stage1.config import ConfigError
    from stage1.locations import choose_output_dir

    try:
        cfg = load_config(args.config)
        out_dir = choose_output_dir(cfg, args.output_dir, must_exist=True)
    except ConfigError as e:
        print(f"REFUSED TO START: {e}")
        return 3
    log_dir = Path(cfg["paths"]["log_dir"])
    netguard.install(log_dir / "network_guard.log")
    setup_logging(cfg["logging"]["level"], cfg["logging"]["third_party_level"], log_dir)
    from stage1.progress import emit

    statements, rows = [], []
    if args.follow:
        # Pipeline mode: doc IDs arrive on stdin as Stage 1 finishes each document; 'END' = Stage 1 is done.
        emit("stage2", "following")
        di = 0
        for line in sys.stdin:
            did = line.strip()
            if did == "END":
                break
            if not DOC_RE.match(did):
                continue
            if not (out_dir / f"{did}.json").is_file():
                emit("stage2", "skipped", doc=did, reason="no_file")
                continue
            di += 1
            _extract_one(out_dir / f"{did}.json", cfg, out_dir, di, None, statements, rows, emit)
    else:
        s1_files = [p for p in sorted(out_dir.glob("doc_*.json")) if p.name.count(".") == 1]
        emit("stage2", "found_documents", doc_n=len(s1_files))
        for di, p in enumerate(s1_files, 1):
            _extract_one(p, cfg, out_dir, di, len(s1_files), statements, rows, emit)
    if not args.no_rules and statements:
        from stage2.rules import run_rules, write_hits

        emit("stage2", "rules", accounts=len(statements), transactions=sum(len(x["transactions"]) for x in statements))
        hits = run_rules(statements, cfg, inputs_dir=out_dir / "case_inputs")
        emit("stage2", "rules_done", hits=len(hits["hits"]))
        write_hits(hits, out_dir)
        print(f"rule hits: {len(hits['hits'])} (flags for CA review, not findings); "
              f"{len(hits['not_implemented'])} catalogue rules not run (reasons in rule_hits.json)")
    cols = sorted({k for r in rows for k in r}, key=lambda k: (k != "doc_id", k))
    with (out_dir / "stage2_summary.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    blocked = netguard.attempts()
    print(f"network attempts blocked during run: {len(blocked)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
