"use strict";
// Offline single-page UI. All document text is inserted with textContent only.
const $view = document.getElementById("view");
const $panel = document.getElementById("panel");
const state = { docs: null, demo: false, cache: {}, filters: {}, rules: null, redact: null };

// ------------------------------------------------------------------ helpers
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "text") el.textContent = v;
    else if (k.startsWith("on") && typeof v === "function") el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.appendChild(typeof kid === "string" || typeof kid === "number" ? document.createTextNode(String(kid)) : kid);
  }
  return el;
}
function clear(el) { while (el.firstChild) el.removeChild(el.firstChild); }
const RUPEE = "\u20b9", DASH = "\u2014", MINUS = "\u2212";

// Money: integer paise only; BigInt for formatting and sums (no floats).
function inr(p, plain) {
  if (p === null || p === undefined) return DASH;
  let b = BigInt(p); const neg = b < 0n; if (neg) b = -b;
  let s = (b / 100n).toString();
  if (s.length > 3) s = s.slice(0, -3).replace(/\B(?=(\d{2})+(?!\d))/g, ",") + "," + s.slice(-3);
  return (neg ? "-" : "") + (plain ? "" : RUPEE) + s + "." + (b % 100n).toString().padStart(2, "0");
}
function parseRupees(str) {
  str = (str || "").trim().replace(/,/g, "");
  if (!/^\d+(\.\d{0,2})?$/.test(str)) return null;
  const [r, f = ""] = str.split(".");
  return Number(BigInt(r) * 100n + BigInt((f + "00").slice(0, 2)));
}
const sumPaise = (arr) => arr.reduce((a, x) => a + BigInt(x || 0), 0n);

// ------------------------------------------------------------------ on-screen redaction (display only; data on disk unchanged)
// Same real value -> same pseudonym for the whole browser tab, so links between parties stay readable.
const RED = { party: new Map(), acct: new Map(), vpa: new Map(), file: new Map() };
const KEEP_LABEL = /^(cash|unknown|other\b|atm|charges|interest|bank charges)/i;
function pseudo(map, prefix, v, pad) {
  const k = String(v).trim().toUpperCase();
  if (!map.has(k)) map.set(k, prefix + String(map.size + 1).padStart(pad, "0"));
  return map.get(k);
}
const rParty = (v) => pseudo(RED.party, "Party ", v, 3);
const rAcct = (v) => pseudo(RED.acct, "Account ", v, 2);
const rFile = (v) => pseudo(RED.file, "Statement ", v, 2);
const rVpa = (v) => pseudo(RED.vpa, "vpa", v, 3) + "@hidden";
const looksAcct = (v) => /^[X*x•]{2,}\s?\d{2,}$/.test(String(v).trim()) || /^\d{6,}$/.test(String(v).trim());
const PARTY_KEYS = new Set(["holder", "name", "names", "counterparty", "entity_a", "entity_b", "related_note",
  "name_or_vpa_or_account", "note"]);
const ACCT_KEYS = new Set(["masked", "number_masked", "account_masked", "account_key_or_masked"]);
function redactValue(key, v) {
  if (typeof v !== "string" || !v) return v;
  if (/^(doc|acct|cp|ent|h|mp|unk)_[0-9a-z_]+$/.test(v)) return v;        // internal keys stay
  if (key === "file_name") return rFile(v);                                  // file names can hold customer names
  if (key === "narration") return "[narration hidden]";
  if (key === "ref" || key === "cheque_no") return "\u2022\u2022\u2022\u2022";
  if (key === "ifsc" || key === "ifscs") return "IFSC hidden";
  if (key === "vpa" || key === "vpas") return rVpa(v);
  if (ACCT_KEYS.has(key)) return rAcct(v);
  if (key === "label") return KEEP_LABEL.test(v) ? v : looksAcct(v) ? rAcct(v) : rParty(v);
  if (PARTY_KEYS.has(key)) return looksAcct(v) ? rAcct(v) : v.includes("@") ? rVpa(v) : rParty(v);
  return v;
}
function redactDeep(o, key) {
  if (Array.isArray(o)) return o.map((x) => redactDeep(x, key));
  if (o && typeof o === "object") { const out = {}; for (const [k, v] of Object.entries(o)) out[k] = redactDeep(v, k); return out; }
  return redactValue(key, o);
}
function setRedact(on) {
  state.redact = !!on;
  try { sessionStorage.setItem("fundtrail_redact", on ? "1" : "0"); } catch (e) { /* storage off */ }
  document.body.classList.toggle("redacted", state.redact);
  const t = document.getElementById("redactToggle"); if (t) t.checked = state.redact;
}
document.getElementById("redactToggle").addEventListener("change", (e) => { setRedact(e.target.checked); state.docs = null; state.rules = null; if (typeof mapState !== "undefined") mapState.posSig = ""; route(); });

async function api(path) {
  const raw = await apiRaw(path);
  return state.redact ? redactDeep(raw) : raw;
}
async function apiRaw(path) {
  if (state.cache[path]) return state.cache[path];
  const r = await fetch(path);
  if (!r.ok) {
    let code = ""; try { code = (await r.json()).error || ""; } catch (e) { /* not JSON */ }
    const err = new Error(code === "backend_not_ready" ? "The analysis backend is not available yet (backend_not_ready)." : path.split("?")[0] + " -> " + r.status + (code ? " " + code : ""));
    err.status = r.status; throw err;
  }
  const j = await r.json();
  state.cache[path] = j;
  return j;
}
// POST (CSRF header required by the server). body: string (text/csv) or object (JSON). Returns the parsed JSON reply,
// also for 400 replies (they carry {ok:false, errors}).
async function apiPost(path, body, ctype) {
  const r = await fetch(path, { method: "POST", headers: { "Content-Type": ctype, "X-Requested-With": "fundtrail" },
    body: typeof body === "string" ? body : JSON.stringify(body) });
  let j = null; try { j = await r.json(); } catch (e) { /* ignore */ }
  if (!j) throw new Error("HTTP " + r.status);
  if (!r.ok && j.ok === undefined) throw new Error(j.error || "HTTP " + r.status);
  return j;
}
// Case inputs or decisions changed: drop cached analysis answers so the pages re-read them.
function invalidate() { for (const k of Object.keys(state.cache)) if (/^\/api\/(graph|trace|entities|sources|risk|timeline|search)/.test(k)) delete state.cache[k]; mapState.posSig = ""; }
function badgeRecon(s) {
  const cls = s === "ok" ? "b-ok" : s === "break" ? "b-break" : "b-unchecked";
  return h("span", { class: "badge " + cls, text: s === "ok" ? "reconciled" : s === "break" ? "BREAK" : "unchecked" });
}
const docOfTxn = (tid) => tid.split(":")[0];

