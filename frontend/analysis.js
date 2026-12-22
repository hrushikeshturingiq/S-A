"use strict";
// Pages 2-5: Entities & Relationships, Data Sources, Alerts & Risk, Reports. Text only via textContent.
const FLAG_NOTE = "Flags and rankings are aids for CA review \u2014 not findings, and not statements that anyone committed an offence.";
const acctName = (map, k) => acctLabel(k, true);       // "<holder> \u00b7 xxxx1234"; never the acct_ key
async function accountMap() {
  const [S, G] = await Promise.all([api("/api/sources"), api("/api/graph").catch(() => ({ nodes: [] }))]);
  const m = new Map();
  for (const n of G.nodes) if (n.case_account) m.set(n.id, n);
  for (const a of S.accounts) if (!m.has(a.account_key)) m.set(a.account_key, { label: a.masked || a.account_key, masked: a.masked });
  return { S, G, m };
}
function txnLinks(ids, max) {
  const shown = (ids || []).slice(0, max || 12);
  return [...shown.map((tid) => h("a", { class: "txlink mono", onclick: () => go(`#/doc/${docOfTxn(tid)}/txns/${tid}`), text: txnLabel(tid) })),
    (ids || []).length > shown.length ? h("span", { class: "small mute", text: `+${ids.length - shown.length} more` }) : null];
}
function errBox(host, msg) { host.appendChild(h("div", { class: "banner", text: msg })); }

// ================================================================== 2. Entities & relationships
async function viewEntities(tab) {
  tab = tab || "list";
  const [E, { m }] = await Promise.all([api("/api/entities"), accountMap()]);
  const byId = new Map(E.entities.map((e) => [e.id, e]));
  $view.appendChild(h("h1", { text: "Entities & Relationships" }));
  $view.appendChild(h("div", { class: "notice", text: "Counterparties are grouped by key. Merging two entities is never automatic: each proposal needs a CA decision. " + FLAG_NOTE }));
  const tabs = [["list", "Entities (" + E.entities.length + ")"], ["common", "Common counterparties (" + E.common.length + ")"], ["merge", "Merge proposals (" + E.proposals.length + ")"], ["graph", "Relationship graph"]];
  $view.appendChild(h("div", { class: "tabs" }, tabs.map(([k, l]) => h("a", { href: "#/entities/" + k, class: tab === k ? "active" : "", text: l }))));
  const host = h("div"); $view.appendChild(host);
  const accChips = (e) => e.accounts.map((a) => h("span", { class: "badge b-unchecked", text: acctLabel(a) }));
  const entRow = (e) => h("tr", {},
    h("td", { text: e.names.join(" / ") || partyLabel(e.id) }), h("td", { class: "mono", text: e.vpas.join(", ") }), h("td", { class: "mono", text: e.ifscs.join(", ") }),
    h("td", {}, accChips(e)), h("td", { class: "num", text: e.n_txns }), h("td", { class: "num", text: inr(e.in_paise) }), h("td", { class: "num", text: inr(e.out_paise) }),
    h("td", { class: "mono", text: (e.first_date || "") + (e.last_date ? " \u2013 " + e.last_date : "") }),
    h("td", {}, e.related_party ? h("span", { class: "badge b-review", text: "related party" + (e.related_note ? ": " + e.related_note : "") }) : null),
    h("td", { class: "num", text: e.hit_count }));
  const head = ["Names", "VPAs", "IFSCs", "Accounts touched", "Txns", "In (to case accts)", "Out (from case accts)", "Dates", "Related", "Flags"];
  const table = (rows) => h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, head.map((t, i) => h("th", { class: [4, 5, 6, 9].includes(i) ? "num" : "", text: t })))), h("tbody", {}, rows.map(entRow))));
  if (tab === "list") {
    const f = state.entFilter || (state.entFilter = { q: "", rel: false });
    const q = h("input", { type: "text", placeholder: "Search name / VPA / IFSC" }); q.value = f.q;
    const rel = h("input", { type: "checkbox" }); rel.checked = f.rel;
    const body = h("div");
    const draw = () => { clear(body); const t = f.q.toLowerCase(); const rows = E.entities.filter((e) => (!f.rel || e.related_party) && (!t || [...e.names, ...e.vpas, ...e.ifscs].some((x) => x.toLowerCase().includes(t)))); body.appendChild(h("p", { class: "small mute", text: `${rows.length} of ${E.entities.length} entities. In/Out are from the entity's side: In = money paid by case accounts to it; Out = money received by case accounts from it.` })); body.appendChild(table(rows.slice(0, 500))); };
    q.oninput = () => { f.q = q.value; draw(); }; rel.onchange = () => { f.rel = rel.checked; draw(); };
    host.appendChild(h("div", { class: "filters" }, h("label", {}, "Search", q), h("label", { class: "chk" }, rel, "Related parties only")));
    host.appendChild(body); draw();
  } else if (tab === "common") {
    host.appendChild(h("p", { class: "small mute", text: "Entities that appear in two or more case accounts, most accounts first, then by value." }));
    const rows = E.common.map((id) => byId.get(id)).filter(Boolean);
    host.appendChild(rows.length ? table(rows) : h("div", { class: "card", text: "No entity appears in more than one case account." }));
  } else if (tab === "merge") {
    host.appendChild(h("p", { class: "small mute", text: "Possible duplicates. Accept = treat both keys as one entity in the map and rankings; Reject = keep apart. Nothing is merged until you decide." }));
    if (!E.proposals.length) host.appendChild(h("div", { class: "card", text: "No merge proposals." }));
    for (const p of E.proposals) {
      const note = h("input", { type: "text", placeholder: "Note (why)" });
      const msg = h("span", { class: "small" });
      const decide = async (decision) => {
        msg.textContent = "saving\u2026";
        try {
          const r = await apiPost("/api/decision/merge", { proposal_id: p.id, keys: p.keys, decision, note: note.value }, "application/json");
          if (!r.ok) throw new Error((r.errors || ["rejected"]).join(", "));
          invalidate(); clear($view); await viewEntities("merge");
        } catch (e) { msg.textContent = "Not saved: " + e.message; }
      };
      const cls = p.status === "accepted" ? "b-ok" : p.status === "rejected" ? "b-break" : "b-unchecked";
      host.appendChild(h("div", { class: "card hit" },
        h("p", {}, h("b", { text: proposalLabel(p.id) + " \u2014 " + (p.names.join("  \u2194  ") || p.keys.map(partyLabel).join(" \u2194 ")) }), "  ", h("span", { class: "badge " + cls, title: p.status, text: lbl(p.status) }), " ", h("span", { class: "badge b-unchecked", title: p.reason, text: lbl(p.reason) }), " ", h("span", { class: "small mute", text: "score " + Number(p.score).toFixed(2) })),
        h("p", { class: "small", text: proposalLabel(p.id) + ":   " + p.keys.map(partyLabel).join("   \u2194   ") }),
        h("div", { class: "filters" }, h("label", {}, "Note", note),
          h("button", { class: "btn", onclick: () => decide("accepted"), text: "Accept merge" }), h("button", { class: "btn", onclick: () => decide("rejected"), text: "Reject" }),
          p.status !== "proposed" ? h("button", { class: "btn", onclick: () => decide("proposed"), text: "Undo (back to proposed)" }) : null, msg)));
    }
  } else {
    await relGraph(host, E, m);
  }
}

