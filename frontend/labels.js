"use strict";
// Plain-language wording for every internal code. The sentences live in ONE place: stage2/labels.py (LABELS), served as
// GET /api/labels. To add or change a sentence edit that file. Unknown codes are never shown raw: lbl() turns
// "some_code_name" into "Some code name". The code itself stays available as a small tooltip (title attribute) for experts.
const LABEL_TEXT = {};
const RULE_TITLES = {};            // rule id -> plain title (filled from /api/rule_hits "catalogue")
function fallbackLabel(code) {
  const s = String(code).replace(/[_\s]+/g, " ").trim();
  return s.charAt(0).toUpperCase() + s.slice(1);
}
function lbl(code) {
  if (code === null || code === undefined || code === "") return "";
  const c = String(code);
  if (Object.prototype.hasOwnProperty.call(LABEL_TEXT, c)) return LABEL_TEXT[c];
  let m;
  if ((m = /^covered_by_(.+)$/.exec(c))) return RULE_TITLES[m[1]] ? "Covered by the rule '" + RULE_TITLES[m[1]] + "'" : "Covered by another rule that is run";
  if ((m = /^no_(\w+)_column$/.exec(c))) return "No " + m[1].replace(/_/g, " ") + " column was found in this table";
  if ((m = /^in_(\d+)_case_accounts$/.exec(c))) return "Appears in " + m[1] + " case accounts";
  if ((m = /^csv_encoding_(\w+)$/.exec(c))) return "CSV text encoding: " + m[1].replace(/_/g, "-");
  if ((m = /^csv_delimiter_(\w+)$/.exec(c))) return "CSV separator: " + m[1];
  if ((m = /^reconciliation_(\w+)$/.exec(c))) return "Reconciliation: " + m[1].replace(/_/g, " ");
  if (Object.prototype.hasOwnProperty.call(RULE_TITLES, c)) return RULE_TITLES[c];
  return fallbackLabel(c);
}
// span showing the sentence; the raw code is only a tooltip
function lblSpan(code, cls) {
  const el = document.createElement("span");
  el.textContent = lbl(code);
  if (cls) el.className = cls;
  el.title = String(code);
  return el;
}
const lblList = (codes) => (codes || []).map(lbl).filter(Boolean).join("; ");
// Replace snake_case words inside a free text line (runner activity log) by plain words.
function humanizeLine(line) {
  return String(line).replace(/\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b/g, (w) => {
    const t = lbl(w);
    return t.charAt(0).toLowerCase() + t.slice(1);
  });
}
// Readable "key: value" text for a values object (numbers only come from the server).
function valuesText(o) {
  return Object.entries(o || {}).map(([k, v]) => lbl(k) + ": " + (v !== null && typeof v === "object" ? JSON.stringify(v) : String(v))).join(", ");
}
const labelsReady = fetch("/api/labels").then((r) => (r.ok ? r.json() : { labels: {} })).then((j) => Object.assign(LABEL_TEXT, j.labels || {})).catch(() => {});
