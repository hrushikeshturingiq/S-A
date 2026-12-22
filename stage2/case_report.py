"""Case summary PDFs (offline, PyMuPDF). Every flag cites its rule, kind, verification, source law, source URL,
the transactions it rests on (with statement page) and the CA decision. Wording: flags for CA review only.

Contains document content (amounts, counterparty names): the PDF is returned to the local UI / written to output/
only. Nothing is logged except counts.
"""
from __future__ import annotations

import re
import time

import fitz  # PyMuPDF

from stage1.logging_setup import log_event

PAGE_W, PAGE_H, M = 595, 842, 40
DISCLAIMER = ("Prepared automatically from bank statements for review by a Chartered Accountant. Flags are "
              "indicators for review, not findings that any person committed an offence. Extraction can be wrong: "
              "rows with reconciliation breaks or 'needs review' must be checked against the source statement.")


def _rs(p: int | None) -> str:
    if p is None:
        return "-"
    neg, p = p < 0, abs(int(p))
    r, ps = divmod(p, 100)
    s = str(r)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts) + "," + tail
    return ("-" if neg else "") + "Rs " + s + f".{ps:02d}"


class _Writer:
    def __init__(self, title: str):
        self.doc = fitz.open()
        self.title = title
        self.page = None
        self.y = 0.0
        self._new()

    def _new(self):
        self.page = self.doc.new_page(width=PAGE_W, height=PAGE_H)
        self.y = M
        self.page.insert_text((M, PAGE_H - 20), f"{self.title}  -  flags for CA review, not findings  -  page "
                              f"{self.doc.page_count}", fontsize=7, color=(0.4, 0.4, 0.4))

    def text(self, s: str, size: float = 9, bold: bool = False, color=(0, 0, 0), indent: float = 0, gap: float = 3):
        font = "hebo" if bold else "helv"
        width = PAGE_W - 2 * M - indent
        # wrap by measured width
        words, lines, cur = (s or "").replace("₹", "Rs ").split(), [], ""
        for w in words:
            t = (cur + " " + w).strip()
            if fitz.get_text_length(t, fontname=font, fontsize=size) > width and cur:
                lines.append(cur)
                cur = w
            else:
                cur = t
        lines.append(cur)
        for ln in lines:
            if self.y + size + 4 > PAGE_H - 36:
                self._new()
            self.page.insert_text((M + indent, self.y + size), ln, fontsize=size, fontname=font, color=color)
            self.y += size + 2
        self.y += gap

    def rule(self):
        if self.y + 6 > PAGE_H - 36:
            self._new()
        self.page.draw_line((M, self.y), (PAGE_W - M, self.y), color=(0.75, 0.75, 0.75), width=0.5)
        self.y += 6

    def bytes(self) -> bytes:
        return self.doc.tobytes(garbage=3, deflate=True)


def _ctx(case, file_names: dict | None = None) -> dict:
    """Readable labels for the report (the user must never have to read an ID):
    files = doc_id -> file name ("Statement N" when unknown), flags = hit_id -> flag number (rule_hits order),
    accts = account_key -> "<holder> (<bank>, <masked number>)"."""
    names = getattr(case, "file_names", None) or file_names or {}
    files = {s["doc_id"]: names.get(s["doc_id"]) or f"Statement {i}" for i, s in enumerate(case.statements, 1)}
    flags = getattr(case, "flag_no", None) or {h["hit_id"]: i for i, h in enumerate(case._hits(), 1)}
    holder = {}
    for st in case.statements:
        holder.setdefault(st["account"]["key"], (st["account"].get("holder") or st["account"].get("name")))
    accts = {}
    for k, m in case.account_meta.items():
        who = holder.get(k) or ("Account" if m.get("masked") else "Unknown account")
        inner = ", ".join(x for x in (m.get("bank"), m.get("masked")) if x)
        accts[k] = f"{who} ({inner})" if inner else who
    return {"files": files, "flags": flags, "accts": accts}


def _alabel(ctx: dict, key) -> str:
    return ctx["accts"].get(key) or "Unknown account"