// ------------------------------------------------------------------ human labels
// IDs (doc_..., acct_..., cp_..., h_..., mp_..., txn ids) stay in URLs, API calls and data; the user only READS these labels.
// All labels are built from api() data, so they follow the redaction switch (names, file names).
const LBL = { docs: new Map(), accts: new Map(), nodes: new Map(), ents: new Map(), unnamed: new Map(), hits: new Map(), hitTitle: new Map(), props: new Map() };
function regDocs(docs) {
  LBL.docs.clear(); LBL.accts.clear();
  (docs || []).forEach((d, i) => {
    LBL.docs.set(d.doc_id, d);
    if (d.account_key && !LBL.accts.has(d.account_key)) LBL.accts.set(d.account_key, { holder: d.holder, bank: d.bank, masked: d.account_masked });
  });
}
const docFile = (id) => (LBL.docs.get(id) || {}).file_name || "Statement";
function docSub(d) { return [d.holder, d.bank, d.period && d.period.from ? d.period.from + " \u2013 " + d.period.to : null].filter(Boolean).join(" \u00b7 "); }
function docSubOf(id) { const d = LBL.docs.get(id); return d ? docSub(d) : ""; }
function acctLabel(key, short) {
  if (!key) return DASH;
  const a = LBL.accts.get(key) || LBL.nodes.get(key);
  if (!a) return /^acct_/.test(key) ? "Unknown account" : partyLabel(key);
  const who = a.holder || (a.masked ? "Account" : "Unknown account");
  if (short) return a.masked ? `${who} \u00b7 ${a.masked}` : who;
  const inner = [a.bank, a.masked].filter(Boolean).join(", ");
  return inner ? `${who} (${inner})` : who;
}
function partyLabel(key) {
  if (!key) return DASH;
  if (/^acct_/.test(key)) return acctLabel(key, true);
  if (key === "unk_cash") return "Cash";
  if (/^unk_/.test(key)) return "Unknown party";
  if (key.startsWith("declared:")) return key.slice(9);
  if (LBL.ents.has(key)) return LBL.ents.get(key);
  if (/^(cp|ent)_/.test(key)) { if (!LBL.unnamed.has(key)) LBL.unnamed.set(key, LBL.unnamed.size + 1); return "Unnamed party " + LBL.unnamed.get(key); }
  return key;
}
function regEntities(E) {
  for (const e of E.entities || []) {
    const nm = (e.names || [])[0] || (e.vpas || [])[0];
    if (nm) for (const k of [e.id, ...(e.keys || [])]) LBL.ents.set(k, nm);
  }
  LBL.props.clear(); (E.proposals || []).forEach((p, i) => LBL.props.set(p.id, i + 1));
}
function regGraph(G) {
  for (const n of G.nodes || []) { if (n.case_account) { if (!LBL.accts.has(n.id)) LBL.nodes.set(n.id, { masked: n.masked || n.label }); } else if (n.label && !LBL.ents.has(n.id)) LBL.ents.set(n.id, n.label); }
}
function regHits(list) {
  (list || []).forEach((x) => { if (!LBL.hits.has(x.hit_id)) LBL.hits.set(x.hit_id, LBL.hits.size + 1); if (x.rule_title || x.rule_id) LBL.hitTitle.set(x.hit_id, x.rule_title || x.rule_id); });
}
function hitLabel(id) {
  if (!LBL.hits.has(id)) LBL.hits.set(id, LBL.hits.size + 1);
  return "Flag " + LBL.hits.get(id) + (LBL.hitTitle.get(id) ? ": " + LBL.hitTitle.get(id) : "");
}
function regRuleTitles(d) {
  for (const c of d.catalogue || []) if (c.title) RULE_TITLES[c.rule_id] = c.title;
  for (const x of d.hits || []) if (x.rule_title) RULE_TITLES[x.rule_id] = x.rule_title;
}
const ruleTitle = (id) => RULE_TITLES[id] || lbl(id);
const proposalLabel = (id) => "Proposal " + (LBL.props.get(id) || "?");
const txnRow = (tid) => { const m = /:t0*(\d+)$/.exec(tid || ""); return m ? Number(m[1]) : null; };
const txnLabel = (tid) => `${docFile(docOfTxn(tid))} \u00b7 row ${txnRow(tid) ?? "?"}`;
async function ensureLabels() {
  regDocs(state.docs);
  await Promise.all([
    api("/api/rule_hits").then((d) => { LBL.hits.clear(); LBL.hitTitle.clear(); regHits(d.hits); regRuleTitles(d); }).catch(() => {}),
    api("/api/entities").then(regEntities).catch(() => {}),
    api("/api/graph").then(regGraph).catch(() => {})]);
}
const go = (hash) => { location.hash = hash; };
// Excel / CSV downloads (built on this computer; the Redact switch is honoured)
function exportUrl(kind, ext, params) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params || {})) if (v) q.set(k, v);
  if (state.redact) q.set("redact", "1");
  const s = q.toString();
  return "/api/export/" + kind + "." + ext + (s ? "?" + s : "");
}
function exportButtons(kind, params) {
  return h("span", { class: "dlbtns" },
    h("a", { class: "btn", href: exportUrl(kind, "xlsx", params), download: "", text: "Download Excel" }), " ",
    h("a", { class: "btn", href: exportUrl(kind, "csv", params), download: "", text: "Download CSV" }));
}
const fmtMoney = (p) => inr(p, true);
// search box in the header
document.getElementById("searchForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const q = document.getElementById("searchBox").value.trim();
  if (q) go("#/search/" + encodeURIComponent(q)); else go("#/search");
});

// ------------------------------------------------------------------ router
async function route() {
  closePanel();
  const parts = (location.hash || "#/docs").slice(2).split("/");
  document.querySelectorAll("nav a").forEach((a) => a.classList.toggle("active", a.dataset.nav === (parts[0] === "doc" ? "docs" : parts[0])));
  mapRedraw = null; mapState.traceTxns = new Set(); mapState.sel = null;
  clear($view);
  try {
    await labelsReady;
    if (state.redact === null) {
      const d0 = await apiRaw("/api/docs"); let saved = null;
      try { saved = sessionStorage.getItem("fundtrail_redact"); } catch (e) { /* storage off */ }
      setRedact(saved === null ? !!d0.redaction_default : saved === "1");
    }
    if (!state.docs) { const d = await api("/api/docs"); state.docs = d.docs; state.demo = d.demo; }
    document.getElementById("demoTag").classList.toggle("hidden", !state.demo);
    if (parts[0] === "load") regDocs(state.docs); else await ensureLabels();
    if (parts[0] === "load") await viewLoad();
    else if (!location.hash && !state.docs.length && !state.demo) go("#/load");
    else if (parts[0] === "rules") await viewRules();
    else if (parts[0] === "search") await viewSearch(decodeURIComponent(parts.slice(1).join("/")));
    else if (parts[0] === "map") await viewMap();
    else if (parts[0] === "entities") await viewEntities(parts[1]);
    else if (parts[0] === "sources") await viewSources();
    else if (parts[0] === "risk") await viewRisk();
    else if (parts[0] === "reports") await viewReports(parts[1]);
    else if (parts[0] === "doc" && parts[1]) await viewDoc(parts[1], parts[2] || "txns", parts[3]);
    else await viewDocs();
  } catch (e) {
    $view.appendChild(h("div", { class: "banner" }, h("b", { text: "Could not load data" }), h("span", { text: String(e.message) })));
  }
}
window.addEventListener("hashchange", route);
route();