async function relGraph(host, E, m) {
  host.appendChild(h("p", { class: "small mute", text: "Case accounts (squares) and entities (circles). Solid = money transfer between accounts; dashed = shared counterparty; dotted = declared link from case inputs. Drag to pan, wheel to zoom." }));
  const nodes = new Map();
  const entLabel = new Map(E.entities.map((e) => [e.id, e.names[0] || e.vpas[0] || partyLabel(e.id)]));
  const nodeFor = (id) => {
    if (nodes.has(id)) return;
    if (m.has(id)) nodes.set(id, { id, label: acctName(m, id), kind: "acct" });
    else if (entLabel.has(id)) nodes.set(id, { id, label: entLabel.get(id), kind: "ent" });
    else nodes.set(id, { id, label: partyLabel(id), kind: "ext" });
  };
  const links = E.links;
  if (!links.length) { host.appendChild(h("div", { class: "card", text: "No relationships to draw yet." })); return; }
  for (const l of links) { nodeFor(l.a); nodeFor(l.b); }
  const ids = [...nodes.keys()];
  const pos = forceLayout(ids, links.map((l) => ({ a: l.a, b: l.b, w: l.paise / 100 || 1 })), null);
  const svg = s("svg", { class: "map", width: "100%", height: "520" }), vp = s("g");
  svg.appendChild(s("defs", {}, s("marker", { id: "arrR", viewBox: "0 0 10 10", refX: "9", refY: "5", markerWidth: "6", markerHeight: "6", orient: "auto" }, s("path", { d: "M0,0 L10,5 L0,10 z", class: "arrow" }))));
  svg.appendChild(vp);
  const gE = s("g"), gN = s("g"); vp.appendChild(gE); vp.appendChild(gN);
  const panel = h("div", { class: "small mute", text: "Click a link or node for details." });
  for (const l of links) {
    const a = pos[l.a], b = pos[l.b]; if (!a || !b) continue;
    const dx = b.x - a.x, dy = b.y - a.y, d = Math.sqrt(dx * dx + dy * dy) || 1, ux = dx / d, uy = dy / d, r = 14;
    const x1 = a.x + ux * r, y1 = a.y + uy * r, x2 = b.x - ux * (r + 3), y2 = b.y - uy * (r + 3);
    const info = `${l.kind}${l.relation ? " (" + l.relation + ")" : ""}: ${nodes.get(l.a).label} \u2194 ${nodes.get(l.b).label}  \u00b7 count ${l.count}` + (l.paise ? " \u00b7 " + inr(l.paise) : "") + (l.source ? " \u00b7 source: " + l.source : "");
    const w = 1 + Math.min(5, Math.log10(1 + (l.paise || 0) / 100) / 1.5);
    gE.appendChild(s("line", { x1, y1, x2, y2, class: "rl rl-" + l.kind, "stroke-width": w.toFixed(1), "marker-end": l.kind === "transfer" ? "url(#arrR)" : null }));
    gE.appendChild(s("line", { x1, y1, x2, y2, class: "edgehit", "stroke-width": 10, onclick: () => { if (!svg.dataset.justDragged) panel.textContent = info; } }, s("title", { text: info })));
  }
  for (const n of nodes.values()) {
    const p = pos[n.id], cls = "node " + (n.kind === "acct" ? "n-acct" : n.kind === "ent" ? "n-cp" : "n-ent");
    const shape = n.kind === "acct" ? s("rect", { x: p.x - 16, y: p.y - 11, width: 32, height: 22, rx: 4, class: cls }) : s("circle", { cx: p.x, cy: p.y, r: 10, class: cls });
    shape.onclick = () => { if (!svg.dataset.justDragged) panel.textContent = `${n.kind === "acct" ? "Case account" : n.kind === "ent" ? "Entity" : "Declared party"}: ${n.label}`; };
    gN.appendChild(shape);
    gN.appendChild(s("text", { x: p.x, y: p.y + 24, class: "lbl", "text-anchor": "middle", text: n.label.length > 22 ? n.label.slice(0, 21) + "\u2026" : n.label }));
  }
  host.appendChild(h("div", { class: "mapwrap" }, svg));
  host.appendChild(panel);
  const bounds = () => { let x0 = 1e9, y0 = 1e9, x1 = -1e9, y1 = -1e9; for (const id of ids) { const p = pos[id]; x0 = Math.min(x0, p.x); y0 = Math.min(y0, p.y); x1 = Math.max(x1, p.x); y1 = Math.max(y1, p.y); } return { x: x0, y: y0, w: x1 - x0, h: y1 - y0 }; };
  panZoomAttach(svg, vp, bounds, 900, 520).fit();
}