def _txn_ref(ctx: dict, tid: str) -> str:
    doc, _, n = tid.partition(":t")
    return f"{ctx['files'].get(doc, 'Statement')}, row {int(n) if n.isdigit() else '?'}"


def _account_section(w: _Writer, case, account_key: str, risk: dict, sources: dict, ctx: dict) -> int:
    meta = case.account_meta.get(account_key, {})
    w.text(f"Account: {_alabel(ctx, account_key)}", 14, True, gap=2)
    w.text(f"Bank {meta.get('bank') or '-'}   Account number {meta.get('masked') or '-'}   "
           f"Statements {len(meta.get('docs', []))}", 8, color=(0.3, 0.3, 0.3))
    acc_src = next((a for a in sources["accounts"] if a["account_key"] == account_key), None)
    for s in [x for x in case.statements if x["account"]["key"] == account_key]:
        rc = s["reconciliation"]
        chk = rc["check"]
        w.text(f"Statement file {ctx['files'].get(s['doc_id'])}: period {s['period'].get('from')} to {s['period'].get('to')}, "
               f"{len(s['transactions'])} transactions, opening {_rs(s['opening_balance_paise'])} "
               f"({s.get('opening_source')}), closing {_rs(s['closing_balance_paise'])} ({s.get('closing_source')}). "
               f"Reconciliation: {rc['status'].upper()} (opening + credits - debits = closing, difference "
               f"{_rs(chk.get('diff_paise'))}; row breaks {rc.get('row_breaks', 0)}, unchecked rows {rc.get('unchecked_rows', 0)}).",
               9, color=(0.7, 0, 0) if rc["status"] == "break" else (0, 0, 0))
    if acc_src:
        if acc_src["gaps"]:
            w.text("Coverage gaps (no statement): " + "; ".join(f"{g['from']} to {g['to']} ({g['days']} days)"
                                                                 for g in acc_src["gaps"]), 9, color=(0.7, 0, 0))
        if acc_src["overlaps"]:
            w.text(f"Overlapping statement periods: {len(acc_src['overlaps'])}", 9)
        if acc_src["duplicate_txns"]:
            w.text(f"Possible duplicate transactions across statements: {acc_src['duplicate_txns']}", 9)
    hits = [h for h in risk["hits"] if h["account_key"] == account_key]
    ra = next((a for a in risk["accounts"] if a["account_key"] == account_key), None)
    if ra:
        w.text(f"Prioritisation score {ra['score']} (aid only; weights statutory 3, heuristic 1, unverified x0.5, "
               f"reconciliation break 2). Flags: {ra['hits']} (statutory {ra['by_kind'].get('statutory', 0)}, "
               f"heuristic {ra['by_kind'].get('heuristic', 0)}).", 9)
    w.rule()
    if not hits:
        w.text("No flags raised for this account by the rules that were run.", 9)
    for i, h in enumerate(hits, 1):
        d = h.get("decision") or {}
        fno = ctx["flags"].get(h["hit_id"], i)
        w.text(f"Flag {fno}: {h.get('rule_title') or h['rule_id']}", 10, True, gap=1)
        w.text(f"Rule {h['rule_id']} | {h.get('rule_kind')} | verification: {str(h.get('verification')).upper()}"
               f" | window {h['window'].get('from')} to {h['window'].get('to')}", 8, indent=10,
               color=(0.3, 0.3, 0.3), gap=1)
        w.text(h["message"], 9, indent=10, gap=1)
        vals = ", ".join(f"{k} {v}" for k, v in h["values"].items())
        if vals:
            w.text("Values: " + vals, 8, indent=10, gap=1)
        w.text(f"Source: {h.get('source_law')}" + (f" (applicable: {h['applicable_act']})" if h.get("applicable_act")
                                                   else ""), 8, indent=10, gap=1)
        w.text(f"Source URL: {h.get('source_url')} (accessed {h.get('accessed')})", 7, indent=10,
               color=(0.3, 0.3, 0.3), gap=1)
        w.text(f"CA decision: {d.get('status', 'open')}" + (f" - {d['note']}" if d.get("note") else "")
               + (f" ({d['ts']})" if d.get("ts") else ""), 8, True, indent=10, gap=1)
        w.text("Transactions cited:", 8, indent=10, gap=0)
        for tid in h["txn_ids"][:40]:
            t = case.txns.get(tid)
            if not t:
                continue
            cp = (t.get("counterparty") or {}).get("name") or (t.get("counterparty") or {}).get("vpa") or "-"
            src = t.get("source") or {}
            w.text(f"{t['date']}  {t['direction']}  {_rs(t['amount_paise'])}  {t['channel']}  {cp}  "
                   f"balance {_rs(t.get('balance_paise'))}  [{_txn_ref(ctx, tid)}, page {src.get('page')}, rows {src.get('rows')}]"
                   + ("  RECONCILIATION BREAK" if t["reconciliation"]["status"] == "break" else "")
                   + ("  needs review" if t.get("needs_review") else ""), 7.5, indent=20, gap=0)
        if len(h["txn_ids"]) > 40:
            w.text(f"... and {len(h['txn_ids']) - 40} more transactions", 7.5, indent=20, gap=0)
        w.y += 6
    return len(hits)