// ------------------------------------------------------------------ documents list
async function viewDocs() {
  $view.appendChild(h("h1", { text: "Documents" }));
  if (!state.docs.length) { $view.appendChild(h("div", { class: "card" }, "No statements processed yet. ", h("a", { href: "#/load", text: "Load statements" }), " to start.")); return; }
  const rows = state.docs.map((d) => h("tr", { class: "clickable", onclick: () => go("#/doc/" + d.doc_id) },
    h("td", { title: docSub(d) }, h("div", { text: d.file_name || "Statement" }), h("div", { class: "small mute", text: docSub(d) })),
    h("td", {}, h("span", { class: "badge " + (d.verdict === "ok" ? "b-ok" : "b-review"), title: d.verdict || "", text: lbl(d.verdict) || DASH })),
    h("td", { text: [d.bank, d.account_masked].filter(Boolean).join(" ") || DASH }),
    h("td", { text: d.holder || DASH }),
    h("td", { text: d.period && d.period.from ? d.period.from + " to " + d.period.to : DASH }),
    h("td", { class: "num", text: d.n_transactions }),
    h("td", { class: "num", text: d.n_needs_review }),
    h("td", {}, badgeRecon(d.reconciliation_status)),
    h("td", { class: "num", text: d.row_breaks })));
  $view.appendChild(h("div", { class: "scroll" }, h("table", {},
    h("thead", {}, h("tr", {}, ["Statement file", "Verdict", "Account", "Holder", "Period", "Txns", "Needs review", "Reconciliation", "Row breaks"].map((t, i) => h("th", { class: i > 4 && i !== 7 ? "num" : "", text: t })))),
    h("tbody", {}, rows))));
}

// ------------------------------------------------------------------ load statements (runs on this computer only)
let loadTimer = null;
async function viewLoad() {
  $view.appendChild(h("h1", { text: "Load statements" }));
  if (state.demo) { $view.appendChild(h("div", { class: "card", text: "Demo mode shows synthetic data only. Start the server without --demo to process your own statements." })); return; }
  $view.appendChild(h("p", { class: "mute", text: "Everything runs on this computer. Files are read where they are (folder) or copied into the output folder (upload). Nothing is sent anywhere." }));
  const archive = h("input", { type: "checkbox", id: "archPrev", checked: true });
  const archRow = h("label", { class: "chk" }, archive, " Start a fresh case: move earlier results in the output folder to its archive subfolder (nothing is deleted)");
  const first = await api_nocache("/api/process/status");
  const outIn = h("input", { type: "text", class: "wide", id: "outPath", spellcheck: "false",
    placeholder: first.output_set ? "Leave empty to keep the current output folder" : "D:\\Cases\\Case01\\results" });
  const msgO = h("div", { class: "mute" });
  const LOC_ERR = { folder_not_found: "Input folder not found. Use the full path, e.g. D:\\Cases\\Case01\\statements.",
    output_required: "Type the output folder first (where the results are saved).",
    output_not_absolute: "Use the full path of the output folder, e.g. D:\\Cases\\Case01\\results.",
    output_inside_project: "The output folder must be outside the program folder.",
    output_inside_input: "The output folder must not be the statements folder or inside it.",
    output_not_writable: "The output folder cannot be created or written to.",
    output_not_found: "That output folder does not exist.",
    already_running: "A run is already in progress." };
  const locErr = (r) => LOC_ERR[r && r.error] || "Could not start (" + ((r && r.error) || "error") + ").";
  const btnO = h("button", { text: "Open earlier results", onclick: async () => {
    msgO.textContent = "";
    const r = await apiPost("/api/output", { output: outIn.value.trim() }, "application/json");
    if (!r || !r.ok) { msgO.textContent = locErr(r); return; }
    if (!r.statements) { msgO.textContent = "No results in that folder yet."; return; }
    state.docs = null; state.cache = {}; state.rules = null; invalidate(); go("#/docs");
  } });

  // A: folder path
  const pathIn = h("input", { type: "text", class: "wide", placeholder: "D:\\Cases\\Case01\\statements", spellcheck: "false" });
  const msgA = h("div", { class: "mute" });
  const btnA = h("button", { class: "primary", text: "Process folder", onclick: async () => {
    msgA.textContent = "";
    if (!pathIn.value.trim()) { msgA.textContent = "Type or paste the full folder path first."; return; }
    const r = await apiPost("/api/process", { path: pathIn.value.trim(), output: outIn.value.trim(), archive_previous: archive.checked }, "application/json");
    if (!r || !r.ok) { msgA.textContent = locErr(r); return; }
    poll();
  } });
  // B: pick files in the browser (copied to the local server only)
  const fileIn = h("input", { type: "file", multiple: true, accept: ".pdf,.xlsx,.xlsm,.xls,.png,.jpg,.jpeg,.tif,.tiff" });
  const msgB = h("div", { class: "mute" });
  const btnB = h("button", { class: "primary", text: "Upload and process", onclick: async () => {
    msgB.textContent = "";
    const files = Array.from(fileIn.files || []);
    if (!files.length) { msgB.textContent = "Choose one or more statement files first."; return; }
    const nb = await apiPost("/api/upload/new", { output: outIn.value.trim() }, "application/json");
    if (!nb || !nb.ok) { msgB.textContent = locErr(nb); return; }
    let done = 0;
    for (const f of files) {
      const ext = (f.name.split(".").pop() || "").toLowerCase();
      const r = await fetch("/api/upload/" + nb.batch, { method: "POST", body: f,
        headers: { "Content-Type": "application/octet-stream", "X-Requested-With": "fundtrail", "X-File-Ext": ext } });
      let j = null; try { j = await r.json(); } catch (e) { /* ignore */ }
      if (!r.ok || !j || !j.ok) { msgB.textContent = "File " + (done + 1) + " refused (" + ((j && j.error) || r.status) + "). Supported: PDF, Excel, images up to the size limit."; return; }
      done++; msgB.textContent = "Copied " + done + " of " + files.length + " files...";
    }
    const r = await apiPost("/api/process", { batch: nb.batch, output: outIn.value.trim(), archive_previous: archive.checked }, "application/json");
    if (!r || !r.ok) { msgB.textContent = locErr(r); return; }
    poll();
  } });

  $view.appendChild(h("div", { class: "card" }, h("h2", { text: "Output folder" }),
    h("p", { class: "mute", text: "Full path of the folder where the results are saved, on the computer that runs this program. It is created if missing. Use one folder per case." }),
    outIn, archRow, h("div", {}, btnO), msgO));
  $view.appendChild(h("div", { class: "grid2" },
    h("div", { class: "card" }, h("h2", { text: "Option A: folder on this computer" }),
      h("p", { class: "mute", text: "Paste the full path of the folder with the statements (PDF, Excel; subfolders included)." }), pathIn, h("div", {}, btnA), msgA),
    h("div", { class: "card" }, h("h2", { text: "Option B: choose files" }),
      h("p", { class: "mute", text: "Pick statement files. They are copied into the output folder, not to the internet." }), fileIn, h("div", {}, btnB), msgB)));

  const prog = h("div", { class: "card hidden", id: "progCard" },
    h("h2", { id: "progHead", text: "Processing" }),
    h("div", { class: "livebox" },
      h("div", { class: "livenow", id: "liveNow" }),
      h("div", { class: "livenow2", id: "liveNow2" }),
      h("div", { class: "pbar" }, h("div", { class: "pfill", id: "pFill" })),
      h("div", { class: "livestats", id: "liveStats" })),
    h("div", { class: "small mute", text: "Activity (updates every second):" }),
    h("pre", { class: "log", id: "progLog" }), h("div", { id: "progDone" }));
  $view.appendChild(prog);
  const st = await api_nocache("/api/process/status");
  if (st.state && st.state !== "idle" && st.state !== "unavailable") { showProgress(st); if (st.state === "running") poll(); }
}
async function api_nocache(path) { const r = await fetch(path, { cache: "no-store" }); return r.json(); }
const fmtSecs = (x) => { x = Math.max(0, Math.round(x)); const m = Math.floor(x / 60), sec = x % 60; return (m ? m + " min " : "") + sec + " s"; };
const STEP_TEXT = {
  starting: "starting", found_files: "listing files", reading_file: "opening a file and checking type, pages and text layer",
  skipped: "file skipped", device: "choosing processor (CPU or graphics card)", following: "waiting for the first document to be read",
  waiting: "waiting for the first document to be read", pipeline: "reading and extracting",
  file_read: "file opened", page: "reading a page", file_done: "file finished", found_documents: "collecting documents",
  extracting: "reading transaction rows and reconciling balances", extracted: "statement finished",
  rules: "running rule checks across all accounts", rules_done: "rule checks finished", done: "finished", failed: "stopped" };