// ================================================================== 3. Data sources
const INPUT_HELP = {
  related_parties: "Case intelligence: people and firms already known to be related to the account holder (family, partners, own firms).",
  declared_income: "Tax records: income declared per account and financial year, to compare with credits.",
  entity_links: "Corporate data / tax / case intelligence: links between parties (director_of, partner_of, owner_of, family, employee, same_address ...).",
};
async function viewSources() {
  const { S, m } = await accountMap();
  $view.appendChild(h("h1", { text: "Data Sources" }));
  $view.appendChild(h("div", { class: "notice", text: "What the analysis is built from: bank statements (with their reconciliation result) and case inputs you supply. Gaps in coverage are shown in red \u2014 money may have moved in periods no statement covers." }));
  $view.appendChild(h("h2", { text: "Statements" }));
  $view.appendChild(h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["Statement file", "Account", "Bank", "Period", "Txns", "Verdict", "Reconciliation"].map((t, i) => h("th", { class: i === 4 ? "num" : "", text: t })))),
    h("tbody", {}, S.statements.map((x) => h("tr", { class: "clickable", onclick: () => go("#/doc/" + x.doc_id) }, h("td", { title: docSubOf(x.doc_id) }, h("div", { text: docFile(x.doc_id) }), h("div", { class: "small mute", text: docSubOf(x.doc_id) })), h("td", { text: acctLabel(x.account_key) }), h("td", { text: x.bank || DASH }),
      h("td", { class: "mono", text: x.period && x.period.from ? x.period.from + " to " + x.period.to : DASH }), h("td", { class: "num", text: x.n_txns }),
      h("td", {}, h("span", { class: "badge " + (x.verdict === "ok" ? "b-ok" : "b-review"), title: x.verdict || "", text: lbl(x.verdict) || DASH })), h("td", {}, badgeRecon(x.reconciliation))))))));

  $view.appendChild(h("h2", { text: "Coverage per account" }));
  const all = S.accounts.flatMap((a) => a.coverage.flatMap((c) => [c.from, c.to])).sort();
  if (all.length) {
    const t0 = Date.parse(all[0]), t1 = Date.parse(all[all.length - 1]) + 86400000, span = Math.max(t1 - t0, 86400000);
    const pct = (d, end) => ((Date.parse(d) + (end ? 86400000 : 0) - t0) / span) * 100;
    const seg = (cls, a, b, title) => { const e = h("div", { class: "seg " + cls, title }); e.style.left = pct(a, false).toFixed(3) + "%"; e.style.width = Math.max(0.4, pct(b, true) - pct(a, false)).toFixed(3) + "%"; return e; };
    const rows = S.accounts.map((a) => h("div", { class: "covrow" },
      h("div", { class: "covlbl", text: acctLabel(a.account_key) + "  (" + a.statements + " stmt)" }),
      h("div", { class: "covbar" }, a.coverage.map((c) => seg("seg-cov", c.from, c.to, `${docFile(c.doc_id)}: ${c.from} to ${c.to}`)), a.gaps.map((g) => seg("seg-gap", g.from, g.to, `GAP ${g.from} to ${g.to} (${g.days} days)`)), a.overlaps.map((o) => seg("seg-ovl", o.from, o.to, `overlap ${o.from} to ${o.to}`))),
      h("div", { class: "small" }, a.gaps.length ? h("span", { class: "badge b-break", text: a.gaps.length + " gap(s): " + a.gaps.map((g) => `${g.from} to ${g.to} (${g.days}d)`).join("; ") }) : h("span", { class: "badge b-ok", text: "no gaps" }), " ",
        a.overlaps.length ? h("span", { class: "badge b-review", text: a.overlaps.length + " overlap(s)" }) : null, " ",
        a.duplicate_txns ? h("span", { class: "badge b-review", text: a.duplicate_txns + " duplicate txn(s)" }) : h("span", { class: "badge b-unchecked", text: "0 duplicates" }))));
    $view.appendChild(h("div", { class: "card" }, h("p", { class: "small mute", text: `Time axis ${all[0]} to ${all[all.length - 1]}. Blue = covered by a statement, red = gap, amber = overlapping statements.` }), rows));
  } else $view.appendChild(h("div", { class: "card", text: "No statement periods known." }));

  $view.appendChild(h("h2", { text: "Case inputs" }));
  $view.appendChild(h("p", { class: "small mute", text: "CSV files you provide. Each upload replaces the previous file of that kind. Stored locally; nothing leaves this machine." }));
  for (const kind of Object.keys(S.input_formats)) {
    const st = (S.inputs || {})[kind] || {}, fmt = S.input_formats[kind], help = (S.input_help || {})[kind] || INPUT_HELP[kind] || "";
    const ta = h("textarea", { rows: 4, placeholder: "Paste CSV here (header line first) or choose a file" });
    const file = h("input", { type: "file", accept: ".csv,text/csv,text/plain" });
    file.onchange = () => { const f = file.files[0]; if (!f) return; if (f.size > 1048576) { res.textContent = "File is over 1 MB."; return; } const r = new FileReader(); r.onload = () => { ta.value = String(r.result); }; r.readAsText(f); };
    const res = h("div", { class: "small" });
    const send = h("button", { class: "btn", text: "Upload", onclick: async () => {
      clear(res); res.textContent = "uploading\u2026";
      try {
        const r = await apiPost("/api/inputs/" + kind, ta.value, "text/csv");
        clear(res);
        res.appendChild(h("p", {}, h("span", { class: "badge " + (r.ok ? "b-ok" : "b-break"), text: r.ok ? "saved" : "not saved" }), "  rows accepted: " + r.rows));
        if ((r.errors || []).length) res.appendChild(h("ul", { class: "small mono" }, r.errors.map((e) => h("li", { text: humanizeLine(e) }))));
        invalidate();
      } catch (e) { res.textContent = "Upload failed: " + e.message; }
    } });
    $view.appendChild(h("div", { class: "card" },
      h("p", {}, h("b", { text: kind }), "  ", h("span", { class: "badge " + (st.rows ? "b-ok" : "b-unchecked"), text: st.rows ? st.rows + " row(s)" + (st.updated ? ", updated " + st.updated : "") : "not provided" })),
      h("p", { class: "small", text: help }),
      h("p", { class: "small mute", text: "Expected header and one synthetic example row:" }), h("pre", { class: "mono small fmt", text: fmt }),
      ta, h("div", { class: "filters" }, h("label", {}, "or choose a file", file), send), res));
  }
}

