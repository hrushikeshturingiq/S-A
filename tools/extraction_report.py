"""Extraction health report: why a statement or scan was read badly. NUMBERS AND CODES ONLY.

Reads the results in the output dir (Stage 1 <doc_id>.json + Stage 2 <doc_id>.transactions.json) and prints, per
document and page: how the page was read (text layer or OCR) and WHY, text-layer cleanliness / chars / image cover,
OCR confidence, table method + size, and for statements reconciliation, row breaks, dropped rows and which columns
were recognised. Never prints document text, names, file names or amounts' meaning beyond counts. Safe to paste.

    .venv\\Scripts\\python.exe tools\\extraction_report.py                 # asks for the results folder
    .venv\\Scripts\\python.exe tools\\extraction_report.py --output-dir D:\\Cases\\01\\results --doc doc_ab12...
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from stage1.config import load_config  # noqa: E402

DOC_RE = re.compile(r"^doc_[0-9a-f]{16}$")
ROLES = ("date", "narration", "debit", "credit", "amount", "balance")


def _mean(xs):
    xs = [x for x in xs if isinstance(x, (int, float))]
    return round(sum(xs) / len(xs), 3) if xs else None


BUCKETS = ((0.5, "<0.50"), (0.7, "0.50-0.70"), (0.85, "0.70-0.85"), (0.95, "0.85-0.95"), (1.01, ">=0.95"))


def conf_stats(confs) -> dict:
    """min / median / mean + bucket counts of the OCR model's per-line confidence (0..1)."""
    xs = sorted(x for x in confs if isinstance(x, (int, float)))
    if not xs:
        return {}
    b = Counter()
    for x in xs:
        b[next(lbl for hi, lbl in BUCKETS if x < hi)] += 1
    return {"n": len(xs), "min": round(xs[0], 3), "median": round(xs[len(xs) // 2], 3),
            "mean": round(sum(xs) / len(xs), 3), "buckets": b}


def fmt_conf(st) -> str:
    if not st:
        return "n=0"
    return (f"n={st['n']} min={st['min']} median={st['median']} mean={st['mean']} ["
            + " ".join(f"{lbl}:{st['buckets'].get(lbl, 0)}" for _, lbl in BUCKETS) + "]")


def cell_confs(tables):
    out = []
    for t in tables or []:
        for r in t.get("rows", []):
            for c in (r.get("cells", []) if isinstance(r, dict) else r):
                if isinstance(c, dict) and not c.get("empty"):
                    out.append(c.get("confidence"))
    return out


def _table_shape(tables):
    if not tables:
        return "none"
    out = []
    for t in tables:
        rows = t.get("rows", [])
        cols = Counter(len(r.get("cells", r) if isinstance(r, dict) else r) for r in rows)
        out.append(f"{len(rows)}x{cols.most_common(1)[0][0] if cols else 0}")
    return ",".join(out)


def page_line(pg) -> tuple[str, list[str]]:
    tl = pg.get("text_layer_check") or {}
    items = pg.get("items") or []
    conf = [i.get("confidence") for i in items]
    low = sum(1 for i in items if i.get("needs_review"))
    tb = pg.get("tables") or {}
    m = pg.get("extraction_method")
    flags = []
    if m == "ocr" and tl.get("char_count", 0) >= 30:
        flags.append("TEXT_LAYER_EXISTS_BUT_OCR_USED")
    if m == "text_layer" and (tl.get("cleanliness_score") or 1) < 0.9:
        flags.append("TEXT_LAYER_LOW_CLEANLINESS")
    if items and low / len(items) > 0.2:
        flags.append("MANY_LOW_CONFIDENCE_ITEMS")
    if not items:
        flags.append("NO_TEXT_ITEMS")
    if not tb.get("tables"):
        flags.append("NO_TABLE")
    s = (f"  p{pg.get('page')}: {m or '-'} status={pg.get('status')} reasons={'|'.join(pg.get('reasons', [])) or '-'}"
         f" | layer: chars={tl.get('char_count')} clean={tl.get('cleanliness_score')} text_area={tl.get('text_area_ratio')}"
         f" image_cover={tl.get('image_area_ratio')} why_not_layer={'|'.join(tl.get('reasons', [])) or '-'}"
         f" scripts={'|'.join(tl.get('scripts', []) or pg.get('scripts', []) or []) or '-'}"
         f" | items={len(items)} mean_conf={_mean(conf)} low_conf={low}"
         f" variant={pg.get('variant_used') or '-'}"
         f" | table={tb.get('primary_used') or '-'} ({tb.get('primary_reason') or '-'}) shape={_table_shape(tb.get('tables'))}")
    if m == "ocr":
        vm = pg.get("variant_mean_confidence") or {}
        s += ("\n      OCR model confidence (lines): " + fmt_conf(conf_stats(conf))
              + f" | gray={vm.get('gray', '-')} binary={vm.get('binary', '-')} used={pg.get('variant_used') or '-'}"
              + f" | threshold={pg.get('confidence_threshold')}"
              + "\n      OCR table-cell confidence: " + fmt_conf(conf_stats(cell_confs(tb.get('tables')))))
    elif items:
        s += f"\n      text layer: no OCR model used; confidence = page cleanliness {tl.get('cleanliness_score')}"
    return s, flags


def stage2_lines(t) -> list[str]:
    r = t.get("reconciliation") or {}
    chk = r.get("check") or {}
    txns = t.get("transactions") or []
    nr = Counter(c for x in txns if x.get("needs_review") for c in x.get("reasons", []))
    out = [f"  statement: verdict={t.get('verdict')} reasons={'|'.join(t.get('reasons', [])) or '-'}"
           f" warnings={'|'.join(t.get('warnings', [])) or '-'}",
           f"  txns={len(txns)} needs_review={sum(1 for x in txns if x.get('needs_review'))}"
           f" recon={r.get('status')} diff_paise={chk.get('diff_paise')} row_breaks={r.get('row_breaks')}"
           f" unchecked={r.get('unchecked_rows')} opening_from={t.get('opening_source')} closing_from={t.get('closing_source')}"
           f" order={t.get('order')} dayfirst_proven={t.get('dayfirst_proven')}",
           "  rows_dropped: " + " ".join(f"{k}={v}" for k, v in (t.get("rows_dropped") or {}).items() if v)]
    if nr:
        out.append("  needs_review row reasons: " + " ".join(f"{k}={v}" for k, v in nr.most_common(8)))
    for cm in t.get("column_maps") or []:
        roles = cm.get("roles") or {}
        missing = [x for x in ROLES if x not in roles]
        out.append(f"  table p{cm.get('page')}#{cm.get('table_index')}: method={cm.get('method')} cols={cm.get('n_cols')}"
                   f" header_row={cm.get('header_row')} roles={'|'.join(sorted(roles)) or 'NONE'}"
                   f" missing={'|'.join(missing) or '-'} reasons={'|'.join(cm.get('reasons', [])) or '-'}")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--output-dir")
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    ap.add_argument("--doc", action="append", help="only this doc ID (repeatable)")
    a = ap.parse_args(argv)
    from stage1.config import ConfigError
    from stage1.locations import choose_output_dir

    try:
        out = choose_output_dir(load_config(Path(a.config)), a.output_dir, must_exist=True)
    except ConfigError as e:
        print(f"REFUSED TO START: {e}")
        return 3
    docs = sorted(p for p in out.glob("doc_*.json") if DOC_RE.match(p.stem))
    if a.doc:
        docs = [p for p in docs if p.stem in set(a.doc)]
    if not docs:
        print("no Stage 1 results found in the configured output dir")
        return 1
    totals = Counter()
    all_ocr = []
    for p in docs:
        d = json.loads(p.read_text(encoding="utf-8"))
        pages = d.get("pages") or []
        meth = Counter(pg.get("extraction_method") for pg in pages)
        print(f"{p.stem}: kind={d.get('kind')} status={d.get('status')} reasons={'|'.join(d.get('reasons', [])) or '-'}"
              f" pages={len(pages)} text_layer={meth.get('text_layer', 0)} ocr={meth.get('ocr', 0)}"
              f" device={(d.get('ocr_device') or {}).get('used', '-')}")
        for pg in pages:
            s, flags = page_line(pg)
            print(s + (("  << " + " ".join(flags)) if flags else ""))
            totals.update(flags)
            if pg.get("extraction_method") == "ocr":
                all_ocr += [i.get("confidence") for i in pg.get("items") or []]
            totals.update(f"page_method_{pg.get('extraction_method')}" for _ in [0])
            for c in (pg.get("text_layer_check") or {}).get("reasons", []):
                totals[f"why_not_layer_{c}"] += 1
        t2 = out / f"{p.stem}.transactions.json"
        if t2.is_file():
            t = json.loads(t2.read_text(encoding="utf-8"))
            for ln in stage2_lines(t):
                print(ln)
            totals[f"recon_{(t.get('reconciliation') or {}).get('status')}"] += 1
        elif d.get("kind") in ("pdf", "xlsx", "xls"):
            print("  statement: no Stage 2 result")
        print()
    print("OCR MODEL CONFIDENCE, all OCR pages: " + fmt_conf(conf_stats(all_ocr)))
    print("SUMMARY: " + " ".join(f"{k}={v}" for k, v in sorted(totals.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