// Live status carries only doc IDs; the server adds st.files (id -> file name, from the local index). Unknown -> no name.
function liveFile(st, id) { const n = id && (st.files || {})[id]; return n ? (state.redact ? rFile(n) : n) : null; }
const hideIds = (st, line) => String(line).replace(/doc_[0-9a-f]{16}/g, (id) => liveFile(st, id) || "a file");
function liveText(st) {
  const L = st.live || {};
  if (st.state === "done") return "Finished. All steps completed on this computer.";
  if (st.state === "failed") return "Stopped: " + (lbl(st.error) || "error");
  if (L.stage === "stage1" && (L.step === "file_done" && L.doc_i === L.doc_n)) return "Stage 1 (reading): all files read";
  const parts = ["Stage 1 (reading)", STEP_TEXT[L.step] || L.step || ""];
  if (L.doc_n) parts.push("file " + (L.doc_i || 0) + " of " + L.doc_n);
  if (L.page_n && L.step === "page") parts.push("page " + L.page_i + " of " + L.page_n + (L.action === "ocr" ? " (scan - OCR, slower)" : " (text layer)"));
  const nm = liveFile(st, L.doc); if (nm) parts.push(nm);
  return parts.filter(Boolean).join("  \u00b7  ");
}
function liveText2(st) {
  const L = st.live2 || {}, T = st.totals || {};
  if (st.state !== "running" || !L.step) return "";
  const parts = ["Stage 2 (building, in parallel)"];
  if (L.step === "waiting" || L.step === "following") parts.push("waiting for the first document to be read");
  else if (L.step === "rules") parts.push("running rule checks across all " + (L.accounts || "") + " accounts");
  else if (L.step === "rules_done") parts.push("rule checks done");
  else { parts.push(STEP_TEXT[L.step] || L.step); const nm = liveFile(st, L.doc); if (nm) parts.push(nm); }
  parts.push((T.statements || 0) + " statements ready");
  return parts.join("  \u00b7  ");
}
function showProgress(st) {
  const card = document.getElementById("progCard"); if (!card) return;
  card.classList.remove("hidden");
  const now = st.now || Date.now() / 1000;
  const elapsed = st.started ? ((st.finished || now) - st.started) : 0;
  const L = st.live || {}, T = st.totals || {};
  // overall progress: stage 1 = 0-85 %, stage 2 = 85-100 %
  const L2 = st.live2 || {};
  const f1 = L.stage === "stage1" ? (L.fraction || 0) : L.stage === "finished" ? 1 : 0;
  let frac = st.state === "done" ? 1 : 0.75 * f1 + 0.2 * (L2.fraction || 0) + (L2.step === "rules_done" ? 0.05 : 0);
  document.getElementById("progHead").textContent = st.state === "running" ? "Processing - " + Math.round(frac * 100) + "%" :
    st.state === "done" ? "Finished in " + fmtSecs(elapsed) + ": " + st.docs + " statements" : "Stopped: " + (lbl(st.error) || "error");
  document.getElementById("liveNow").textContent = liveText(st);
  document.getElementById("liveNow2").textContent = liveText2(st);
  const fill = document.getElementById("pFill"); fill.style.width = (frac * 100).toFixed(1) + "%";
  fill.classList.toggle("pfail", st.state === "failed");
  let eta = "";
  if (st.state === "running" && frac > 0.03 && elapsed > 5) eta = "about " + fmtSecs(elapsed / frac - elapsed) + " left";
  const quiet = st.state === "running" && L.updated ? now - L.updated : 0;
  const dev = T.device === "gpu" ? "OCR on GPU" : T.device === "cpu" ? "OCR on CPU" + (T.device_reason ? " (graphics card not usable: " + lbl(T.device_reason).toLowerCase() + ")" : "") : "";
  const stats = [dev, "elapsed " + fmtSecs(elapsed), eta,
    T.files ? "files " + T.files : "", T.pages_done ? "pages read " + T.pages_done : "",
    T.statements ? "statements " + T.statements + " (" + T.recon_ok + " reconciled, " + T.recon_break + " with breaks)" : "",
    T.transactions ? "transactions " + T.transactions : "",
    quiet > 8 ? "still working on this step (" + fmtSecs(quiet) + ")" : ""].filter(Boolean);
  document.getElementById("liveStats").textContent = stats.join("   |   ");
  const log = document.getElementById("progLog");
  const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
  log.textContent = (st.lines || []).map((l) => humanizeLine(hideIds(st, l))).join("\n"); if (atBottom) log.scrollTop = log.scrollHeight;
  const done = document.getElementById("progDone"); clear(done);
  if (st.state === "done") done.appendChild(h("button", { class: "primary", text: "Open results", onclick: () => go("#/docs") }));
  else if (st.state === "running" && T.statements > 0) done.appendChild(h("button", { class: "primary", text: "Open results so far (" + T.statements + " statements)", onclick: () => { state.docs = null; state.cache = {}; go("#/docs"); } }));
}
function poll() {
  if (loadTimer) clearTimeout(loadTimer);
  const tick = async () => {
    let st; try { st = await api_nocache("/api/process/status"); } catch (e) { loadTimer = setTimeout(tick, 2000); return; }
    showProgress(st);
    if (st.state === "running" && document.getElementById("progCard")) loadTimer = setTimeout(tick, 1000);
    else { state.docs = null; state.cache = {}; state.rules = null; invalidate(); }
  };
  showProgress({ state: "running", step: "starting", lines: [], live: { stage: "start", step: "starting" }, started: Date.now() / 1000 });
  tick();
}