// ================================================================== 4. Alerts & risk
async function viewRisk() {
  const [R, { m }] = await Promise.all([api("/api/risk"), accountMap()]);
  $view.appendChild(h("h1", { text: "Alerts & Risk" }));
  $view.appendChild(h("div", { class: "banner notice-strong" }, h("b", { text: "Prioritisation aid for CA review \u2014 not a risk verdict or finding" })));
  $view.appendChild(h("p", { class: "small", text: "Score weights used: " + Object.entries(R.weights).map(([k, v]) => `${k.replace(/_/g, " ")} = ${v}`).join(";  ") + ".  Score of a hit = weight of its kind \u00d7 unverified factor (if its source could not be confirmed). A hit marked not_relevant no longer adds to the account score." }));

  $view.appendChild(h("h2", { text: "Ranked leads" }));
  const lab = (l) => l.kind === "account" ? acctName(m, l.id) : ((R.entities.find((e) => e.id === l.id) || {}).label || partyLabel(l.id));
  $view.appendChild(R.leads.length ? h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["#", "Kind", "Lead", "Score", "Why it ranks high"].map((t, i) => h("th", { class: i === 3 ? "num" : "", text: t })))),
    h("tbody", {}, R.leads.map((l) => h("tr", {}, h("td", { text: l.rank }), h("td", { text: l.kind === "account" ? "Account" : "Party" }), h("td", { text: lab(l) }), h("td", { class: "num", text: l.score == null ? "" : Number(l.score).toFixed(2) }), h("td", { class: "small", title: (l.why || []).join(", "), text: (l.why || []).map(ruleTitle).join("; ") }))))))
    : h("div", { class: "card", text: "No leads." }));

  $view.appendChild(h("h2", { text: "Accounts" }));
  $view.appendChild(h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["Account", "Score", "Flags", "Statutory", "Heuristic", "Balance breaks", "Open", "Explained", "Follow up", "Not relevant", "Most frequent flags"].map((t, i) => h("th", { class: i > 0 && i < 10 ? "num" : "", text: t })))),
    h("tbody", {}, R.accounts.map((a) => h("tr", {}, h("td", { text: acctLabel(a.account_key) }), h("td", { class: "num", text: Number(a.score).toFixed(2) }), h("td", { class: "num", text: a.hits }),
      h("td", { class: "num", text: a.by_kind.statutory || 0 }), h("td", { class: "num", text: a.by_kind.heuristic || 0 }), h("td", { class: "num", text: a.breaks }),
      ["open", "explained", "follow_up", "not_relevant"].map((k) => h("td", { class: "num", text: a.review_status[k] || 0 })), h("td", { class: "small", title: a.top_rules.join(", "), text: a.top_rules.map(ruleTitle).join("; ") })))))));

  $view.appendChild(h("h2", { text: "Entities ranked" }));
  $view.appendChild(R.entities.length ? h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["Entity", "Score", "Flags linked", "Case accounts"].map((t, i) => h("th", { class: i ? "num" : "", text: t })))),
    h("tbody", {}, R.entities.slice(0, 100).map((e) => h("tr", {}, h("td", { text: e.label || partyLabel(e.id) }), h("td", { class: "num", text: Number(e.score).toFixed(2) }), h("td", { class: "num", text: e.hits }), h("td", { class: "num", text: e.accounts })))))) : h("div", { class: "card", text: "No entity linked to a flag." }));

  $view.appendChild(h("h2", { text: "All flags (highest score first)" }));
  const f = state.riskFilter || (state.riskFilter = { acct: "", kind: "", st: "", unv: false, q: "", n: 100 });
  const sel = (label, key, opts) => { const el = h("select", {}, h("option", { value: "", text: "all" }), opts.map(([v, t]) => h("option", { value: v, text: t }))); el.value = f[key]; el.onchange = () => { f[key] = el.value; f.n = 100; draw(); }; return h("label", {}, label, el); };
  const q = h("input", { type: "text", placeholder: "flag / rule / text" }); q.value = f.q; q.oninput = () => { f.q = q.value; f.n = 100; draw(); };
  const unv = h("input", { type: "checkbox" }); unv.checked = f.unv; unv.onchange = () => { f.unv = unv.checked; f.n = 100; draw(); };
  $view.appendChild(h("div", { class: "filters" }, sel("Account", "acct", R.accounts.map((a) => [a.account_key, acctLabel(a.account_key)])), sel("Type", "kind", [["statutory", lbl("statutory")], ["heuristic", lbl("heuristic")]]),
    sel("Review status", "st", [["open", lbl("open")], ["explained", lbl("explained")], ["follow_up", lbl("follow_up")], ["not_relevant", lbl("not_relevant")]]), h("label", {}, "Search", q), h("label", { class: "chk" }, unv, "UNVERIFIED only")));
  const info = h("p", { class: "small mute" }), list = h("div"), more = h("button", { class: "btn", text: "Show more" });
  $view.appendChild(info); $view.appendChild(list); $view.appendChild(more);
  more.onclick = () => { f.n += 100; draw(); };
  function draw() {
    const t = f.q.toLowerCase();
    const rows = R.hits.filter((x) => (!f.acct || x.account_key === f.acct) && (!f.kind || x.rule_kind === f.kind) && (!f.st || ((x.decision || {}).status || "open") === f.st) && (!f.unv || x.verification !== "verified") && (!t || (hitLabel(x.hit_id) + " " + (x.message || "") + " " + (x.rule_title || "")).toLowerCase().includes(t)));
    info.textContent = `${rows.length} of ${R.hits.length} flags`;
    clear(list);
    for (const x of rows.slice(0, f.n)) list.appendChild(hitCard(x, m));
    more.classList.toggle("hidden", rows.length <= f.n);
  }
  draw();
}
function hitCard(x, m) {
  const unv = x.verification !== "verified", dec = x.decision;
  const stSel = h("select", {}, ["open", "explained", "follow_up", "not_relevant"].map((v) => h("option", { value: v, text: lbl(v) })));
  stSel.value = (dec && dec.status) || "open";
  const note = h("input", { type: "text", placeholder: "CA note" }); note.value = (dec && dec.note) || "";
  const msg = h("span", { class: "small" });
  const save = h("button", { class: "btn", text: "Save decision", onclick: async () => {
    msg.textContent = "saving\u2026";
    try {
      const r = await apiPost("/api/decision/flag", { hit_id: x.hit_id, status: stSel.value, note: note.value }, "application/json");
      if (!r.ok) throw new Error((r.errors || ["rejected"]).join(", "));
      msg.textContent = "saved"; invalidate(); x.decision = { status: stSel.value, note: note.value, ts: "just now" };
    } catch (e) { msg.textContent = "Not saved: " + e.message; }
  } });
  return h("div", { class: "card hit" + (unv ? " unv" : "") },
    h("p", {}, h("b", { text: hitLabel(x.hit_id) }), x.rule_title ? " " : "", h("span", { class: "badge b-unchecked", title: x.rule_kind || "", text: lbl(x.rule_kind) || "?" }), " ",
      h("span", { class: "badge " + (unv ? "b-unverified" : "b-ok"), text: unv ? "NOT VERIFIED" : "Verified" }), " ", h("span", { class: "badge b-review", text: "score " + Number(x.score).toFixed(2) }), " ",
      dec ? h("span", { class: "badge b-unchecked", text: "decision: " + lbl(dec.status).toLowerCase() + (dec.ts ? " (" + dec.ts + ")" : "") }) : h("span", { class: "badge b-unchecked", text: "decision: open" })),
    h("p", { class: "small mute", text: "Flag for CA review, not a finding." }),
    h("p", { text: x.message || "" }),
    h("p", { class: "small" }, h("b", { text: "Source law: " }), x.source_law || DASH, h("br"), x.applicable_act ? [h("b", { text: "Applicable act: " }), x.applicable_act, h("br")] : null,
      h("b", { text: "Source (text only, app is offline): " }), h("span", { class: "mono", text: x.source_url || DASH }), x.accessed ? "   accessed " + x.accessed : ""),
    h("p", { class: "small mono", text: `Account: ${acctLabel(x.account_key)}   Window: ${x.window ? x.window.from + " to " + x.window.to : DASH}   Details: ${valuesText(x.values)}` }),
    h("p", { class: "small" }, h("b", { text: "Linked transactions: " }), txnLinks(x.txn_ids, 10)),
    h("div", { class: "filters" }, h("label", {}, "Review status", stSel), h("label", {}, "Note", note), save, msg));
}