REDACTED_LINE = "REDACTED COPY - names, account numbers, UPI IDs and narrations replaced"

# ---------------------------------------------------------------------------------------------- redaction
# Same styles as frontend/app.js (redactValue): "Party 001", "Account 01", "vpa001@hidden", "[narration hidden]",
# dots for ref / cheque numbers, "IFSC hidden". Same real value -> same pseudonym inside one PDF.
_KEEP_LABEL = re.compile(r"^(cash|unknown|other\b|atm|charges|interest|bank charges)", re.I)
_INTERNAL = re.compile(r"^(doc|acct|cp|ent|h|mp|unk)_[0-9a-z_]+$")
_PARTY_KEYS = {"holder", "name", "names", "counterparty", "entity_a", "entity_b", "related_note",
               "name_or_vpa_or_account", "owner"}
_ACCT_KEYS = {"masked", "number_masked", "account_masked", "account_key_or_masked"}
_LOOKS_ACCT = re.compile(r"^([X*x\u2022]{2,}\s?\d{2,}|\d{6,})$")


class _Redactor:
    def __init__(self):
        self.party, self.acct, self.vpa, self.file = {}, {}, {}, {}
        self.scrub_pairs: list[tuple[str, str]] = []     # (real text, replacement), longest first when applied
        self.digit_runs: set[str] = set()

    @staticmethod
    def _pseudo(m: dict, prefix: str, v, pad: int) -> str:
        k = str(v).strip().upper()
        if k not in m:
            m[k] = prefix + str(len(m) + 1).zfill(pad)
        return m[k]

    def r_party(self, v): return self._pseudo(self.party, "Party ", v, 3)
    def r_acct(self, v): return self._pseudo(self.acct, "Account ", v, 2)
    def r_vpa(self, v): return self._pseudo(self.vpa, "vpa", v, 3) + "@hidden"
    def r_file(self, v): return self._pseudo(self.file, "Statement ", v, 2)

    def value(self, key, v):
        if not isinstance(v, str) or not v:
            return v
        if _INTERNAL.match(v):
            return v
        if key == "file_name":
            return self.r_file(v)
        if key == "narration":
            return "[narration hidden]"
        if key in ("ref", "cheque_no"):
            return "\u2022\u2022\u2022\u2022"
        if key in ("ifsc", "ifscs"):
            return "IFSC hidden"
        if key in ("vpa", "vpas"):
            return self.r_vpa(v)
        if key in _ACCT_KEYS:
            return self.r_acct(v)
        if key == "note":
            return "[note hidden]"
        if key == "label":
            return v if _KEEP_LABEL.match(v) else self.r_acct(v) if _LOOKS_ACCT.match(v.strip()) else self.r_party(v)
        if key in _PARTY_KEYS:
            s = v.strip()
            return self.r_acct(v) if _LOOKS_ACCT.match(s) else self.r_vpa(v) if "@" in s else self.r_party(v)
        return v

    def deep(self, o, key=None):
        if isinstance(o, list):
            return [self.deep(x, key) for x in o]
        if isinstance(o, dict):
            return {k: self.deep(v, k) for k, v in o.items()}
        return self.value(key, o)

    # --- free text (rule-hit messages, evidence lists, lead reasons): replace every real value we have seen
    def learn(self, case):
        """Collect every real identifying string in the case so free text can be scrubbed."""
        pairs: dict[str, str] = {}

        def add(real, repl):
            real = (real or "").strip()
            if len(real) >= 3 and real not in pairs:
                pairs[real] = repl

        for s in case.statements:
            a = s.get("account") or {}
            for k, v in a.items():
                if k in ("number_masked", "masked") and v:
                    add(v, self.r_acct(v))
                    self.digit_runs.update(re.findall(r"\d{3,}", v))
                elif k in ("holder", "name") and v:
                    add(v, self.r_party(v))
            for t in s["transactions"]:
                cp = t.get("counterparty") or {}
                if cp.get("name"):
                    add(cp["name"], self.r_party(cp["name"]))
                if cp.get("vpa"):
                    add(cp["vpa"], self.r_vpa(cp["vpa"]))
                if cp.get("account_masked"):
                    add(cp["account_masked"], self.r_acct(cp["account_masked"]))
                    self.digit_runs.update(re.findall(r"\d{3,}", cp["account_masked"]))
                if cp.get("ifsc"):
                    add(cp["ifsc"], "IFSC hidden")
                if t.get("narration"):
                    add(t["narration"], "[narration hidden]")
        for e in case.entities().get("entities", []):
            for n in e.get("names") or []:
                add(n, self.r_party(n))
            for v in e.get("vpas") or []:
                add(v, self.r_vpa(v))
            if e.get("related_note"):
                add(e["related_note"], "[note hidden]")
        self.scrub_pairs = sorted(pairs.items(), key=lambda kv: -len(kv[0]))

    def scrub(self, o):
        """Apply the learned replacements to every string left in a (already key-redacted) structure."""
        if isinstance(o, list):
            return [self.scrub(x) for x in o]
        if isinstance(o, dict):
            return {k: self.scrub(v) for k, v in o.items()}
        if not isinstance(o, str) or not o or _INTERNAL.match(o):
            return o
        out = o
        for real, repl in self.scrub_pairs:
            if real.lower() in out.lower():
                out = re.sub(re.escape(real), lambda _m, r=repl: r, out, flags=re.I)
        for d in self.digit_runs:
            out = re.sub(rf"(?<![\w.,]){re.escape(d)}(?![\w])", "xxxx", out)
        return out

    def clean(self, o):
        return self.scrub(self.deep(o))