// ------------------------------------------------------------------ statement view
async function viewDoc(docId, tab, txnId) {
  const st = await api("/api/doc/" + docId);
  const tx = st.transactions || [];
  const rec = st.reconciliation || {};
  const chk = rec.check || {};
  $view.appendChild(h("a", { href: "#/docs", text: "\u2190 Documents" }));
  $view.appendChild(h("h1", { text: (st.account && (st.account.holder || "Account")) + "  " + ((st.account && st.account.number_masked) || "") }));
  $view.appendChild(h("p", { class: "small mute", text: "Statement file: " + (st.file_name || docFile(docId)) + (docSubOf(docId) ? "   \u00b7   " + docSubOf(docId) : "") }));

  // header facts + statement-level check (from rows, BigInt)
  const credits = sumPaise(tx.filter((t) => t.direction === "credit").map((t) => t.amount_paise));
  const debits = sumPaise(tx.filter((t) => t.direction === "debit").map((t) => t.amount_paise));
  const T = st.totals || {};
  const kv = (k, v) => h("div", {}, h("span", { text: k }), h("b", { text: v }));
  const diff = chk.diff_paise;
  const checkLine = `${inr(st.opening_balance_paise)} + ${inr(T.credits_paise)} ${MINUS} ${inr(T.debits_paise)} = ${inr(chk.expected_paise)}  vs closing ${inr(chk.closing_paise)}`;
  $view.appendChild(h("div", { class: "card" }, h("div", { class: "kv" },
    kv("Bank / IFSC", [(st.account || {}).bank, (st.account || {}).ifsc].filter(Boolean).join(" / ") || DASH),
    kv("Period", st.period && st.period.from ? st.period.from + " to " + st.period.to : DASH),
    kv("Opening balance", inr(st.opening_balance_paise)), kv("Closing balance", inr(st.closing_balance_paise)),
    kv("Total credits (" + (T.n_credits ?? "?") + ")", inr(T.credits_paise)), kv("Total debits (" + (T.n_debits ?? "?") + ")", inr(T.debits_paise)),
    kv("Credits summed from rows", inr(credits)),
    kv("Debits summed from rows", inr(debits)),
    kv("Verdict", lbl(st.verdict) || DASH)),
    h("div", {}, h("p", {}, h("b", { text: "Statement check: opening + credits " + MINUS + " debits = closing   " }), badgeRecon(rec.status || "unchecked")),
      h("p", { class: "mono", text: checkLine }),
      h("p", { class: "mono", text: "Difference (closing " + MINUS + " expected): " + inr(diff) + (diff ? "   <- does not reconcile" : "") })),
    h("p", { class: "small mute", text: [st.order ? "Row order: " + lbl(st.order).toLowerCase() : null, st.dayfirst === undefined ? null : "Day-first dates: " + st.dayfirst + (st.dayfirst_proven ? " (proven)" : " (not proven)"),
      st.opening_source ? "Opening balance taken from: " + lbl(st.opening_source).toLowerCase() : null, st.closing_source ? "Closing balance taken from: " + lbl(st.closing_source).toLowerCase() : null,
      rec.unchecked_rows ? "Unchecked rows: " + rec.unchecked_rows : null].filter(Boolean).join("   |   ") }),
    st.accuracy_note ? h("p", { class: "small", text: humanizeLine(st.accuracy_note) }) : null,
    (st.warnings || []).length || (st.reasons || []).length ? h("div", { class: "small mute" }, h("b", { text: "Notes on this statement: " }), h("ul", {}, [...(st.warnings || []), ...(st.reasons || [])].map((c) => h("li", {}, lblSpan(c))))) : null));

  // break banner: never filtered, never collapsed
  const breaks = tx.filter((t) => (t.reconciliation || {}).status === "break");
  if (breaks.length || rec.status === "break") {
    $view.appendChild(h("div", { class: "banner" },
      h("b", { text: `Reconciliation break: ${breaks.length} row(s)` + (rec.status === "break" ? "; statement-level check also fails" : "") }),
      h("div", {}, breaks.map((t) => h("a", { onclick: () => go(`#/doc/${docId}/txns/${t.txn_id}`), text: `row ${t.seq} (${inr((t.reconciliation || {}).diff_paise)})` })))));
  } else if (rec.status === "ok") {
    $view.appendChild(h("div", { class: "banner ok", text: "All rows reconcile and the statement-level check passes." }));
  } else {
    $view.appendChild(h("div", { class: "banner", text: "Reconciliation status: unchecked. Treat balances as unverified." }));
  }

  const tabs = [["txns", "Transactions"], ["columns", "Column map"], ["audit", "Audit log"]];
  $view.appendChild(h("div", { class: "tabs" }, tabs.map(([k, l]) => h("a", { href: `#/doc/${docId}/${k}`, class: tab === k ? "active" : "", text: l }))));
  const host = h("div"); $view.appendChild(host);
  if (tab === "columns") viewColumns(host, st);
  else if (tab === "audit") await viewAudit(host, docId);
  else viewTxns(host, st, docId, txnId);
}