// ================================================================== 5. Reports (timeline per account)
async function viewReports(acctKey) {
  const { S, m } = await accountMap();
  $view.appendChild(h("h1", { text: "Reports" }));
  $view.appendChild(h("div", { class: "notice", text: "Timeline per account and printable case summaries. Every flag in the PDFs cites its rule and source transactions. " + FLAG_NOTE }));
  if (!S.accounts.length) { $view.appendChild(h("div", { class: "card", text: "No accounts yet." })); return; }
  const key = acctKey || S.accounts[0].account_key;
  const sel = h("select", {}, S.accounts.map((a) => h("option", { value: a.account_key, text: acctLabel(a.account_key) })));
  sel.value = key; sel.onchange = () => go("#/reports/" + sel.value);
  $view.appendChild(h("div", { class: "filters" }, h("label", {}, "Account", sel),
    h("a", { class: "btn", href: "/api/report/" + key + ".pdf" + (state.redact ? "?redact=1" : ""), download: state.redact ? "account_summary_redacted.pdf" : "account_summary.pdf", text: "Download account case summary (PDF)" }),
    h("a", { class: "btn", href: "/api/report/case.pdf" + (state.redact ? "?redact=1" : ""), download: state.redact ? "case_summary_redacted.pdf" : "case_summary.pdf", text: "Download whole-case summary (PDF)" })));
  $view.appendChild(h("div", { class: "card" }, h("p", {}, h("b", { text: "Excel / CSV downloads  " })),
    h("p", {}, "Transactions of this account: ", exportButtons("transactions", { account: key })),
    h("p", {}, "Transactions of all accounts: ", exportButtons("transactions", {})),
    h("p", {}, "All flags (with law, source and CA decision): ", exportButtons("flags", {}))));
  if (state.redact) $view.appendChild(h("div", { class: "banner", text: "Redaction is on: downloaded PDFs are redacted copies." }));
  const T = await api("/api/timeline/" + key);
  $view.appendChild(h("h2", { text: "Daily credits / debits, cash and balance" }));
  if (!T.days.length) { $view.appendChild(h("div", { class: "card", text: "No dated transactions." })); return; }
  $view.appendChild(h("p", { class: "legend small" }, ...[["lg-cr", "credits"], ["lg-dr", "debits"], ["lg-cash", "cash (overlay)"], ["lg-bal", "end-of-day balance"], ["lg-ev-flag", "flagged"], ["lg-ev-break", "balance break"], ["lg-ev-xfer", "transfer link"], ["lg-ev-cash", "large cash"], ["lg-ev-large", "large amount"]].map(([c, t]) => h("span", { class: "lg " + c, text: t }))));
  timelineChart(T);
  $view.appendChild(h("h2", { text: "Monthly" }));
  $view.appendChild(h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["Month", "Txns", "Credits", "Debits", "Cash in", "Cash out"].map((t, i) => h("th", { class: i ? "num" : "", text: t })))),
    h("tbody", {}, T.monthly.map((x) => h("tr", {}, h("td", { class: "mono", text: x.month }), h("td", { class: "num", text: x.n }), h("td", { class: "num", text: inr(x.credits_paise) }), h("td", { class: "num", text: inr(x.debits_paise) }), h("td", { class: "num", text: inr(x.cash_in_paise) }), h("td", { class: "num", text: inr(x.cash_out_paise) })))))));
  $view.appendChild(h("h2", { text: "Events (click to open the statement row)" }));
  $view.appendChild(h("div", { class: "scroll small" }, h("table", {}, h("thead", {}, h("tr", {}, ["Date", "Kind", "Direction", "Amount", "Rules", ""].map((t, i) => h("th", { class: i === 3 ? "num" : "", text: t })))),
    h("tbody", {}, T.events.map((e) => h("tr", { class: "clickable", onclick: () => go(`#/doc/${docOfTxn(e.txn_id)}/txns/${e.txn_id}`) }, h("td", { class: "mono", text: e.date }), h("td", {}, h("span", { class: "badge b-unchecked", text: ((e.kinds || [e.kind]).map(lbl).join(", ")) })), h("td", { text: lbl(e.direction) }), h("td", { class: "num", text: inr(e.amount_paise) }), h("td", { class: "small", title: (e.rule_ids || []).join(", "), text: (e.rule_ids || []).map(ruleTitle).join("; ") }), h("td", { text: "open row" })))))));
}