class _RedactedCase:
    """Same read interface the PDF writer uses (statements, txns, account_meta, risk, sources, graph, entities),
    built from pseudonymised copies. The real Case is never modified."""

    def __init__(self, case, file_names: dict | None = None):
        self.r = _Redactor()
        self.r.learn(case)
        c = self.r.clean
        # file names can hold customer names: "Statement 01", "Statement 02" ... (same file -> same label)
        self.file_names = {s["doc_id"]: self.r.r_file((file_names or {}).get(s["doc_id"]) or s["doc_id"])
                           for s in case.statements}
        self.flag_no = {h["hit_id"]: i for i, h in enumerate(case._hits(), 1)}
        self.account_meta = {k: c(v) for k, v in case.account_meta.items()}
        self.statements = []
        for s in case.statements:
            s2 = {k: v for k, v in s.items() if k != "transactions"}
            s2["account"] = c(s["account"])
            s2["transactions"] = c(s["transactions"])
            self.statements.append(s2)
        self.txns = {tid: c(t) for tid, t in case.txns.items()}
        self._risk, self._sources = c(case.risk()), c(case.sources())
        self._graph, self._entities = c(case.graph()), c(case.entities())

    def _hits(self): return []          # numbering comes from flag_no (taken from the real case)
    def risk(self): return self._risk
    def sources(self): return self._sources
    def graph(self): return self._graph
    def entities(self): return self._entities