function viewTxns(host, st, docId, jumpTxn) {
  const tx = st.transactions || [];
  const f = state.filters[docId] || (state.filters[docId] = {});
  const channels = [...new Set(tx.map((t) => t.channel))].sort();
  const inp = (key, label, type, opts) => {
    const el = type === "select"
      ? h("select", {}, h("option", { value: "", text: "all" }), (opts || []).map((o) => h("option", { value: o, text: lbl(o) })))
      : h("input", { type: type, placeholder: label });
    if (type === "checkbox") el.checked = !!f[key]; else el.value = f[key] || "";
    el.oninput = el.onchange = () => { f[key] = type === "checkbox" ? el.checked : el.value; draw(); };
    return h("label", { class: type === "checkbox" ? "chk" : "" }, type === "checkbox" ? [el, label] : [label, el]);
  };
  host.appendChild(h("div", { class: "filters" },
    inp("channel", "Channel", "select", channels), inp("dir", "Direction", "select", ["credit", "debit"]),
    inp("q", "Search narration / counterparty / ref", "text"),
    inp("amin", "Min amount (" + RUPEE + ")", "text"), inp("amax", "Max amount (" + RUPEE + ")", "text"),
    inp("dfrom", "From date", "date"), inp("dto", "To date", "date"),
    inp("review", "Needs review only", "checkbox"), inp("brk", "Breaks only", "checkbox")));
  host.appendChild(h("p", {}, exportButtons("transactions", { account: st.account && st.account.key }), h("span", { class: "small mute", text: "  (all transactions of this account, with flags and review reasons; opens in Excel)" })));
  const info = h("p", { class: "small mute" });
  const tbody = h("tbody");
  host.appendChild(info);
  host.appendChild(h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {},
    ["#", "Date", "Narration", "Ref", "Channel", "Counterparty", "Debit", "Credit", "Balance", "Conf.", "Flag"].map((t, i) => h("th", { class: [6, 7, 8, 9].includes(i) ? "num" : "", text: t })))), tbody)));

  function draw() {
    const amin = parseRupees(f.amin), amax = parseRupees(f.amax), q = (f.q || "").toLowerCase();
    const sel = tx.filter((t) => {
      if (f.channel && t.channel !== f.channel) return false;
      if (f.dir && t.direction !== f.dir) return false;
      if (f.review && !t.needs_review) return false;
      if (f.brk && (t.reconciliation || {}).status !== "break") return false;
      if (amin !== null && (t.amount_paise ?? -1) < amin) return false;
      if (amax !== null && (t.amount_paise ?? 0) > amax) return false;
      if (f.dfrom && (!t.date || t.date < f.dfrom)) return false;
      if (f.dto && (!t.date || t.date > f.dto)) return false;
      if (q) {
        const cp = t.counterparty || {};
        if (![t.narration, t.ref, cp.name, cp.vpa].some((x) => (x || "").toLowerCase().includes(q))) return false;
      }
      return true;
    });
    info.textContent = `Showing ${sel.length} of ${tx.length} rows. Reconciliation breaks are listed in the banner above regardless of filters.`;
    clear(tbody);
    for (const t of sel) {
      const brk = (t.reconciliation || {}).status === "break";
      const tr = h("tr", { class: "clickable" + (brk ? " break" : "") + (t.needs_review ? " review" : ""), id: "r_" + t.txn_id.replace(/\W/g, "_"), onclick: () => { markSel(tr); openPanel(st, t); } },
        h("td", { text: t.seq }), h("td", { text: t.date || t.date_raw || DASH, class: "mono" }),
        h("td", { text: t.narration }), h("td", { class: "mono", text: t.ref || "" }), h("td", { title: t.channel || "", text: lbl(t.channel) }),
        h("td", { text: (t.counterparty && (t.counterparty.name || t.counterparty.vpa)) || "" }),
        h("td", { class: "num", text: t.direction === "debit" ? inr(t.amount_paise, true) : "" }),
        h("td", { class: "num", text: t.direction === "credit" ? inr(t.amount_paise, true) : "" }),
        h("td", { class: "num", text: inr(t.balance_paise, true) }),
        h("td", { class: "num", text: t.confidence == null ? DASH : t.confidence.toFixed(2) }),
        h("td", {}, brk ? h("span", { class: "badge b-break", text: "BREAK" }) : null, t.needs_review ? h("span", { class: "badge b-review", title: lblList(t.reasons), text: "check" }) : null,
          t.date_ambiguous ? h("span", { class: "badge b-unchecked", title: lbl("ambiguous_day_month"), text: "date?" }) : null,
          (t.tags || []).map((g) => h("span", { class: "badge b-unchecked", title: g, text: lbl(g) }))));
      tbody.appendChild(tr);
    }
  }
  function markSel(tr) { tbody.querySelectorAll("tr.sel").forEach((x) => x.classList.remove("sel")); tr.classList.add("sel"); }
  draw();
  if (jumpTxn) {
    const t = tx.find((x) => x.txn_id === jumpTxn);
    if (t) {
      if (!document.getElementById("r_" + t.txn_id.replace(/\W/g, "_"))) { Object.keys(f).forEach((k) => delete f[k]); draw(); }
      const tr = document.getElementById("r_" + t.txn_id.replace(/\W/g, "_"));
      if (tr) { markSel(tr); tr.scrollIntoView({ block: "center" }); openPanel(st, t); }
    }
  }
}

// ------------------------------------------------------------------ side panel with page image + bbox
function closePanel() { $panel.classList.add("hidden"); clear($panel); }
async function openPanel(st, t) {
  clear($panel); $panel.classList.remove("hidden");
  $panel.appendChild(h("button", { class: "close", onclick: closePanel, text: "Close" }));
  $panel.appendChild(h("h2", { text: `Row ${t.seq}  \u00b7  ${t.date || t.date_raw || ""}  \u00b7  ${inr(t.amount_paise)}  \u00b7  ${(t.counterparty && (t.counterparty.name || t.counterparty.vpa)) || (st.file_name || docFile(t.doc_id))}` }));
  const rc = t.reconciliation || {};
  $panel.appendChild(h("div", { class: "card" },
    h("p", {}, badgeRecon(rc.status || "unchecked"), " ", t.needs_review ? h("span", { class: "badge b-review", text: "needs review" }) : null),
    h("p", { class: "mono", text: `Expected balance: ${inr(rc.expected_balance_paise)}   Printed: ${inr(t.balance_paise)}   Diff: ${inr(rc.diff_paise)}` }),
    h("p", { class: "small", text: "Type of payment: " + (((t.tags || []).map(lbl).join(", ")) || "none") + "   \u00b7   Lines joined: " + (t.n_lines ?? DASH) }),
    (t.reasons || []).length ? h("div", { class: "small" }, h("b", { text: "Why this row may need a check:" }), h("ul", {}, t.reasons.map((c) => h("li", {}, lblSpan(c))))) : h("p", { class: "small", text: "No reading problems noted for this row." }),
    h("p", { class: "small mono", text: "Source: page " + (t.source || {}).page + ", table " + (t.source || {}).table_index + ", rows " + ((t.source || {}).rows || []).join(",") + ", read by " + lbl((t.source || {}).method).toLowerCase() })));
  const raw = t.cells_raw || { date: t.date_raw, narration: t.narration, amount: t.amount_raw, balance: t.balance_raw };
  $panel.appendChild(h("h2", { text: "Raw cell strings" }));
  $panel.appendChild(h("table", {}, h("tbody", {}, Object.entries(raw).map(([k, v]) => h("tr", {}, h("th", { text: k }), h("td", { class: "mono", text: v == null ? "" : String(v) }))))));
  const src = t.source || {};
  $panel.appendChild(h("h2", { text: "Source page" }));
  const wrap = h("div", { class: "pagewrap" });
  const note = h("p", { class: "small mute" });
  $panel.appendChild(wrap); $panel.appendChild(note);
  let info = { kind: "pdf", px_dpi: null, render_dpi: 110 };
  try { info = await api(`/api/pageinfo/${t.doc_id}/${src.page}`); } catch (e) { /* keep defaults */ }
  const img = h("img", { alt: "source page " + src.page });
  img.onerror = () => { note.textContent = "Page image not available (source file not found or not renderable)."; };
  img.onload = () => {
    const b = src.bbox;
    if (!b) { note.textContent = "No bounding box recorded for this row."; return; }
    let s;
    if (src.bbox_units === "pt") s = (info.render_dpi || 110) / 72;
    else if (src.bbox_units === "px") s = info.kind === "pdf" && info.px_dpi ? (info.render_dpi || 110) / info.px_dpi : 1;
    else { note.textContent = "Unknown bbox unit; box not drawn."; return; }
    const W = img.naturalWidth, H = img.naturalHeight;
    const box = h("div", { class: "bbox" });
    box.style.left = (b[0] * s / W * 100) + "%"; box.style.top = (b[1] * s / H * 100) + "%";
    box.style.width = ((b[2] - b[0]) * s / W * 100) + "%"; box.style.height = ((b[3] - b[1]) * s / H * 100) + "%";
    wrap.appendChild(box);
    note.textContent = `Box in ${src.bbox_units}` + (src.bbox_units === "px" && !(info.kind === "pdf" && info.px_dpi) ? " (approximate placement: no DPI info)" : "");
    box.scrollIntoView({ block: "center" });
  };
  img.src = `/api/page/${t.doc_id}/${src.page}.png`;
  wrap.appendChild(img);
}