function timelineChart(T) {
  const days = T.days, W = 1100, H = 340, L = 70, R = 70, Tp = 34, Bt = 34, pw = W - L - R, ph = H - Tp - Bt;
  const d0 = Date.parse(days[0].date), d1 = Date.parse(days[days.length - 1].date), DAY = 86400000, span = Math.max((d1 - d0) / DAY + 1, 1);
  const x = (d) => L + ((Date.parse(d) - d0) / DAY + 0.5) * (pw / span);
  const bw = Math.max(2, Math.min(18, (pw / span) * 0.7));
  const maxMove = Math.max(1, ...days.map((d) => Math.max(d.credits_paise, d.debits_paise))), mid = Tp + ph / 2, half = ph / 2 - 4;
  const bals = days.map((d) => d.end_balance_paise).filter((b) => b !== null && b !== undefined);
  const bmin = Math.min(0, ...bals), bmax = Math.max(1, ...bals), by = (b) => Tp + ph - ((b - bmin) / (bmax - bmin || 1)) * ph;
  const svg = s("svg", { class: "chart", viewBox: `0 0 ${W} ${H}`, width: "100%" });
  svg.appendChild(s("line", { x1: L, x2: W - R, y1: mid, y2: mid, class: "axis" }));
  svg.appendChild(s("text", { x: L - 6, y: mid + 4, class: "tick", "text-anchor": "end", text: "0" }));
  svg.appendChild(s("text", { x: L - 6, y: Tp + 8, class: "tick", "text-anchor": "end", text: inrShort(maxMove) }));
  svg.appendChild(s("text", { x: L - 6, y: Tp + ph, class: "tick", "text-anchor": "end", text: inrShort(maxMove) + " dr" }));
  svg.appendChild(s("text", { x: W - R + 6, y: by(bmax) + 4, class: "tick bal", text: inrShort(bmax) }));
  svg.appendChild(s("text", { x: W - R + 6, y: by(bmin) + 4, class: "tick bal", text: inrShort(bmin) }));
  // month ticks
  const seen = new Set();
  for (let t = d0; t <= d1; t += DAY) { const ds = new Date(t).toISOString().slice(0, 10); if (ds.endsWith("-01") || t === d0) { if (!seen.has(ds)) { seen.add(ds); const xx = x(ds); svg.appendChild(s("line", { x1: xx, x2: xx, y1: Tp, y2: Tp + ph, class: "grid" })); svg.appendChild(s("text", { x: xx, y: H - 12, class: "tick", "text-anchor": "middle", text: ds })); } } }
  for (const d of days) {
    const xx = x(d.date), hc = (d.credits_paise / maxMove) * half, hd = (d.debits_paise / maxMove) * half;
    const tip = `${d.date}: credits ${inr(d.credits_paise)}, debits ${inr(d.debits_paise)}, cash in ${inr(d.cash_in_paise)}, cash out ${inr(d.cash_out_paise)}, balance ${inr(d.end_balance_paise)}, ${d.n} txn(s)`;
    if (hc > 0) svg.appendChild(s("rect", { x: xx - bw / 2, y: mid - hc, width: bw, height: hc, class: "bar-cr" }, s("title", { text: tip })));
    if (hd > 0) svg.appendChild(s("rect", { x: xx - bw / 2, y: mid, width: bw, height: hd, class: "bar-dr" }, s("title", { text: tip })));
    const ci = (d.cash_in_paise / maxMove) * half, co = (d.cash_out_paise / maxMove) * half;
    if (ci > 0) svg.appendChild(s("rect", { x: xx - bw / 4, y: mid - ci, width: bw / 2, height: ci, class: "bar-cash" }));
    if (co > 0) svg.appendChild(s("rect", { x: xx - bw / 4, y: mid, width: bw / 2, height: co, class: "bar-cash" }));
  }
  const pts = days.filter((d) => d.end_balance_paise !== null && d.end_balance_paise !== undefined).map((d) => `${x(d.date).toFixed(1)},${by(d.end_balance_paise).toFixed(1)}`);
  if (pts.length) svg.appendChild(s("polyline", { points: pts.join(" "), class: "balline" }));
  const row = {}; let r = 0;
  for (const ev of T.events) {
    const k = ev.kind, xx = x(ev.date); row[ev.date] = (row[ev.date] || 0) + 1;
    const yy = 10 + ((row[ev.date] - 1) % 3) * 8;
    const tip = `${ev.date} ${(ev.kinds || [k]).map(lbl).join(", ")} ${inr(ev.amount_paise)} ${(ev.rule_ids || []).map(ruleTitle).join("; ")}`;
    svg.appendChild(s("circle", { cx: xx, cy: yy, r: 4, class: "ev ev-" + k, onclick: () => go(`#/doc/${docOfTxn(ev.txn_id)}/txns/${ev.txn_id}`) }, s("title", { text: tip })));
    r++;
  }
  $view.appendChild(h("div", { class: "card" }, svg, h("p", { class: "small mute", text: `${days.length} day(s) with activity, ${T.events.length} event marker(s). Bars up = credits, bars down = debits; narrow dark bar = cash; line = end-of-day balance (right axis). Click a dot to open the row.` })));
}
function inrShort(p) {
  const r = p / 100, a = Math.abs(r), sg = r < 0 ? "-" : "";
  if (a >= 1e7) return sg + RUPEE + (a / 1e7).toFixed(2) + " Cr";
  if (a >= 1e5) return sg + RUPEE + (a / 1e5).toFixed(2) + " L";
  if (a >= 1e3) return sg + RUPEE + (a / 1e3).toFixed(1) + " K";
  return sg + RUPEE + Math.round(a);
}
