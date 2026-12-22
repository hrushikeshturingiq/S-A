"""Local web UI server for Stage 2 results (offline, loopback only).

    python tools/serve_ui.py --demo                 # synthetic fixtures from frontend/demo/
    python tools/serve_ui.py                        # the Load page asks for the input + output folder (or --output-dir)
    python tools/serve_ui.py --port 8765

Binds 127.0.0.1 ONLY (any other host is refused). Network guard installed first (inbound serving does not use
connect). Logs: doc IDs, counts and fixed codes only via stage1.logging_setup.log_event; never file names or text.
Analysis pages: GET /api/graph|trace|entities|sources|risk|timeline/<acct>|report/<acct>.pdf|report/case.pdf (stage2.analysis,
stage2.case_report; 503 backend_not_ready if missing). POST /api/inputs/<kind>, /api/decision/merge|flag need the header
X-Requested-With: fundtrail + Host/Origin 127.0.0.1:<port>; they write only into the case-inputs dir (demo: a temp copy).
POST /api/process {"path": <folder>, "output": <folder>} or {"batch": <upload id>, "output": ...} runs Stage 1 + Stage 2 (child processes) on this machine;
POST /api/upload/new + /api/upload/<batch> (X-File-Ext) copies browser-picked files to <output>/uploads/<batch>/file_NNNN.<ext>;
POST /api/output {"output": <folder>} opens earlier results. Empty output = keep the current folder (error if none yet);
GET /api/process/status = progress (runner stdout: IDs and counts). Refused in demo mode.
doc_index.csv is read server-side, to render page images and to give each statement a readable name. DECISION 2026-12-22
(user: "do not hash anything, user have to understand it better"): the file BASENAME (never the folder path) is sent to the
browser as `file_name` in /api/docs and /api/doc/<id>, and in the `files` map of /api/process/status, for the local screen
only. It is still never written to logs. The on-screen redaction switch pseudonymises it ("Statement 01").
The __main__ guard is required (spawn workers re-import the main script on Windows).
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import secrets
import shutil
import subprocess
import sys
import time
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FRONTEND = ROOT / "frontend"
DEMO = FRONTEND / "demo"
STATIC = {"/": "index.html", "/index.html": "index.html", "/app.js": "app.js", "/style.css": "style.css",
          "/map.js": "map.js", "/analysis.js": "analysis.js", "/labels.js": "labels.js"}
MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".png": "image/png", ".jpg": "image/jpeg", ".json": "application/json"}
CSP = "default-src 'self'; img-src 'self' data:"
DOC_RE = re.compile(r"^doc_[0-9a-f]{16}$")
PAGE_RE = re.compile(r"^[0-9]{1,5}$")
RENDER_DPI = 110
LOOPBACK = "127.0.0.1"
ACCT_RE = re.compile(r"^acct_[0-9a-f]{16}$")
TXN_RE = re.compile(r"^doc_[0-9a-f]{16}:t\d{5}$")
HIT_RE = re.compile(r"^h_[0-9a-f]{12}$")
PROPOSAL_RE = re.compile(r"^mp_[0-9a-f]{12}$")
CP_RE = re.compile(r"^cp_[0-9a-f]{16}$")
MAX_CSV = 1024 * 1024
MAX_JSON = 64 * 1024
CSRF_HEADER, CSRF_VALUE = "X-Requested-With", "fundtrail"
ANALYSIS = DEMO / "analysis"


class BackendNotReady(Exception):
    pass


class NotFound(Exception):
    pass


class FixtureCase:
    """Demo fallback when stage2.analysis is not importable: serves the pre-built synthetic JSON."""

    def _load(self, name: str):
        d = _read_json(ANALYSIS / name)
        if d is None:
            raise NotFound(name)
        return d

    def graph(self): return self._load("graph.json")
    def entities(self): return self._load("entities.json")
    def sources(self): return self._load("sources.json")
    def risk(self): return self._load("risk.json")

    def timeline(self, account_key: str):
        return self._load(f"timeline_{account_key}.json")

    def trace(self, txn_id: str, depth: int = 4, direction: str = "forward"):
        suffix = ".backward" if direction == "backward" else ""
        return self._load(f"trace_{txn_id.replace(':', '_')}{suffix}.json")


def _log(step: str, **kw) -> None:
    from stage1.logging_setup import log_event
    try:
        log_event(step, **kw)
    except ValueError:
        pass  # never let logging rules break serving


def _read_json(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


class Store:
    """Reads result files from one directory. Names are always built from a validated doc ID."""

    def __init__(self, out_dir: Path | None, demo: bool, project_root: Path = ROOT, input_dir: Path | None = None,
                 doc_index: Path | None = None, inputs_dir: Path | None = None, force_fixtures: bool = False):
        self.output_set = out_dir is not None
        if out_dir is None:     # not chosen yet: a path that never exists, so every read finds "no results"
            out_dir = Path(tempfile.gettempdir()) / f"fundtrail_no_output_{secrets.token_hex(8)}"
        self.dir, self.demo, self.root = out_dir.resolve(), demo, project_root.resolve()
        self.force_fixtures = force_fixtures
        # case inputs + CA decisions: output/case_inputs (real); a seeded TEMP copy in demo (never frontend/demo)
        if inputs_dir is not None:
            self.inputs_dir = Path(inputs_dir).resolve()
        elif demo:
            self.inputs_dir = Path(tempfile.mkdtemp(prefix="fundtrail_demo_inputs_")).resolve() / "case_inputs"
            if (DEMO / "case_inputs").is_dir():
                shutil.copytree(DEMO / "case_inputs", self.inputs_dir)
        else:
            self.inputs_dir = self.dir / "case_inputs"
        self._case, self._case_sig, self._case_lock = None, None, threading.Lock()
        # where Stage 1 read the files (config paths.input_dir) and the doc_id -> relative path table
        self.input_dir = (input_dir or self.root / "samples").resolve()
        self.doc_index = (doc_index or self.dir / "doc_index.csv").resolve()

    def set_output(self, out: Path) -> None:
        """Switch to another (already validated) output folder; index, case inputs and decisions follow it."""
        out = out.resolve()
        if self.output_set and out == self.dir:
            return
        with self._case_lock:
            self.dir, self.inputs_dir, self.doc_index = out, out / "case_inputs", out / "doc_index.csv"
            self._case, self._case_sig, self.output_set = None, None, True

    def doc_ids(self) -> list[str]:
        ids = []
        if self.dir.is_dir():
            for p in self.dir.glob("doc_*.transactions.json"):
                d = p.name[: -len(".transactions.json")]
                if DOC_RE.match(d):
                    ids.append(d)
        return sorted(ids)

    def statement(self, doc_id: str):
        return _read_json(self.dir / f"{doc_id}.transactions.json")

    def stage1(self, doc_id: str):
        return _read_json(self.dir / f"{doc_id}.json")

    def audit(self, doc_id: str):
        p = self.dir / f"{doc_id}.audit.jsonl"
        out = []
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        out.append({"step": "unparsable_line", "decision": "skipped", "codes": ["bad_json"]})
        except OSError:
            return None
        return out

    def rule_hits(self):
        d = _read_json(self.dir / "rule_hits.json")
        if d is None:
            return {"hits": [], "present": False}
        if isinstance(d, list):
            d = {"hits": d}
        if not isinstance(d, dict):
            return {"hits": [], "present": False}
        d.setdefault("hits", [])
        d.setdefault("not_implemented", [])
        d.setdefault("transfer_links", [])
        d["present"] = True
        from stage2.export import rule_catalogue
        d["catalogue"] = rule_catalogue(self.root)       # plain titles + sources for every rule, also those with 0 hits
        return d

    def file_names(self) -> dict:
        """doc_id -> file BASENAME (no folder) from doc_index.csv; 'Statement N' where unknown (demo, missing index)."""
        found: dict = {}
        if not self.demo:
            try:
                with open(self.doc_index, newline="", encoding="utf-8") as fh:
                    for r in csv.DictReader(fh):
                        rel = (r.get("relative_path") or "").replace("\\", "/").rstrip("/")
                        if r.get("doc_id") and rel:
                            found[r["doc_id"]] = rel.rsplit("/", 1)[-1]
            except OSError:
                pass
        return {did: found.get(did) or f"Statement {i}" for i, did in enumerate(self.doc_ids(), 1)}

    def index_names(self, ids: set) -> dict:
        """doc_id -> basename for the given IDs, straight from doc_index.csv (works before results exist)."""
        out: dict = {}
        try:
            with open(self.doc_index, newline="", encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    rel = (r.get("relative_path") or "").replace("\\", "/").rstrip("/")
                    if r.get("doc_id") in ids and rel:
                        out[r["doc_id"]] = rel.rsplit("/", 1)[-1]
        except OSError:
            pass
        return out

    def file_name_of(self, doc_id: str) -> str:
        return self.file_names().get(doc_id) or "Statement"

    def summaries(self) -> list[dict]:
        rows = []
        names = self.file_names()
        for did in self.doc_ids():
            st = self.statement(did)
            if not isinstance(st, dict):
                continue
            rec = st.get("reconciliation") or {}
            acct = st.get("account") or {}
            tx = st.get("transactions") or []
            rows.append({"doc_id": did, "file_name": names.get(did), "verdict": st.get("verdict"), "account_key": acct.get("key"),
                         "account_masked": acct.get("number_masked"), "bank": acct.get("bank"),
                         "holder": acct.get("holder"), "period": st.get("period"), "n_transactions": len(tx),
                         "n_needs_review": sum(1 for t in tx if t.get("needs_review")),
                         "reconciliation_status": rec.get("status", "unchecked"),
                         "row_breaks": rec.get("row_breaks", 0)})
        return rows

    # ---- case analysis (stage2.analysis.Case, cached, reloaded when result/input files change) -----------------
    def _sig(self):
        parts = []
        for d, pat in ((self.dir, "doc_*.transactions.json"), (self.dir, "rule_hits.json"), (self.inputs_dir, "*.json")):
            if d.is_dir():
                for p in sorted(d.glob(pat)):
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    parts.append((str(p.name), st.st_mtime_ns, st.st_size))
        return tuple(parts)

    def analysis(self):
        if self.demo and self.force_fixtures:
            return FixtureCase()
        try:
            from stage2.analysis import Case
        except ImportError:
            if self.demo:
                return FixtureCase()
            raise BackendNotReady()
        with self._case_lock:
            sig = self._sig()
            if self._case is None or sig != self._case_sig:
                self._case = Case.load(self.dir, self.inputs_dir)
                self._case_sig = sig
            return self._case

    def uses_fixtures(self) -> bool:
        return isinstance(self.analysis(), FixtureCase)

    # ---- page images -------------------------------------------------------------------------------------
    def _source_path(self, doc_id: str) -> Path | None:
        """Source file for page images: relative_path from doc_index.csv under the configured input folder.
        The file is used only if its SHA-256 still gives this doc_id (so a renamed/changed file is never shown)."""
        import hashlib

        try:
            with open(self.doc_index, newline="", encoding="utf-8") as fh:
                rels = [r.get("relative_path") for r in csv.DictReader(fh) if r.get("doc_id") == doc_id]
        except OSError:
            return None
        for rel in filter(None, reversed(rels)):
            try:
                cand = (self.input_dir / rel).resolve()
            except (OSError, ValueError):
                continue
            if not (cand.is_file() and self.input_dir in cand.parents):
                continue
            h = hashlib.sha256(cand.read_bytes()).hexdigest()
            if doc_id == "doc_" + h[: len(doc_id) - 4]:
                return cand
        return None

    def page_info(self, doc_id: str, page: int) -> dict:
        s1 = self.stage1(doc_id) or {}
        kind = s1.get("kind") or ("pdf" if self.demo else None)
        px_dpi = None
        for pg in s1.get("pages") or []:
            if pg.get("page") == page:
                px_dpi = pg.get("px_dpi")
        return {"kind": kind, "render_dpi": RENDER_DPI, "px_dpi": px_dpi}

    def page_png(self, doc_id: str, page: int) -> bytes | None:
        import fitz
        if self.demo:
            return self._demo_png(doc_id, page)
        src = self._source_path(doc_id)
        if src is None:
            return None
        kind = (self.stage1(doc_id) or {}).get("kind")
        data = src.read_bytes()
        if data[:5] == b"%PDF-" or kind == "pdf":
            try:
                with fitz.open(stream=data, filetype="pdf") as pdf:
                    if page < 1 or page > pdf.page_count:
                        return None
                    return pdf[page - 1].get_pixmap(dpi=RENDER_DPI).tobytes("png")
            except Exception:
                return None
        if data[:8] == b"\x89PNG\r\n\x1a\n" and page == 1:
            return data
        try:  # other image types (jpeg, tiff...) -> PNG via fitz
            with fitz.open(stream=data) as img:
                if page < 1 or page > img.page_count:
                    return None
                return img[page - 1].get_pixmap().tobytes("png")
        except Exception:
            return None

    def _demo_png(self, doc_id: str, page: int) -> bytes | None:
        import fitz
        st = self.statement(doc_id)
        if st is None or page != 1:
            return None
        with fitz.open() as pdf:
            pg = pdf.new_page(width=595, height=842)
            pg.insert_text((40, 60), "SAMPLE BANK - DEMO STATEMENT (synthetic)", fontsize=12)
            pg.insert_text((40, 90), "Date / Narration / Debit / Credit / Balance", fontsize=8)
            for t in st.get("transactions", []):
                b = (t.get("source") or {}).get("bbox")
                if not b:
                    continue
                cr = t.get("direction") == "credit"
                line = f"{t.get('date_raw', '')}  {(t.get('narration') or '')[:44]}  " \
                       f"{'CR' if cr else 'DR'} {(t.get('amount_paise') or 0) / 100:.2f}  Bal {(t.get('balance_paise') or 0) / 100:.2f}"
                pg.insert_text((b[0] + 2, b[1] + 14), line, fontsize=7.5)
                pg.draw_rect(fitz.Rect(b), color=(0.8, 0.8, 0.8), width=0.3)
            return pg.get_pixmap(dpi=RENDER_DPI).tobytes("png")


class Handler(BaseHTTPRequestHandler):
    server_version = "StageUI"
    store: Store  # set on the class by make_server

    def log_message(self, *a):  # default logger prints the request path; ours logs codes only
        pass

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj).encode("utf-8"), MIME[".json"])

    def _err(self, code: int, name: str):
        self._json(code, {"error": name})

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urlsplit(self.path).path
        doc = None
        try:
            code = self._route(path)
        except Exception:
            code = 500
            self._err(500, "server_error")
        m = re.search(r"(doc_[0-9a-f]{16})", path)
        doc = m.group(1) if m else None
        _log("ui_request", doc=doc, http=code, api=int(path.startswith("/api/")))

    def _route(self, path: str) -> int:
        st = self.store
        if path in STATIC:
            f = FRONTEND / STATIC[path]
            if not f.is_file():
                self._err(404, "not_found")
                return 404
            self._send(200, f.read_bytes(), MIME[f.suffix])
            return 200
        if not path.startswith("/api/"):
            self._err(404, "not_found")
            return 404
        parts = path[len("/api/"):].split("/")
        name = parts[0]
        if name in ("graph", "trace", "entities", "sources", "risk", "timeline", "report", "search", "export"):
            return self._route_analysis(name, parts)
        if name == "labels" and len(parts) == 1:
            from stage2.labels import LABELS
            self._json(200, {"labels": LABELS})
            return 200
        if name == "process" and parts == ["process", "status"]:
            pr = getattr(self.server, "processor", None)
            stat = pr.status() if pr else {"state": "unavailable"}
            if pr and isinstance(stat, dict):       # readable names for the doc IDs that appear in the live status
                ids = set(re.findall(r"doc_[0-9a-f]{16}", json.dumps(stat)))
                if ids:
                    names = st.index_names(ids)
                    stat = {**stat, "files": names}
                stat["output_set"] = st.output_set      # yes/no only; the folder path is not sent to the browser
            self._json(200, stat)
            return 200
        if name == "docs" and len(parts) == 1:
            self._json(200, {"docs": st.summaries(), "demo": st.demo,
                             "redaction_default": bool(getattr(self.server, "redaction_default", False))})
            return 200
        if name == "rule_hits" and len(parts) == 1:
            self._json(200, st.rule_hits())
            return 200
        if name in ("doc", "audit", "page", "pageinfo") and len(parts) >= 2:
            if not DOC_RE.match(parts[1]):
                self._err(400, "bad_doc_id")
                return 400
            did = parts[1]
            if name in ("doc", "audit") and len(parts) == 2:
                data = st.statement(did) if name == "doc" else st.audit(did)
                if data is None:
                    self._err(404, "not_found")
                    return 404
                if name == "doc" and isinstance(data, dict):
                    data = {**data, "file_name": st.file_name_of(did)}
                self._json(200, data if name == "doc" else {"lines": data})
                return 200
            if name in ("page", "pageinfo") and len(parts) == 3:
                raw = parts[2][:-4] if name == "page" and parts[2].endswith(".png") else parts[2]
                if not PAGE_RE.match(raw) or int(raw) < 1:
                    self._err(400, "bad_page")
                    return 400
                pg = int(raw)
                if st.statement(did) is None:
                    self._err(404, "not_found")
                    return 404
                if name == "pageinfo":
                    self._json(200, st.page_info(did, pg))
                    return 200
                png = st.page_png(did, pg)
                if png is None:
                    self._err(404, "page_unavailable")
                    return 404
                self._send(200, png, MIME[".png"])
                return 200
        self._err(404, "not_found")
        return 404


def _qs(self_path: str) -> dict:
    return {k: v[-1] for k, v in parse_qs(urlsplit(self_path).query, keep_blank_values=True).items()}


def _route_analysis(self, name: str, parts: list[str]) -> int:
    st = self.store
    try:
        case = st.analysis()
    except BackendNotReady:
        self._err(503, "backend_not_ready")
        return 503
    try:
        if name in ("graph", "entities", "sources", "risk") and len(parts) == 1:
            self._json(200, getattr(case, name)())
            return 200
        if name == "trace" and len(parts) == 1:
            q = _qs(self.path)
            txn, direction = q.get("txn_id", ""), q.get("direction", "forward")
            depth_s = q.get("depth", "4")
            if not TXN_RE.match(txn) or direction not in ("forward", "backward") or not re.fullmatch(r"[0-9]", depth_s) \
                    or not 1 <= int(depth_s) <= 6:
                self._err(400, "bad_trace_args")
                return 400
            out = case.trace(txn, int(depth_s), direction)
            if out.get("error") == "unknown_txn":
                self._err(404, "not_found")
                return 404
            self._json(200, out)
            return 200
        if name == "timeline" and len(parts) == 2:
            if not ACCT_RE.match(parts[1]):
                self._err(400, "bad_account_key")
                return 400
            out = case.timeline(parts[1])
            if not out.get("days") and parts[1] not in getattr(case, "by_account", {parts[1]: 1}):
                self._err(404, "not_found")
                return 404
            self._json(200, out)
            return 200
        if name in ("search", "export") and not isinstance(case, FixtureCase):
            return _route_export_search(self, case, name, parts)
        if name in ("search", "export"):
            self._err(503, "backend_not_ready")
            return 503
        if name == "report" and len(parts) == 2 and parts[1].endswith(".pdf"):
            key = parts[1][:-4]
            if key != "case" and not ACCT_RE.match(key):
                self._err(400, "bad_account_key")
                return 400
            red = _qs(self.path).get("redact", "0")
            if red not in ("0", "1"):
                self._err(400, "bad_redact")
                return 400
            redact = red == "1"
            if isinstance(case, FixtureCase):
                self._err(503, "backend_not_ready")
                return 503
            try:
                from stage2 import case_report
            except ImportError:
                self._err(503, "backend_not_ready")
                return 503
            if key != "case" and key not in case.by_account:
                self._err(404, "not_found")
                return 404
            fn = st.file_names()
            pdf = case_report.case_pdf(case, redact=redact, file_names=fn) if key == "case" \
                else case_report.account_pdf(case, key, redact=redact, file_names=fn)
            base = "case_summary" if key == "case" else "account_summary_" + key
            self._send(200, pdf, "application/pdf",
                       {"Content-Disposition": f'attachment; filename="{base}{"_redacted" if redact else ""}.pdf"'})
            return 200
    except NotFound:
        self._err(404, "not_found")
        return 404
    self._err(404, "not_found")
    return 404


EXPORTS = {"transactions": "transactions_table", "flags": "flags_table", "trail": "trail_table"}
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _route_export_search(self, case, name: str, parts: list[str]) -> int:
    """GET /api/search?q=&limit=  and  GET /api/export/<transactions|flags|trail>.<xlsx|csv>[?account=&from=&to=&txn=&redact=]"""
    from stage2 import export
    if not self.store.output_set:
        self._err(409, "output_not_chosen")
        return 409
    q = _qs(self.path)
    fn = self.store.file_names()
    try:
        if name == "search":
            if len(parts) != 1:
                self._err(404, "not_found")
                return 404
            out = export.search(case, q.get("q", ""), q.get("limit", export.DEFAULT_LIMIT), fn)
            _log("ui_search", status="done", hits=out["total"])
            self._json(200, out)
            return 200
        m = re.fullmatch(r"(transactions|flags|trail)\.(xlsx|csv)", parts[1]) if len(parts) == 2 else None
        if not m:
            self._err(404, "not_found")
            return 404
        kind, ext = m.groups()
        if q.get("redact", "0") not in ("0", "1"):
            raise export.BadParam("bad_redact")
        redact = q.get("redact", "0") == "1"
        if kind == "transactions":
            acct = q.get("account")
            if acct is not None and not ACCT_RE.match(acct):
                raise export.BadParam("bad_account_key")
            head, rows, meta = export.transactions_table(case, fn, acct, q.get("from") or None, q.get("to") or None, redact)
        elif kind == "flags":
            head, rows, meta = export.flags_table(case, fn, redact)
        else:
            txn, direction, depth = q.get("txn", ""), q.get("direction", "forward"), q.get("depth", "4")
            if not TXN_RE.match(txn) or not re.fullmatch(r"[0-9]", depth):
                raise export.BadParam("bad_txn")
            head, rows, meta = export.trail_table(case, txn, fn, int(depth), direction, redact)
        body = export.to_xlsx(head, rows, meta, kind.capitalize()) if ext == "xlsx" else export.to_csv(head, rows, meta)
        _log("ui_export", status="done", reasons=[kind, ext] + (["redacted"] if redact else []), rows=len(rows))
        self._send(200, body, XLSX_MIME if ext == "xlsx" else "text/csv; charset=utf-8",
                   {"Content-Disposition": f'attachment; filename="fundtrail_{kind}{"_redacted" if redact else ""}.{ext}"'})
        return 200
    except export.BadParam as e:
        self._err(400, str(e))
        return 400


def _do_POST(self):
    code, kind = 500, "none"
    try:
        code, kind = self._post()
    except BackendNotReady:
        code = 503
        self._err(503, "backend_not_ready")
    except Exception:
        code = 500
        self._err(500, "server_error")
    _log("ui_post", http=code, reasons=[kind] if kind != "none" else None)


def _post(self):
    path = urlsplit(self.path).path
    port = self.server.server_address[1]
    host_ok = f"{LOOPBACK}:{port}"
    if self.headers.get(CSRF_HEADER) != CSRF_VALUE:
        self._err(403, "missing_csrf_header")
        return 403, "csrf"
    if self.headers.get("Host") != host_ok:
        self._err(403, "bad_host")
        return 403, "host"
    origin = self.headers.get("Origin")
    if origin is not None and origin != "http://" + host_ok:
        self._err(403, "bad_origin")
        return 403, "origin"
    parts = path.split("/")
    if parts == ["", "api", "output"] or len(parts) >= 3 and parts[:3] == ["", "api", "process"] or len(parts) >= 3 and parts[:3] == ["", "api", "upload"]:
        return _post_process(self, parts)
    if len(parts) == 4 and parts[:2] == ["", "api"] and parts[2] == "inputs":
        mode, arg, limit, ctype = "inputs", parts[3], MAX_CSV, "text/csv"
    elif len(parts) == 4 and parts[:2] == ["", "api"] and parts[2] == "decision" and parts[3] in ("merge", "flag"):
        mode, arg, limit, ctype = "decision", parts[3], MAX_JSON, "application/json"
    else:
        self._err(404, "not_found")
        return 404, "route"
    try:
        from stage2 import case_inputs as ci  # backend module, imported lazily
    except ImportError:
        raise BackendNotReady()
    if not self.store.output_set:
        self._err(409, "output_required")
        return 409, "output"
    if mode == "inputs" and arg not in ci.KINDS:
        self._err(404, "unknown_kind")
        return 404, "kind"
    try:
        n = int(self.headers.get("Content-Length", ""))
    except ValueError:
        self._err(400, "bad_content_length")
        return 400, "length"
    if n < 0:
        self._err(400, "bad_content_length")
        return 400, "length"
    if n > limit:
        self._err(413, "too_large")
        return 413, "size"
    if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != ctype:
        self._err(400, "bad_content_type")
        return 400, "ctype"
    body = self.rfile.read(n)
    if len(body) != n:
        self._err(400, "short_body")
        return 400, "length"
    inputs_dir = self.store.inputs_dir
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        self._err(400, "bad_encoding")
        return 400, "encoding"
    if mode == "inputs":
        res = ci.save_input(arg, text, inputs_dir)
        self._json(200 if res.get("ok") else 400, res)
        return (200 if res.get("ok") else 400), arg
    try:
        payload = json.loads(text)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        self._err(400, "bad_json")
        return 400, "json"
    if arg == "merge":
        keys = payload.get("keys")
        ok = bool(PROPOSAL_RE.match(str(payload.get("proposal_id", "")))) and isinstance(keys, list) and len(keys) == 2 \
            and all(CP_RE.match(str(k)) for k in keys) and payload.get("decision") in ("accepted", "rejected", "proposed")
    else:
        ok = bool(HIT_RE.match(str(payload.get("hit_id", "")))) and payload.get("status") in (
            "open", "explained", "follow_up", "not_relevant")
    if not ok:
        self._err(400, "bad_decision")
        return 400, "decision"
    res = ci.save_decision(arg, payload, inputs_dir)
    self._json(200 if res.get("ok") else 400, res)
    return (200 if res.get("ok") else 400), arg


def _post_process(self, parts: list[str]):
    pr = getattr(self.server, "processor", None)
    if self.store.demo or pr is None:
        self._err(403, "demo_mode")
        return 403, "demo"
    try:
        n = int(self.headers.get("Content-Length", "0"))
    except ValueError:
        self._err(400, "bad_content_length")
        return 400, "length"
    if parts in (["", "api", "upload", "new"], ["", "api", "output"]):
        kind = "upload_new" if parts[2] == "upload" else "output"
        if n < 0 or n > MAX_JSON:
            self._err(400, "bad_request")
            return 400, kind
        try:
            payload = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            self._err(400, "bad_json")
            return 400, "json"
        res = pr.choose_output(payload.get("output"), must_exist=kind == "output")
        if res["ok"] and kind == "upload_new":
            res = {"ok": True, "batch": pr.new_batch()}
        elif res["ok"]:
            res = {"ok": True, "statements": len(self.store.doc_ids())}
        code = 200 if res["ok"] else 409 if res["error"] == "already_running" else 400
        self._json(code, res)
        return code, kind
    if len(parts) == 4 and parts[2] == "upload":
        limit = int(self.server.max_upload_mb * 1024 * 1024)
        if n < 1 or n > limit:
            self._err(413, "too_large")
            return 413, "size"
        body = self.rfile.read(n)
        ext = (self.headers.get("X-File-Ext") or "").lower().strip(".")
        res = pr.save_upload(parts[3], ext, body)
        self._json(200 if res["ok"] else 400, res)
        return (200 if res["ok"] else 400), "upload"
    if parts == ["", "api", "process"]:
        if n > MAX_JSON or (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
            self._err(400, "bad_request")
            return 400, "process"
        try:
            payload = json.loads(self.rfile.read(n).decode("utf-8"))
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            self._err(400, "bad_json")
            return 400, "json"
        if payload.get("batch"):
            b = str(payload["batch"])
            folder = pr.upload_root / b
            if not BATCH_RE.match(b) or not folder.is_dir() or not any(folder.iterdir()):
                self._json(400, {"ok": False, "error": "no_uploaded_files"})
                return 400, "process"
        else:
            raw = str(payload.get("path") or "").strip().strip('"')
            folder = Path(raw) if raw else None
            if folder is None or not folder.is_absolute() or not folder.is_dir():
                self._json(400, {"ok": False, "error": "folder_not_found"})
                return 400, "process"
        res = pr.choose_output(payload.get("output"), folder)
        if res["ok"]:
            res = pr.start(folder, bool(payload.get("archive_previous")))
        code = 200 if res["ok"] else 409 if res["error"] == "already_running" else 400
        self._json(code, res)
        return code, "process"
    self._err(404, "not_found")
    return 404, "route"


Handler._route_analysis = _route_analysis
Handler._post = _post
Handler.do_POST = _do_POST


UPLOAD_EXT = {"pdf", "xlsx", "xlsm", "xls", "csv", "tsv", "png", "jpg", "jpeg", "tif", "tiff"}
BATCH_RE = re.compile(r"^u_[0-9]{8}_[0-9]{6}_[0-9a-f]{6}$")
RESULT_GLOBS = ("doc_*.json", "doc_*.audit.jsonl", "rule_hits.json", "rules_audit.jsonl", "stage2_summary.csv",
                "stage1_metrics.csv")


class Processor:
    """One background job at a time: Stage 1 then Stage 2 as child processes (same guarded runners as the CLI).
    Progress lines are the runners' own stdout (doc IDs and counts only); log-format lines are dropped."""

    def __init__(self, store: "Store", config_path: Path, upload_root: Path | None):
        self.store, self.config_path = store, Path(config_path)
        self._upload_root = Path(upload_root) if upload_root else None
        self.lock = threading.Lock()
        self.state = {"state": "idle", "step": None, "lines": [], "started": None, "finished": None,
                      "docs": 0, "error": None, "live": {}, "totals": {}}

    def status(self) -> dict:
        with self.lock:
            return {**self.state, "lines": list(self.state["lines"][-300:]), "live": dict(self.state["live"]),
                    "live2": dict(self.state.get("live2") or {}),
                    "totals": dict(self.state["totals"]), "now": time.time()}

    @property
    def upload_root(self) -> Path:
        return self._upload_root or self.store.dir / "uploads"

    def choose_output(self, raw, folder: Path | None = None, must_exist: bool = False) -> dict:
        """Use the output folder typed by the user; empty = keep the current one (error if none was chosen yet)."""
        from stage1.locations import LocationError, check_output_dir

        with self.lock:
            if self.state["state"] == "running":
                return {"ok": False, "error": "already_running"}
            raw = str(raw or "").strip() or (str(self.store.dir) if self.store.output_set else "")
            try:
                out = check_output_dir(raw, folder, must_exist=must_exist, absolute_only=True)
            except LocationError as e:
                return {"ok": False, "error": e.code}
            self.store.set_output(out)
        return {"ok": True}

    def new_batch(self) -> str:
        b = f"u_{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}"
        (self.upload_root / b).mkdir(parents=True, exist_ok=False)
        return b

    def save_upload(self, batch: str, ext: str, data: bytes) -> dict:
        d = self.upload_root / batch
        if not BATCH_RE.match(batch) or not d.is_dir():
            return {"ok": False, "error": "unknown_batch"}
        if ext not in UPLOAD_EXT:
            return {"ok": False, "error": "unsupported_extension"}
        n = len(list(d.iterdir())) + 1
        (d / f"file_{n:04d}.{ext}").write_bytes(data)   # neutral name: original names can hold customer names
        return {"ok": True, "files": n}

    def start(self, folder: Path, archive: bool) -> dict:
        with self.lock:
            if self.state["state"] == "running":
                return {"ok": False, "error": "already_running"}
            self.state = {"state": "running", "step": "starting", "lines": [], "started": time.time(),
                          "finished": None, "docs": 0, "error": None, "live": {"stage": "start", "step": "starting"},
                          "live2": {},
                          "totals": {"device": None, "files": 0, "pages_done": 0, "transactions": 0, "recon_ok": 0, "recon_break": 0,
                                     "statements": 0}}
        threading.Thread(target=self._run, args=(folder, archive), daemon=True).start()
        return {"ok": True}

    def _line(self, text: str) -> None:
        with self.lock:
            el = int(time.time() - (self.state["started"] or time.time()))
            self.state["lines"].append(f"[{el // 60:02d}:{el % 60:02d}] {text}")

    def _event(self, ev: dict) -> None:
        """@@PROGRESS event from a runner -> live status + a readable activity line (IDs/counts only)."""
        st, step = ev.get("stage"), ev.get("step")
        di, dn, did = ev.get("doc_i"), ev.get("doc_n"), ev.get("doc") or ""
        line = None
        with self.lock:
            key = "live2" if st == "stage2" else "live"
            live, tot = dict(self.state.get(key) or {}), self.state["totals"]
            live.update({k: v for k, v in ev.items() if k != "t"})
            live["updated"] = time.time()
            if step in ("found_files", "found_documents"):
                live.update(page_i=None, page_n=None)
            if step == "reading_file":
                live.update(doc=None, page_i=None, page_n=None)
            if st == "stage1" and dn:
                frac_pages = (ev.get("page_i", 0) or 0) / (ev.get("page_n") or 1) if step == "page" else 0
                done = (di or 1) - 1 + (1 if step == "file_done" else frac_pages)
                live["fraction"] = max(0.0, min(1.0, done / dn))
            if st == "stage2":
                n_files = tot.get("files") or dn or 0
                done2 = tot["statements"] + tot.get("skipped", 0) + (1 if step in ("extracted", "skipped") else 0)
                live["fraction"] = max(0.0, min(1.0, done2 / n_files)) if n_files else 0.0
            if step == "found_files":
                tot["files"] = dn or 0
            if step == "device":
                tot["device"] = ev.get("used")
                tot["device_reason"] = ev.get("reason")
            if step == "page":
                tot["pages_done"] += 1
            if step == "skipped":
                tot["skipped"] = tot.get("skipped", 0) + 1
            if step == "extracted":
                self.store._case, self.store._case_sig = None, None
                tot["statements"] += 1
                tot["transactions"] += ev.get("transactions") or 0
                tot["recon_ok" if ev.get("recon") == "ok" else "recon_break"] += 1
            self.state[key] = live
        if step == "device":
            line = ("OCR runs on the GPU (NVIDIA, gpu " + str(ev.get("gpu_id")) + ")") if ev.get("used") == "gpu" else \
                ("OCR runs on the CPU" + (" - GPU not usable: " + str(ev.get("reason")) if ev.get("reason") else ""))
        elif step == "found_files":
            line = f"found {dn} files in the folder"
        elif step == "reading_file":
            line = f"file {di}/{dn}: opening and checking (type, pages, text layer)"
        elif step == "file_read":
            line = f"file {di}/{dn}: {did} - {ev.get('kind')}, {ev.get('page_n')} pages"
        elif step == "page" and (ev.get("page_i") in (1, ev.get("page_n")) or (ev.get("page_i") or 0) % 5 == 0):
            line = f"file {di}/{dn}: {did} page {ev.get('page_i')}/{ev.get('page_n')} " + \
                   ("OCR (scan, slower)" if ev.get("action") == "ocr" else "text layer + tables")
        elif step == "file_done":
            line = f"file {di}/{dn}: {did} done ({ev.get('status')})"
        elif step == "found_documents":
            line = f"{dn} documents to turn into transactions"
        elif step == "following":
            line = "Stage 2 ready: will start on each document as soon as Stage 1 has read it"
        elif step == "skipped":
            line = f"{did}: no transaction table ({ev.get('reason')})"
        elif step == "extracting":
            line = f"statement {di}" + (f"/{dn}" if dn else "") + f": {did} - reading rows, reconciling balances"
        elif step == "extracted":
            line = f"statement {di}" + (f"/{dn}" if dn else "") + f": {did} - {ev.get('transactions')} transactions, reconciliation " \
                   f"{ev.get('recon')} ({ev.get('row_breaks')} row breaks)"
        elif step == "rules":
            line = f"running rule checks on {ev.get('accounts')} accounts / {ev.get('transactions')} transactions"
        elif step == "rules_done":
            line = f"rule checks done: {ev.get('hits')} flags for CA review"
        if line:
            self._line(line)

    def _archive_old(self) -> int:
        out = self.store.dir
        files = [f for g in RESULT_GLOBS for f in out.glob(g) if f.is_file() and f.name != "doc_index.csv"]
        if not files:
            return 0
        dest = out / "archive" / time.strftime("%Y%m%d_%H%M%S")
        dest.mkdir(parents=True, exist_ok=True)
        for f in files:
            shutil.move(str(f), str(dest / f.name))
        return len(files)

    def _spawn(self, args: list[str], python: str | None = None, stdin: bool = False) -> subprocess.Popen:
        env = dict(__import__("os").environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        return subprocess.Popen([python or sys.executable, *args], cwd=str(ROOT), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                                text=True, encoding="utf-8", errors="replace", env=env,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def _pump(self, p: subprocess.Popen, on_event=None) -> None:
        """Read a runner's stdout: @@PROGRESS events -> live status; other lines -> activity (IDs/counts only)."""
        for raw in p.stdout:
            t = raw.rstrip()
            if t.startswith("@@PROGRESS "):
                try:
                    ev = json.loads(t[len("@@PROGRESS "):])
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    self._event(ev)
                    if on_event:
                        on_event(ev)
                continue
            if t and " step=" not in t and "Warning" not in t and not t.startswith(" ") \
                    and not t.startswith(("metrics:", "doc_")):
                self._line(t[:300])

    def _run(self, folder: Path, archive: bool) -> None:
        """Pipeline: Stage 2 runs in parallel and starts on each document the moment Stage 1 has read it;
        rule checks (they need every account) run once Stage 1 is done."""
        err = None
        try:
            if archive:
                n = self._archive_old()
                self._line(f"earlier results moved to the archive folder ({n} files, nothing deleted)")
            out = str(self.store.dir)
            cfg = str(self.config_path)
            from stage1.runner_python import stage1_python

            py, which = stage1_python()
            self._line("OCR environment: " + ("GPU venv (.venv-gpu)" if which == "venv-gpu" else
                                              "standard venv (no .venv-gpu found: GPU build of Paddle not installed)"))
            self._line("--- Stage 1 (reading) and Stage 2 (transactions) run in parallel ---")
            with self.lock:
                self.state["step"] = "pipeline"
                self.state["live"] = {"stage": "stage1", "step": "starting", "fraction": 0.0, "updated": time.time()}
                self.state["live2"] = {"stage": "stage2", "step": "waiting", "updated": time.time()}
            s2 = self._spawn([str(ROOT / "tools" / "run_stage2.py"), "--config", cfg, "--output-dir", out, "--follow"],
                             stdin=True)
            t2 = threading.Thread(target=self._pump, args=(s2,), daemon=True)
            t2.start()
            s2_lock = threading.Lock()

            def feed(ev: dict) -> None:            # Stage 1 finished a document -> hand it to Stage 2 now
                if ev.get("step") == "file_done" and ev.get("doc"):
                    with s2_lock:
                        try:
                            s2.stdin.write(ev["doc"] + "\n")
                            s2.stdin.flush()
                        except OSError:
                            pass

            s1 = self._spawn([str(ROOT / "tools" / "run_stage1.py"), "--input", str(folder), "--config", cfg,
                              "--output-dir", out], python=py)
            self._pump(s1, on_event=feed)
            rc1 = s1.wait()
            with s2_lock:
                try:
                    s2.stdin.write("END\n")
                    s2.stdin.close()
                except OSError:
                    pass
            if rc1 != 0:
                err = "stage1_failed"
            self._line("--- Stage 1 finished; Stage 2 completing and running rule checks ---")
            rc2 = s2.wait()
            t2.join(timeout=30)
            if rc2 != 0 and not err:
                err = "stage2_failed"
        except Exception:
            err = "server_error"
        self.store.input_dir = folder.resolve()
        self.store._case, self.store._case_sig = None, None
        with self.lock:
            self.state.update(state="failed" if err else "done", step=None, finished=time.time(), error=err,
                              docs=len(self.store.doc_ids()))
            self.state["live"] = {"stage": "finished", "step": "failed" if err else "done", "fraction": 1.0}
            self.state["live2"] = {}
        _log("ui_process", status="failed" if err else "done", reasons=[err] if err else None)


def _abs(p) -> Path:
    p = Path(p)
    return p if p.is_absolute() else ROOT / p


def make_server(host: str, port: int, out_dir: Path | None, demo: bool = False, input_dir: Path | None = None,
                doc_index: Path | None = None, inputs_dir: Path | None = None,
                force_fixtures: bool = False, config_path: Path | None = None, upload_root: Path | None = None,
                max_upload_mb: float = 50, redaction_default: bool = False) -> ThreadingHTTPServer:
    if host != LOOPBACK:
        raise ValueError("refused: server binds 127.0.0.1 only")
    handler = type("BoundHandler", (Handler,), {"store": Store(out_dir, demo, input_dir=input_dir, doc_index=doc_index,
                                                                inputs_dir=inputs_dir, force_fixtures=force_fixtures)})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    srv.max_upload_mb = max_upload_mb
    srv.redaction_default = redaction_default
    srv.processor = None if demo else Processor(handler.store, config_path or ROOT / "config.yaml",
                                                upload_root)
    return srv


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--demo", action="store_true", help="serve synthetic fixtures from frontend/demo/")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default=LOOPBACK, help="must be 127.0.0.1 (anything else is refused)")
    ap.add_argument("--output-dir", "--output", default=None,
                    help="results folder; default config paths.output_dir, else the Load page asks for it")
    ap.add_argument("--inputs-dir", default=None, help="case inputs + decisions (default <output-dir>/case_inputs)")
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    ap.add_argument("--source-dir", default=None,
                    help="folder the statements were read from (page images); set by the Load page otherwise")
    a = ap.parse_args(argv)
    from stage1 import netguard
    netguard.install(ROOT / "logs" / "network_guard_ui.log")
    from stage1.logging_setup import setup_logging
    setup_logging(log_dir=ROOT / "logs")
    try:
        from stage1.config import load_config
        from stage1.locations import check_output_dir

        cfg = load_config(a.config)
        inp = a.source_dir or cfg["paths"].get("input_dir")
        up = cfg["paths"].get("uploads_dir")
        out = DEMO if a.demo else None
        if not a.demo and (a.output_dir or cfg["paths"].get("output_dir")):
            out = check_output_dir(a.output_dir or cfg["paths"]["output_dir"], base=None if a.output_dir else ROOT)
        srv = make_server(a.host, a.port, out, a.demo,
                          input_dir=_abs(inp) if inp else None,
                          inputs_dir=Path(a.inputs_dir) if a.inputs_dir else None,
                          config_path=Path(a.config).resolve(),
                          upload_root=_abs(up) if up else None,
                          max_upload_mb=float(cfg["input"].get("max_file_mb", 50)),
                          redaction_default=bool((cfg.get("ui") or {}).get("redaction_default", False)))
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    _log("ui_serve", status="start", port=a.port, demo=a.demo)
    print(f"UI on http://127.0.0.1:{a.port}/  ({'demo fixtures' if a.demo else 'results folder set' if out else 'choose the folders on the Load page'})  Ctrl+C to stop")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