// ------------------------------------------------------------------ column map
function viewColumns(host, st) {
  const maps = st.column_maps || [];
  if (!maps.length) host.appendChild(h("div", { class: "card", text: "No column maps recorded." }));
  host.appendChild(h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["Page", "Table", "Header row", "Confidence", "Column meaning \u2192 column number", "Notes"].map((t) => h("th", { text: t })))),
    h("tbody", {}, maps.map((m) => h("tr", {}, h("td", { text: m.page }), h("td", { text: m.table_index }), h("td", { text: m.header_row ?? DASH }),
      h("td", { text: m.confidence == null ? DASH : Number(m.confidence).toFixed(2) }),
      h("td", { class: "small", text: Object.entries(m.roles || {}).map(([r, c]) => `${lbl(r)} \u2192 ${c}`).join("   ") }),
      h("td", { class: "small", text: lblList(m.reasons) })))))));
  const rd = st.rows_dropped || {};
  host.appendChild(h("h2", { text: "Rows dropped (counted, never silent)" }));
  host.appendChild(h("div", { class: "card" }, h("div", { class: "kv" }, Object.entries(rd).map(([k, v]) => h("div", {}, h("span", { title: k, text: lbl(k) }), h("b", { text: v }))))));
}

// ------------------------------------------------------------------ audit log
async function viewAudit(host, docId) {
  const { lines } = await api("/api/audit/" + docId);
  const steps = [...new Set(lines.map((l) => l.step))].sort(), decs = [...new Set(lines.map((l) => l.decision))].sort();
  const opt = (o) => h("option", { value: o, text: lbl(o) });
  const fs = { step: "", dec: "" };
  const sel = (label, opts, key) => { const s = h("select", {}, h("option", { value: "", text: "all" }), opts.map(opt)); s.onchange = () => { fs[key] = s.value; draw(); }; return h("label", {}, label, s); };
  host.appendChild(h("div", { class: "filters" }, sel("Step", steps, "step"), sel("Decision", decs, "dec")));
  const info = h("p", { class: "small mute" }), tbody = h("tbody");
  host.appendChild(info);
  host.appendChild(h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["Time", "Step", "Decision", "Page", "Table", "Row", "Transaction", "Rule", "Notes", "Numbers"].map((t) => h("th", { text: t })))), tbody)));
  function draw() {
    const sel2 = lines.filter((l) => (!fs.step || l.step === fs.step) && (!fs.dec || l.decision === fs.dec));
    info.textContent = `${sel2.length} of ${lines.length} audit lines`;
    clear(tbody);
    for (const l of sel2) tbody.appendChild(h("tr", {}, h("td", { class: "mono", text: l.ts || "" }), h("td", { title: l.step || "", text: lbl(l.step) }), h("td", { title: l.decision || "", text: lbl(l.decision) }),
      h("td", { text: l.page ?? "" }), h("td", { text: l.table_index ?? "" }), h("td", { text: l.row ?? "" }),
      h("td", { class: "mono" }, l.txn_id ? h("a", { class: "txlink", onclick: () => go(`#/doc/${docId}/txns/${l.txn_id}`), text: "row " + (txnRow(l.txn_id) ?? l.txn_id) }) : ""),
      h("td", { title: l.rule_id || "", text: l.rule_id ? ruleTitle(l.rule_id) : "" }), h("td", { class: "small", text: lblList(l.codes) }), h("td", { class: "small", text: l.values ? valuesText(l.values) : "" })));
  }
  draw();
}

// ------------------------------------------------------------------ rule hits
async function viewRules() {
  const d = await api("/api/rule_hits");
  $view.appendChild(h("h1", { text: "Rule hits" }));
  $view.appendChild(h("div", { class: "notice", text: "Flags for CA review \u2014 not findings of any offence." }));
  if (!d.present) $view.appendChild(h("div", { class: "card", text: "rule_hits.json not found yet (rules have not been run)." }));
  else if (!d.hits.length) $view.appendChild(h("div", { class: "card", text: "No rule hits." }));
  if (d.note) $view.appendChild(h("p", { class: "small mute", text: d.note }));
  // plain table of the rules: title, type, verified?, hits, law / source (no internal rule codes)
  const cat = new Map((d.catalogue || []).map((c) => [c.rule_id, c]));
  const counts = d.hit_counts || {};
  const info = (id) => cat.get(id) || { rule_id: id, title: RULE_TITLES[id] || lbl(id) };
  const kindBadge = (k) => (k ? h("span", { class: "badge b-unchecked", title: k, text: lbl(k) }) : DASH);
  const verBadge = (v) => h("span", { class: "badge " + (v === "verified" ? "b-ok" : "b-unverified"), text: v === "verified" ? "Verified" : "Not verified" });
  const srcCell = (c) => h("td", { class: "small" }, c.source_law ? humanizeLine(c.source_law) : DASH, c.source_url ? [h("br"), h("span", { class: "mono mute", text: c.source_url })] : null);
  if ((d.rules_run || []).length) {
    $view.appendChild(h("h2", { text: "Rules that were run (" + d.rules_run.length + ")" }));
    $view.appendChild(h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["Rule", "Type", "Verified?", "Hits", "Law / source"].map((t, i) => h("th", { class: i === 3 ? "num" : "", text: t })))),
      h("tbody", {}, d.rules_run.map((id) => { const c = info(id); return h("tr", {}, h("td", { title: id, text: c.title || lbl(id) }), h("td", {}, kindBadge(c.kind)), h("td", {}, c.verification ? verBadge(c.verification) : DASH), h("td", { class: "num", text: counts[id] || 0 }), srcCell(c)); })))));
  }
  if ((d.not_implemented || []).length) {
    $view.appendChild(h("h2", { text: "Rules NOT run (" + d.not_implemented.length + ") \u2014 listed so nothing is silently skipped" }));
    $view.appendChild(h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["Rule", "Type", "Why it was not run"].map((t) => h("th", { text: t })))),
      h("tbody", {}, d.not_implemented.map((n) => { const c = info(n.rule_id); return h("tr", {}, h("td", { title: n.rule_id, text: c.title || lbl(n.rule_id) }), h("td", {}, kindBadge(c.kind)), h("td", { title: n.reason || "", text: lbl(n.reason) })); })))));
  }
  if (d.hits.length) $view.appendChild(h("h2", {}, "Flags (" + d.hits.length + ")  ", exportButtons("flags", {})));
  for (const x of d.hits) {
    const unv = (x.verification || "unverified") !== "verified";
    $view.appendChild(h("div", { class: "card hit" + (unv ? " unv" : "") },
      h("p", {}, h("b", { text: hitLabel(x.hit_id) }), x.rule_title ? " " : "", h("span", { class: "badge b-unchecked", title: x.rule_kind || "", text: lbl(x.rule_kind) || "?" }), " ",
        h("span", { class: "badge " + (unv ? "b-unverified" : "b-ok"), text: unv ? "NOT VERIFIED" : "Verified" }), " ",
        h("span", { class: "badge b-review", text: "severity: " + (lbl(x.severity) || "?") })),
      h("p", { class: "small mute", text: "Flag for CA review, not a finding." }),
      h("p", { text: x.message || "" }),
      h("p", { class: "small" }, h("b", { text: "Source law: " }), x.source_law || DASH, h("br"), x.applicable_act ? [h("b", { text: "Applicable act: " }), x.applicable_act, h("br")] : null, h("b", { text: "Source (text only, app is offline): " }), h("span", { class: "mono", text: x.source_url || DASH }), x.accessed ? "   accessed " + x.accessed : ""),
      h("p", { class: "small mono", text: "Window: " + (x.window ? `${x.window.from} to ${x.window.to}` : DASH) + "   Details: " + valuesText(x.values) + "   Account: " + acctLabel(x.account_key) }),
      h("p", { class: "small" }, h("b", { text: "Linked transactions: " }), (x.txn_ids || []).map((tid) => h("a", { class: "txlink mono", onclick: () => go(`#/doc/${docOfTxn(tid)}/txns/${tid}`), text: txnLabel(tid) })))));
  }
  if ((d.transfer_links || []).length) {
    $view.appendChild(h("h2", { text: "Transfer links between accounts (debit matched to credit)" }));
    const lk = (tid) => h("a", { class: "txlink mono", onclick: () => go(`#/doc/${docOfTxn(tid)}/txns/${tid}`), text: txnLabel(tid) });
    $view.appendChild(h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["Debit", "Debit date", "Credit", "Credit date", "Amount", "Match"].map((t) => h("th", { text: t })))),
      h("tbody", {}, d.transfer_links.map((l) => h("tr", {}, h("td", {}, lk(l.debit_txn)), h("td", { text: l.debit_date || "" }), h("td", {}, lk(l.credit_txn)), h("td", { text: l.credit_date || "" }),
        h("td", { class: "num", text: inr(l.amount_paise) }), h("td", { text: String(l.match ?? "") })))))));
  }
}