def account_pdf(case, account_key: str, redact: bool = False, file_names: dict | None = None) -> bytes:
    if redact:
        case = _RedactedCase(case, file_names)
    w = _Writer("Account case summary")
    w.text("Account case summary", 18, True, gap=2)
    if redact:
        w.text(REDACTED_LINE, 9, True, color=(0.7, 0, 0))
    w.text(f"Generated {time.strftime('%Y-%m-%d %H:%M')} (offline)", 8, color=(0.3, 0.3, 0.3))
    w.text(DISCLAIMER, 8, color=(0.4, 0.1, 0.1))
    w.rule()
    risk, sources = case.risk(), case.sources()
    n = _account_section(w, case, account_key, risk, sources, _ctx(case, file_names))
    log_event("case_report", status="done", reasons=["account"] + (["redacted"] if redact else []), hits=n)
    return w.bytes()


def case_pdf(case, redact: bool = False, file_names: dict | None = None) -> bytes:
    if redact:
        case = _RedactedCase(case, file_names)
    w = _Writer("Case summary")
    risk, sources = case.risk(), case.sources()
    ctx = _ctx(case, file_names)
    ent_label = {e["id"]: e.get("label") for e in risk.get("entities", [])}
    w.text("Case summary", 18, True, gap=2)
    if redact:
        w.text(REDACTED_LINE, 9, True, color=(0.7, 0, 0))
    w.text(f"Generated {time.strftime('%Y-%m-%d %H:%M')} (offline). Accounts {len(case.account_meta)}, statements "
           f"{len(case.statements)}, transactions {len(case.txns)}, flags {len(risk['hits'])}.", 9)
    w.text(DISCLAIMER, 8, color=(0.4, 0.1, 0.1))
    w.rule()
    w.text("Leads (prioritisation aid)", 12, True)
    for l in risk["leads"][:15]:
        who = _alabel(ctx, l["id"]) if l["kind"] == "account" else (ent_label.get(l["id"]) or "Unnamed party")
        w.text(f"{l['rank']}. {l['kind']} {who}  score {l['score']}  why: {', '.join(l['why'])}", 9, indent=10,
               gap=0)
    w.y += 6
    g = case.graph()
    if g["circular"] or g["layered"]:
        w.text("Fund-flow patterns across case accounts", 12, True)
        for c in g["circular"]:
            w.text(f"Circular flow (Flag {ctx['flags'].get(c['hit_id'], '?')}): accounts "
                   f"{', '.join(_alabel(ctx, a) for a in c['accounts'])}", 9, indent=10, gap=0)
        for n, c in enumerate(g["layered"], 1):
            w.text(f"Layered chain {n}: {c['hops']} hops {' -> '.join(_alabel(ctx, a) for a in c['accounts'])}, "
                   f"{c['start_date']} to {c['end_date']}, {_rs(c['start_paise'])} -> {_rs(c['end_paise'])} "
                   f"({c['retained_pct']}% retained) - candidate, matched by amount and date", 9, indent=10, gap=0)
        w.y += 6
    ent = case.entities()
    common = [e for e in ent["entities"] if e["id"] in set(ent["common"])][:20]
    if common:
        w.text("Counterparties common to several case accounts", 12, True)
        for e in common:
            w.text(f"{', '.join(e['names'][:2]) or ', '.join(e['vpas'][:1]) or 'Unnamed party'}: {len(e['accounts'])} "
                   f"accounts, received {_rs(e['in_paise'])}, paid {_rs(e['out_paise'])}"
                   + ("  (related party: " + e["related_note"] + ")" if e["related_party"] else ""), 9, indent=10,
                   gap=0)
        w.y += 6
    total = 0
    for a in [x["account_key"] for x in risk["accounts"]] + [k for k in case.account_meta
                                                            if k not in {x["account_key"] for x in risk["accounts"]}]:
        w._new()
        total += _account_section(w, case, a, risk, sources, ctx)
    log_event("case_report", status="done", reasons=["case"], hits=total, accounts=len(case.account_meta))
    return w.bytes()