// ------------------------------------------------------------------ search across all statements + watch-list
function searchTable(rows, withKeyword) {
  const head = ["Statement file", "Date", "Counterparty", "Narration", "Amount", "Direction", "Flags"];
  if (withKeyword) head.push("Matched watch-list word");
  const tb = h("tbody");
  for (const r of rows) {
    tb.appendChild(h("tr", { class: "clickable" + (withKeyword ? " watchhit" : ""), onclick: () => go(`#/doc/${r.doc_id}/txns/${r.txn_id}`) },
      h("td", { text: r.file_name }), h("td", { class: "mono", text: r.date || DASH }), h("td", { text: r.counterparty || "" }),
      h("td", { class: "small", text: r.narration || "" }),
      h("td", { class: "num", text: inr(r.amount_paise, true) }), h("td", { title: r.direction || "", text: lbl(r.direction) }),
      h("td", { class: "small", text: (r.flags || []).join("; ") }),
      withKeyword ? h("td", { text: (r.keywords || []).join(", ") }) : null));
  }
  return h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, head.map((t, i) => h("th", { class: i === 4 ? "num" : "", text: t })))), tb));
}
async function viewSearch(q) {
  $view.appendChild(h("h1", { text: "Search all statements" }));
  $view.appendChild(h("p", { class: "mute", text: "Searches counterparty names, narration words, UPI IDs, reference / cheque numbers, amounts and dates in every loaded statement. Amount: 25000 or 25,600.00 or a range 10000-50000. Date: 2026-01-31 or 31-01-2026. Click a row to open it." }));
  const box = h("input", { type: "search", class: "wide", maxlength: "200", placeholder: "What are you looking for?" });
  box.value = q || "";
  const go2 = () => { const v = box.value.trim(); go(v ? "#/search/" + encodeURIComponent(v) : "#/search"); };
  box.onkeydown = (e) => { if (e.key === "Enter") go2(); };
  $view.appendChild(h("div", { class: "filters" }, box, h("button", { class: "primary", text: "Search", onclick: go2 })));
  const hb = document.getElementById("searchBox"); if (hb) hb.value = q || "";
  const out = h("div"); $view.appendChild(out);
  if (q) {
    try {
      const r = await api("/api/search?limit=200&q=" + encodeURIComponent(q));
      out.appendChild(h("p", { class: "small mute", text: r.total + " matching row(s)" + (r.truncated ? " \u2014 showing the first " + r.shown + "; narrow the search" : "") }));
      out.appendChild(r.results.length ? searchTable(r.results, false) : h("div", { class: "card", text: "Nothing found." }));
    } catch (e) {
      out.appendChild(h("div", { class: "banner", text: e.status === 400 ? "Please type between 1 and 200 characters." : "Search failed: " + e.message }));
    }
  }
  // watch-list: keywords kept only in this browser (localStorage), run on demand
  let saved = ""; try { saved = localStorage.getItem("fundtrail_watchlist") || ""; } catch (e) { /* storage off */ }
  const ta = h("textarea", { rows: 6, placeholder: "One word or name per line, e.g. a person, a firm, a UPI ID" }); ta.value = saved;
  const wout = h("div"), wmsg = h("span", { class: "small mute" });
  const runW = async () => {
    const words = [...new Set(ta.value.split(/\r?\n/).map((x) => x.trim()).filter(Boolean))].slice(0, 50);
    try { localStorage.setItem("fundtrail_watchlist", ta.value); } catch (e) { /* storage off */ }
    clear(wout); wmsg.textContent = "";
    if (!words.length) { wmsg.textContent = "Type at least one word."; return; }
    const by = new Map();
    for (const w of words) {
      try {
        const r = await api("/api/search?limit=200&q=" + encodeURIComponent(w.slice(0, 200)));
        for (const x of r.results) { if (!by.has(x.txn_id)) by.set(x.txn_id, { ...x, keywords: [] }); by.get(x.txn_id).keywords.push(state.redact ? "word " + (words.indexOf(w) + 1) : w); }
      } catch (e) { /* skip bad word */ }
    }
    const rows = [...by.values()].sort((a, b) => (a.date || "").localeCompare(b.date || ""));
    wmsg.textContent = rows.length + " row(s) match " + words.length + " watch-list word(s). Saved in this browser only.";
    wout.appendChild(rows.length ? searchTable(rows, true) : h("div", { class: "card", text: "No watch-list word matches any row." }));
  };
  $view.appendChild(h("h2", { text: "Watch-list" }));
  $view.appendChild(h("div", { class: "card" },
    h("p", { class: "small mute", text: "Words to look out for. Kept in this browser on this computer only (never sent anywhere, not part of any export). Matching rows are highlighted." }),
    ta, h("div", {}, h("button", { class: "primary", text: "Save and run watch-list", onclick: runW }), " ", wmsg), wout));
}
