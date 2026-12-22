"use strict";
// Page 1: Fund Flow Map. Own deterministic force layout + SVG; no libraries. Text only via textContent.
const SVGNS = "http://www.w3.org/2000/svg";
function s(tag, attrs, ...kids) {
  const el = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "text") el.textContent = v;
    else if (k.startsWith("on") && typeof v === "function") el[k] = v;
    else el.setAttribute(k, v);
  }
  for (const kid of kids.flat()) if (kid) el.appendChild(kid);
  return el;
}
function mulberry32(a) {
  return function () { a |= 0; a = (a + 0x6D2B79F5) | 0; let t = Math.imul(a ^ (a >>> 15), 1 | a); t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
}
function hashStr(str) { let x = 2166136261; for (let i = 0; i < str.length; i++) { x ^= str.charCodeAt(i); x = Math.imul(x, 16777619); } return x >>> 0; }

// Fruchterman-Reingold, deterministic (seeded); used by the Entities relationship graph.
function forceLayout(ids, edges, prev) {
  const n = ids.length, pos = {};
  if (!n) return pos;
  const side = Math.sqrt(n) * 130 + 300, k = Math.sqrt((side * side) / n) * 0.9;
  const sorted = [...ids].sort();
  const rng = mulberry32(hashStr(sorted.join("|")) ^ 12345);
  const X = new Float64Array(n), Y = new Float64Array(n), DX = new Float64Array(n), DY = new Float64Array(n);
  const idx = new Map(ids.map((id, i) => [id, i]));
  ids.forEach((id, i) => {
    const p = prev && prev[id];
    if (p) { X[i] = p.x; Y[i] = p.y; } else {
      const j = sorted.indexOf(id), ang = (2 * Math.PI * j) / n + rng() * 0.5, r = side / 3 * (0.4 + rng() * 0.6);
      X[i] = side / 2 + Math.cos(ang) * r; Y[i] = side / 2 + Math.sin(ang) * r;
    }
  });
  const E = edges.map((e) => [idx.get(e.a), idx.get(e.b), Math.min(3, 1 + Math.log10(1 + (e.w || 1)) / 3)]).filter((e) => e[0] !== undefined && e[1] !== undefined && e[0] !== e[1]);
  const iters = n > 300 ? 90 : n > 120 ? 160 : 260;
  let temp = side / 8;
  for (let it = 0; it < iters; it++) {
    DX.fill(0); DY.fill(0);
    for (let i = 0; i < n; i++) for (let j = i + 1; j < n; j++) {
      let dx = X[i] - X[j], dy = Y[i] - Y[j], d2 = dx * dx + dy * dy;
      if (d2 < 0.01) { dx = rng() - 0.5; dy = rng() - 0.5; d2 = dx * dx + dy * dy + 0.01; }
      const d = Math.sqrt(d2), f = (k * k) / d / d;
      DX[i] += dx * f; DY[i] += dy * f; DX[j] -= dx * f; DY[j] -= dy * f;
    }
    for (const [a, b, w] of E) {
      const dx = X[a] - X[b], dy = Y[a] - Y[b], d = Math.sqrt(dx * dx + dy * dy) || 0.01, f = (d * d) / k * w / d;
      DX[a] -= dx * f; DY[a] -= dy * f; DX[b] += dx * f; DY[b] += dy * f;
    }
    for (let i = 0; i < n; i++) {
      DX[i] += (side / 2 - X[i]) * 0.02; DY[i] += (side / 2 - Y[i]) * 0.02;
      const d = Math.sqrt(DX[i] * DX[i] + DY[i] * DY[i]) || 0.01, m = Math.min(d, temp);
      X[i] += (DX[i] / d) * m; Y[i] += (DY[i] / d) * m;
    }
    temp *= 1 - 1 / (iters + 1);
  }
  ids.forEach((id, i) => { pos[id] = { x: X[i], y: Y[i] }; });
  return pos;
}

// Column layout ("Sankey-like"), deterministic and readable:
//   left  = counterparties that PAID money into case accounts
//   middle= case accounts, in columns ordered by account-to-account transfers (who pays whom)
//   right = counterparties that RECEIVED money from case accounts
// A counterparty that both pays and receives appears on both sides (two boxes, same entity).
// Only the top TOP_N parties per side are drawn; the rest are summed into one "Other ..." box.
const TOP_N = 12;
function flowLayout(edges, nodeById) {
  const isAcct = (id) => !!(nodeById.get(id) || {}).case_account;
  const accts = new Set(), inV = new Map(), outV = new Map(), acctVol = new Map();
  const add = (m, k, v) => m.set(k, (m.get(k) || 0) + v);
  for (const e of edges) {
    if (isAcct(e.source)) { accts.add(e.source); add(acctVol, e.source, e.paise); }
    if (isAcct(e.target)) { accts.add(e.target); add(acctVol, e.target, e.paise); }
    if (!isAcct(e.source) && isAcct(e.target)) add(inV, e.source, e.paise);
    if (isAcct(e.source) && !isAcct(e.target)) add(outV, e.target, e.paise);
  }
  // account columns: longest path over account->account edges (cycles broken by DFS order)
  const succ = new Map(), indeg = new Map([...accts].map((a) => [a, 0]));
  for (const e of edges) if (isAcct(e.source) && isAcct(e.target) && e.source !== e.target) {
    if (!succ.has(e.source)) succ.set(e.source, new Set()); succ.get(e.source).add(e.target);
  }
  const col = new Map(), state = new Map();
  const order = [...accts].sort((p, q) => (acctVol.get(q) || 0) - (acctVol.get(p) || 0));
  const back = new Set();
  const dfs = (u) => { state.set(u, 1); for (const v of succ.get(u) || []) { if (state.get(v) === 1) back.add(u + "\u0001" + v); else if (!state.get(v)) dfs(v); } state.set(u, 2); };
  for (const a of order) if (!state.get(a)) dfs(a);
  for (const [u, vs] of succ) for (const v of vs) if (!back.has(u + "\u0001" + v)) indeg.set(v, indeg.get(v) + 1);
  const q = order.filter((a) => indeg.get(a) === 0); for (const a of q) col.set(a, 0);
  while (q.length) { const u = q.shift(); for (const v of succ.get(u) || []) { if (back.has(u + "\u0001" + v)) continue; col.set(v, Math.max(col.get(v) || 0, col.get(u) + 1)); indeg.set(v, indeg.get(v) - 1); if (indeg.get(v) === 0) q.push(v); } }
  for (const a of order) if (!col.has(a)) col.set(a, 0);
  const nAcctCols = Math.max(1, ...[...col.values()].map((c) => c + 1));
  // sides: top N + "Other"
  const side = (m, kind) => {
    const all = [...m.entries()].sort((p, q) => q[1] - p[1]);
    const top = all.slice(0, TOP_N).map(([id, v]) => ({ key: kind + ":" + id, id, v, kind }));
    const rest = all.slice(TOP_N);
    if (rest.length) top.push({ key: kind + ":other", id: null, v: rest.reduce((t, x) => t + x[1], 0), kind, other: rest.map((x) => x[0]) });
    return top;
  };
  const left = side(inV, "in"), right = side(outV, "out");
  const COLW = 240, GAP = 16, AGAP = 52, MINH = 26, X0 = 0;
  const xLeft = X0, xAcct = (c) => X0 + COLW * (1 + c), xRight = X0 + COLW * (1 + nAcctCols);
  const total = Math.max(1, ...[left, right].map((l) => l.reduce((t, x) => t + x.v, 0)), [...acctVol.values()].reduce((t, v) => t + v, 0) / 2);
  const H = Math.max(520, 34 * Math.max(left.length, right.length, accts.size * 2) + 200);
  const scale = (H - GAP * 14) / total;
  const hOf = (v) => Math.max(MINH, v * scale);
  const boxes = new Map();     // key -> {key, id, x, y, w, h, v, kind, other}
  const stack = (list, x, gap) => { let y = 0; for (const b of list) { const hh = hOf(b.v); boxes.set(b.key, { ...b, x, y, w: 16, h: hh }); y += hh + (gap || GAP); } return y; };
  const hL = stack(left, xLeft), hR = stack(right, xRight);
  // accounts per column, ordered by the average position of their counterparties (fewer crossings)
  const cols = [];
  for (const a of order) { const c = col.get(a); (cols[c] = cols[c] || []).push(a); }
  const ypos = (key) => { const b = boxes.get(key); return b ? b.y + b.h / 2 : null; };
  let hA = 0;
  cols.forEach((list, c) => {
    const bary = (a) => { let t = 0, n = 0; for (const e of edges) { const k = e.target === a ? "in:" + e.source : e.source === a ? "out:" + e.target : null; const y = k && ypos(k); if (y !== null && y !== undefined && k) { t += y * e.paise; n += e.paise; } } return n ? t / n : 0; };
    list.sort((p, q) => bary(p) - bary(q));
    const items = list.map((a) => ({ key: "acct:" + a, id: a, v: (acctVol.get(a) || 0) / 2, kind: "acct" }));
    hA = Math.max(hA, stack(items, xAcct(c), AGAP));
  });
  // centre each column vertically
  const maxH = Math.max(hL, hR, hA);
  const centre = (prefix, colX) => { const bs = [...boxes.values()].filter((b) => b.kind === prefix && (colX === undefined || b.x === colX)); const hh = bs.reduce((t, b) => Math.max(t, b.y + b.h), 0); const off = (maxH - hh) / 2; for (const b of bs) b.y += off; };
  centre("in"); centre("out"); cols.forEach((_, c) => centre("acct", xAcct(c)));
  for (const b of boxes.values()) if (b.kind === "acct") { b.w = 22; b.y += 24; }
  return { boxes, nAcctCols, width: xRight + 14, height: maxH, xLeft, xRight, xAcct, COLW };
}

// one pair of window listeners for all pan/zoom surfaces
let pzDrag = null;
window.addEventListener("mousemove", (ev) => {
  if (!pzDrag) return;
  const dx = ev.clientX - pzDrag.x, dy = ev.clientY - pzDrag.y, st = pzDrag.st;
  if (Math.abs(dx) + Math.abs(dy) > 3) pzDrag.moved = true;
  if (pzDrag.moved) { st.view.x = pzDrag.vx + dx; st.view.y = pzDrag.vy + dy; st.apply(); }
});
window.addEventListener("mouseup", () => {
  if (pzDrag && pzDrag.moved) { const el = pzDrag.el; el.dataset.justDragged = "1"; setTimeout(() => { delete el.dataset.justDragged; }, 0); }
  pzDrag = null;
});
// pan (drag) + zoom (wheel) for an <svg> whose content is in group vp. Returns {fit(), set(view)}.
function panZoomAttach(svgEl, vp, getBounds, W0, H0) {
  if (!svgEl.__pz) {
    const st = svgEl.__pz = { vp, getBounds, view: { x: 0, y: 0, k: 1 } };
    st.apply = () => st.vp.setAttribute("transform", `translate(${st.view.x} ${st.view.y}) scale(${st.view.k})`);
    svgEl.addEventListener("wheel", (ev) => {
      ev.preventDefault();
      const r = svgEl.getBoundingClientRect(), mx = ev.clientX - r.left, my = ev.clientY - r.top, v = st.view;
      const nk = Math.max(0.05, Math.min(12, v.k * (ev.deltaY < 0 ? 1.15 : 1 / 1.15)));
      v.x = mx - ((mx - v.x) / v.k) * nk; v.y = my - ((my - v.y) / v.k) * nk; v.k = nk; st.apply();
    }, { passive: false });
    svgEl.addEventListener("mousedown", (ev) => { pzDrag = { st, el: svgEl, x: ev.clientX, y: ev.clientY, vx: st.view.x, vy: st.view.y, moved: false }; });
  }
  const st = svgEl.__pz; st.vp = vp; st.getBounds = getBounds;
  return {
    fit() {
      const b = st.getBounds(); if (!b) return;
      const r = svgEl.getBoundingClientRect(), W = r.width || W0 || 900, H = r.height || H0 || 560, pad = 50;
      const k = Math.min((W - 2 * pad) / Math.max(b.w, 1), (H - 2 * pad) / Math.max(b.h, 1), 2.5);
      st.view = { k, x: (W - b.w * k) / 2 - b.x * k, y: (H - b.h * k) / 2 - b.y * k }; svgEl.__view = st.view; st.apply();
    },
    set(v) { st.view = v; st.apply(); },
  };
}

// ------------------------------------------------------------------ the page
const mapState = { mode: "timeline", tlSel: null, tlAll: true, tlExt: true, from: "", to: "", amin: "", amax: "", chOff: new Set(), flagged: false, circ: false, lay: false, pick: null,
  traceTxns: new Set(), pos: {}, posSig: "" };
let mapRedraw = null;

async function viewFlowMap() {
  const [G, rh] = await Promise.all([api("/api/graph"), api("/api/rule_hits").catch(() => ({ hits: [] }))]);
  const nodeById = new Map(G.nodes.map((n) => [n.id, n.case_account ? { ...n, label: acctLabel(n.id, true), masked: null } : n]));   // readable account names (copy; cached data untouched)
  const flaggedTx = new Set();
  for (const x of rh.hits || []) for (const t of x.txn_ids || []) flaggedTx.add(t);
  for (const f of G.flows) if (f.flagged) flaggedTx.add(f.txn_id);
  const creditOf = new Map((G.transfer_links || []).map((l) => [l.debit_txn, l.credit_txn]));
  const setOf = (items) => { const st = new Set(); for (const it of items) for (const t of it.txn_ids) { st.add(t); if (creditOf.has(t)) st.add(creditOf.get(t)); } return st; };
  const allCirc = setOf(G.circular), allLay = setOf(G.layered);
  const channels = [...new Set(G.flows.map((f) => f.channel))].sort();
  const dates = G.flows.map((f) => f.date).filter(Boolean).sort();

  $view.appendChild(h("div", { class: "notice", text: "Money movement between the case accounts and their counterparties, drawn from the statements. Highlighted paths are candidates matched by amount and date \u2014 flags for CA review, not findings." }));
  const ui = h("div", { class: "filters" });
  const fin = (label, key, type, ph) => { const el = h("input", { type, placeholder: ph || label }); el.value = mapState[key]; el.oninput = el.onchange = () => { mapState[key] = el.value; draw(); }; return h("label", {}, label, el); };
  const chk = (label, key, cb) => { const el = h("input", { type: "checkbox" }); el.checked = !!mapState[key]; el.onchange = () => { mapState[key] = el.checked; if (cb) cb(); draw(); }; return h("label", { class: "chk" }, el, label); };
  ui.appendChild(fin("From date", "from", "date")); ui.appendChild(fin("To date", "to", "date"));
  ui.appendChild(fin("Min amount (" + RUPEE + ")", "amin", "text", "e.g. 10,000")); ui.appendChild(fin("Max amount (" + RUPEE + ")", "amax", "text", "e.g. 5,00,000"));
  const chBox = h("div", { class: "chips" }, h("span", { class: "small mute", text: "Channels:" }), channels.map((c) => {
    const el = h("input", { type: "checkbox" }); el.checked = !mapState.chOff.has(c);
    el.onchange = () => { if (el.checked) mapState.chOff.delete(c); else mapState.chOff.add(c); draw(); };
    return h("label", { class: "chk chip", title: c }, el, lbl(c));
  }));
  ui.appendChild(chBox);
  ui.appendChild(chk("Only flagged transactions", "flagged"));
  ui.appendChild(chk("Highlight circular paths (" + G.circular.length + ")", "circ", () => { mapState.pick = null; }));
  ui.appendChild(chk("Highlight layered chains (" + G.layered.length + ")", "lay", () => { mapState.pick = null; }));
  $view.appendChild(ui);
  const info = h("p", { class: "small mute" });
  const legend = h("p", { class: "small legend" });
  for (const [cls, t] of [["lg-in", "money in"], ["lg-out", "money out"], ["lg-xfer", "between case accounts"], ["lg-rel", "related party"], ["lg-circ", "circular path"], ["lg-lay", "layered chain"], ["lg-trace", "traced"]])
    legend.appendChild(h("span", { class: "lg " + cls, text: t }));
  const fitBtn = h("button", { class: "btn", text: "Fit to view" });
  $view.appendChild(h("div", { class: "row" }, info, legend, fitBtn));
  const wrap = h("div", { class: "mapwrap" });
  const svg = s("svg", { class: "map", width: "100%", height: "640" });
  wrap.appendChild(svg); $view.appendChild(wrap);
  const lists = h("div"); $view.appendChild(lists);

  // list of detected paths: click = show only that path
  function pathLists() {
    clear(lists);
    const mk = (title, arr, kind, line) => {
      if (!arr.length) return;
      lists.appendChild(h("h2", { text: title }));
      lists.appendChild(h("div", { class: "scroll" }, h("table", {}, h("tbody", {}, arr.map((it) => h("tr", { class: "clickable", onclick: () => { mapState.pick = { kind, set: setOf([it]) }; mapState.circ = kind === "circ"; mapState.lay = kind === "lay"; viewReload(); } },
        h("td", { text: line(it) }), h("td", { class: "small mute", text: "click to highlight only this path" })))))));
    };
    const acc = (ids) => ids.map((a) => (nodeById.get(a) || {}).label || partyLabel(a)).join(" \u2192 ");
    mk("Circular flows (candidates)", G.circular, "circ", (it) => `${hitLabel(it.hit_id)} \u00b7 accounts ${acc(it.accounts)} \u00b7 ${it.txn_ids.length} transactions`);
    mk("Layered chains (candidates)", G.layered, "lay", (it) => `${it.hops} hops: ${acc(it.accounts)} \u00b7 ${it.start_date} to ${it.end_date} \u00b7 ${inr(it.start_paise)} \u2192 ${inr(it.end_paise)} (${it.retained_pct}% retained)`);
  }
  const viewReload = () => { clear($view); viewMap(); };
  pathLists();

  function visibleFlows() {
    const amin = parseRupees(mapState.amin), amax = parseRupees(mapState.amax);
    return G.flows.filter((f) => {
      if (mapState.chOff.has(f.channel)) return false;
      if (mapState.from && (!f.date || f.date < mapState.from)) return false;
      if (mapState.to && (!f.date || f.date > mapState.to)) return false;
      if (amin !== null && f.amount_paise < amin) return false;
      if (amax !== null && f.amount_paise > amax) return false;
      if (mapState.flagged && !flaggedTx.has(f.txn_id)) return false;
      return true;
    });
  }

  let cur = null, pz = null, layoutSig = "";
  function draw() {
    const flows = visibleFlows();
    const agg = new Map();
    for (const f of flows) {
      const key = f.source + "\u0001" + f.target;
      let e = agg.get(key); if (!e) { e = { source: f.source, target: f.target, paise: 0, flows: [] }; agg.set(key, e); }
      e.paise += f.amount_paise; e.flows.push(f);
    }
    const edges = [...agg.values()].filter((e) => nodeById.has(e.source) && nodeById.has(e.target));
    const L = flowLayout(edges, nodeById);
    const isAcct = (id) => !!(nodeById.get(id) || {}).case_account;
    // map each aggregated edge to its two boxes (other-groups absorb small parties)
    const boxKey = (id, kind) => (L.boxes.has(kind + ":" + id) ? kind + ":" + id : kind + ":other");
    const ribbons = new Map();
    for (const e of edges) {
      let a, b, kind;
      if (isAcct(e.source) && isAcct(e.target)) { a = "acct:" + e.source; b = "acct:" + e.target; kind = "xfer"; }
      else if (isAcct(e.target)) { a = boxKey(e.source, "in"); b = "acct:" + e.target; kind = "in"; }
      else if (isAcct(e.source)) { a = "acct:" + e.source; b = boxKey(e.target, "out"); kind = "out"; }
      else continue;
      if (!L.boxes.has(a) || !L.boxes.has(b)) continue;
      const k = a + "\u0001" + b;
      let r = ribbons.get(k); if (!r) { r = { a, b, kind, paise: 0, flows: [], source: e.source, target: e.target }; ribbons.set(k, r); }
      r.paise += e.paise; r.flows.push(...e.flows);
    }
    const nShown = L.boxes.size;
    info.textContent = `Showing ${flows.length} of ${G.flows.length} transactions as ${ribbons.size} flows between ${nShown} boxes. Left: who paid in. Middle: case accounts. Right: who received. Widths are proportional to amounts.`;
    const circSet = mapState.circ ? (mapState.pick && mapState.pick.kind === "circ" ? mapState.pick.set : allCirc) : null;
    const laySet = mapState.lay ? (mapState.pick && mapState.pick.kind === "lay" ? mapState.pick.set : allLay) : null;
    const traceOn = mapState.traceTxns.size > 0;
    const inSet = (set, r) => r.flows.some((f) => set.has(f.txn_id) || (creditOf.has(f.txn_id) && set.has(creditOf.get(f.txn_id))));
    const anyHl = !!(circSet || laySet || traceOn || mapState.sel);

    clear(svg);
    svg.appendChild(s("defs", {}, s("marker", { id: "arrback", viewBox: "0 0 10 10", refX: "8", refY: "5", markerWidth: "7", markerHeight: "7", orient: "auto" }, s("path", { d: "M0,0 L10,5 L0,10 z", class: "arrback" }))));
    const vp = s("g", { class: "vp" });
    svg.appendChild(vp);
    // column headings
    const minY = Math.min(0, ...[...L.boxes.values()].map((b) => b.y));
    const head = (x, t) => vp.appendChild(s("text", { x, y: minY - 40, class: "colhead", "text-anchor": "middle", text: t }));
    head(L.xLeft + 7, "Money in from");
    for (let c = 0; c < L.nAcctCols; c++) head(L.xAcct(c) + 9, L.nAcctCols > 1 ? `Case accounts (${c + 1})` : "Case accounts");
    head(L.xRight + 7, "Money out to");
    // ribbons: stacked offsets inside each box so ribbons do not overlap at their ends
    const outOff = new Map(), inOff = new Map();
    const sorted = [...ribbons.values()].sort((p, q) => L.boxes.get(p.b).y - L.boxes.get(q.b).y);
    const thick = (r, box) => Math.max(1.5, box.h * r.paise / Math.max(1, box.v));
    const gR = s("g"), gB = s("g");
    vp.appendChild(gR); vp.appendChild(gB);
    for (const r of sorted) {
      const A = L.boxes.get(r.a), B = L.boxes.get(r.b);
      const wA = Math.min(A.h, thick(r, A)), wB = Math.min(B.h, thick(r, B)), w = Math.max(1.5, Math.min(wA, wB));
      const oa = outOff.get(r.a) || 0, ob = inOff.get(r.b) || 0;
      outOff.set(r.a, oa + wA); inOff.set(r.b, ob + wB);
      const y1 = A.y + Math.min(oa + w / 2, A.h - w / 2), y2 = B.y + Math.min(ob + w / 2, B.h - w / 2);
      let d;
      if (B.x > A.x) { const x1 = A.x + A.w, x2 = B.x, mx = (x1 + x2) / 2; d = `M${x1} ${y1} C${mx} ${y1} ${mx} ${y2} ${x2} ${y2}`; }
      else { // money going BACK to an earlier column (part of a loop): thin dashed arc over the top
        const x1 = A.x + A.w, x2 = B.x, top = Math.min(A.y, B.y) - 70 - Math.abs(x1 - x2) * 0.08;
        d = `M${x1} ${A.y + 4} C${x1 + 90} ${A.y + 4} ${x1 + 60} ${top} ${(x1 + x2) / 2} ${top} S${x2 - 90} ${B.y + 4} ${x2} ${B.y + 4}`;
        r.back = true;
      }
      const hl = (traceOn && inSet(mapState.traceTxns, r)) ? "trace" : (circSet && inSet(circSet, r)) ? "circ" : (laySet && inSet(laySet, r)) ? "lay" : "";
      const selHit = mapState.sel && (r.a.endsWith(":" + mapState.sel) || r.b.endsWith(":" + mapState.sel));
      const dim = anyHl && !hl && !selHit;
      const path = s("path", { d, class: `rib rib-${r.kind}${r.back ? " rib-back" : ""}${hl ? " rib-" + hl : ""}${dim ? " dim" : ""}`, "stroke-width": (r.back ? Math.min(w, 4) : w).toFixed(1), "marker-end": r.back ? "url(#arrback)" : null });
      const la = A.id ? (nodeById.get(A.id) || {}).label : `${A.other.length} other parties`;
      const lb = B.id ? (nodeById.get(B.id) || {}).label : `${B.other.length} other parties`;
      path.appendChild(s("title", { text: `${la} \u2192 ${lb}: ${inr(r.paise)} in ${r.flows.length} transaction(s)` }));
      path.onclick = () => { if (svg.dataset.justDragged) return; edgePanel({ source: A.id || "other", target: B.id || "other", paise: r.paise, flows: r.flows }); };
      gR.appendChild(path);
    }
    // boxes + labels
    for (const bx of L.boxes.values()) {
      const nd = bx.id ? nodeById.get(bx.id) : null;
      const cls = "box " + (bx.kind === "acct" ? "box-acct" : bx.other ? "box-other" : nd && nd.kind === "entity" ? "box-ent" : "box-cp") + (nd && nd.related_party ? " box-rel" : "") + (mapState.sel && bx.id === mapState.sel ? " box-sel" : "");
      const rect = s("rect", { x: bx.x, y: bx.y, width: bx.w, height: bx.h, rx: 3, class: cls });
      const base = bx.id === "unk_cash" ? (bx.kind === "in" ? "Cash deposits" : "Cash withdrawals / ATM") : nd ? nd.label : "";
      const name = bx.other ? `Other ${bx.other.length} ${bx.kind === "in" ? "senders" : "receivers"}` : (base + (bx.kind === "acct" && nd.masked && nd.masked !== nd.label ? " " + nd.masked : ""));
      rect.appendChild(s("title", { text: `${name}: ${inr(bx.v)}${nd && nd.related_party ? " (related party)" : ""}` }));
      rect.onclick = () => {
        if (svg.dataset.justDragged) return;
        if (bx.other) { const set = new Set(bx.other); edgePanel({ source: "other", target: "other", paise: bx.v, flows: flows.filter((f) => set.has(f.source) || set.has(f.target)) }); return; }
        mapState.sel = mapState.sel === bx.id ? null : bx.id; if (mapState.sel) nodePanel(bx.id, flows); draw();
      };
      gB.appendChild(rect);
      const right = bx.kind === "out", acct = bx.kind === "acct";
      const tx = right ? bx.x + bx.w + 6 : acct ? bx.x + bx.w / 2 : bx.x - 6;
      const anchor = right ? "start" : acct ? "middle" : "end";
      const short = name.length > 30 ? name.slice(0, 29) + "\u2026" : name;
      if (acct) {
        gB.appendChild(s("text", { x: tx, y: bx.y - 16, class: "boxlbl acct", "text-anchor": anchor, text: short }));
        gB.appendChild(s("text", { x: tx, y: bx.y - 4, class: "boxamt", "text-anchor": anchor, text: inr(bx.v) }));
      } else {
        gB.appendChild(s("text", { x: tx, y: bx.y + bx.h / 2 - 1, class: "boxlbl", "text-anchor": anchor, text: short }));
        gB.appendChild(s("text", { x: tx, y: bx.y + bx.h / 2 + 11, class: "boxamt", "text-anchor": anchor, text: inr(bx.v) + (nd && nd.related_party ? "  \u2022 related" : "") }));
      }
    }
    if (!L.boxes.size) svg.appendChild(s("text", { x: 20, y: 30, class: "boxlbl", text: "No flows match the filters." }));
    const bounds = () => (L.boxes.size ? { x: -150, y: minY - 60, w: L.width + 300, h: L.height - minY + 110 } : null);
    const sig = [...L.boxes.keys()].sort().join("|");
    const keep = svg.__view;
    pz = panZoomAttach(svg, vp, bounds);
    if (sig !== layoutSig || !keep) { pz.fit(); layoutSig = sig; } else pz.set(keep);
    fitBtn.onclick = () => pz.fit();
  }
  mapRedraw = draw;

  // ---- side panels
  const flowAcct = (id) => { const n = nodeById.get(id); return n ? n.label + (n.masked && n.masked !== n.label ? " " + n.masked : "") : partyLabel(id); };
  function flowTable(list) {
    const rows = [...list].sort((p, q) => (p.date || "").localeCompare(q.date || ""));
    return h("div", { class: "scroll small" }, h("table", {}, h("thead", {}, h("tr", {}, ["Date", "From \u2192 to", "Channel", "Amount", "", ""].map((t, i) => h("th", { class: i === 3 ? "num" : "", text: t })))),
      h("tbody", {}, rows.slice(0, 400).map((f) => h("tr", {}, h("td", { class: "mono", text: f.date || "" }), h("td", { text: flowAcct(f.source) + " \u2192 " + flowAcct(f.target) }), h("td", { title: f.channel || "", text: lbl(f.channel) }),
        h("td", { class: "num", text: inr(f.amount_paise) }),
        h("td", {}, h("a", { class: "txlink", onclick: () => go(`#/doc/${f.doc_id}/txns/${f.txn_id}`), text: "row" })),
        h("td", {}, h("a", { class: "txlink", onclick: () => tracePanel(f.txn_id, f.direction === "credit" ? "backward" : "forward"), text: "trace from here" })))))),
      rows.length > 400 ? h("p", { class: "small mute", text: `First 400 of ${rows.length} shown.` }) : null);
  }
  function openP(title) {
    clear($panel); $panel.classList.remove("hidden");
    $panel.appendChild(h("button", { class: "close", onclick: () => { closePanel(); mapState.sel = null; if (!mapState.traceTxns.size) draw(); }, text: "Close" }));
    $panel.appendChild(h("h2", { text: title }));
  }
  function nodePanel(id, flows) {
    const nd = nodeById.get(id);
    openP(nd.label);
    const mine = flows.filter((f) => f.source === id || f.target === id);
    $panel.appendChild(h("div", { class: "card" },
      h("p", {}, h("span", { class: "badge b-unchecked", text: nd.kind === "account" ? "Account" : nd.kind === "entity" ? "Party (merged)" : "Counterparty" }), " ", nd.case_account ? h("span", { class: "badge b-ok", text: "case account" }) : null, " ", nd.related_party ? h("span", { class: "badge b-review", text: "related party" }) : null),
      h("p", { class: "mono", text: `Masked: ${nd.masked || DASH}   Transactions: ${nd.n_txns}   Flags: ${nd.hit_count}` }),
      h("p", { class: "mono", text: `All dates: in ${inr(nd.in_paise)}, out ${inr(nd.out_paise)}` }),
      h("p", { class: "mono", text: `With current filters: in ${inr(sumPaise(mine.filter((f) => f.target === id).map((f) => f.amount_paise)))}, out ${inr(sumPaise(mine.filter((f) => f.source === id).map((f) => f.amount_paise)))}` })));
    $panel.appendChild(h("h2", { text: `Flows (${mine.length})` }));
    $panel.appendChild(flowTable(mine));
  }
  function edgePanel(e) {
    openP(flowAcct(e.source) + " \u2192 " + flowAcct(e.target));
    $panel.appendChild(h("div", { class: "card" }, h("p", { class: "mono", text: `${e.flows.length} transaction(s), total ${inr(e.paise)} (current filters)` })));
    $panel.appendChild(flowTable(e.flows));
  }
  function tracePanel(txn, dir) { renderTrace(txn, dir, 4, G, nodeById, (set) => { mapState.traceTxns = set; draw(); }); }
  draw();
}

// ---- trace view (hop tree). Draws into #panel; calls onSet(Set of txn ids) so the map can highlight them.
async function renderTrace(txn, dir, depth, G, nodeById, onSet) {
  clear($panel); $panel.classList.remove("hidden");
  $panel.appendChild(h("button", { class: "close", onclick: () => { closePanel(); mapState.traceTxns = new Set(); if (mapRedraw) mapRedraw(); }, text: "Close" }));
  $panel.appendChild(h("h2", { text: "Trace from " + txnLabel(txn) }));
  const dsel = h("select", {}, ["forward", "backward"].map((d) => h("option", { value: d, text: d === "forward" ? "forward (where did it go)" : "backward (where did it come from)" })));
  const nsel = h("select", {}, [1, 2, 3, 4, 5, 6].map((n) => h("option", { value: n, text: "depth " + n })));
  dsel.value = dir; nsel.value = String(depth);
  const out = h("div");
  const run = () => renderTrace(txn, dsel.value, Number(nsel.value), G, nodeById, onSet);
  dsel.onchange = nsel.onchange = run;
  $panel.appendChild(h("div", { class: "filters" }, h("label", {}, "Direction", dsel), h("label", {}, "Depth", nsel)));
  $panel.appendChild(h("p", {}, exportButtons("trail", { txn: txn, direction: dsel.value, depth: String(nsel.value) }), h("span", { class: "small mute", text: "  (this trail as a spreadsheet)" })));
  $panel.appendChild(out);
  let t;
  try { t = await api(`/api/trace?txn_id=${encodeURIComponent(txn)}&depth=${depth}&direction=${dir}`); }
  catch (e) { out.appendChild(h("div", { class: "banner", text: "Trace not available: " + e.message })); return; }
  out.appendChild(h("p", { class: "small mute", text: (t.method || "Approximation for CA review.") + (t.truncated ? "  RESULT TRUNCATED (limit reached)." : "") }));
  const kids = new Map();
  for (const n of t.nodes) { const k = n.parent || ""; if (!kids.has(k)) kids.set(k, []); kids.get(k).push(n); }
  const label = (a) => { const n = nodeById.get(a); return n ? n.label : partyLabel(a); };
  function render(parent, host) {
    const ul = h("ul", { class: "tree" });
    for (const n of kids.get(parent) || []) {
      const li = h("li", {}, h("span", { class: "badge b-unchecked", text: "hop " + n.hop }), " ",
        h("span", { class: "mono", text: `${n.date || ""} ${label(n.account)} ${n.direction ? n.direction + " " : ""}${inr(n.amount_paise)}` }), " ",
        n.match && n.match !== "root" ? h("span", { class: "small mute", text: "(" + lbl(n.match).toLowerCase() + (n.traced_paise != null ? ", traced " + inr(n.traced_paise) : "") + ")" }) : null, " ",
        h("a", { class: "txlink", onclick: () => go(`#/doc/${docOfTxn(n.txn_id)}/txns/${n.txn_id}`), text: "row" }));
      ul.appendChild(li); render(n.txn_id, li);
    }
    if (ul.childNodes.length) host.appendChild(ul);
  }
  const root = t.nodes.find((n) => n.parent === null) || t.nodes[0];
  if (!root) { out.appendChild(h("p", { text: "No onward transactions found." })); onSet(new Set()); return; }
  out.appendChild(h("div", { class: "card" }, (() => { const holder = h("div"); const top = h("ul", { class: "tree" }); const li = h("li", {}, h("b", { text: "start" }), " ", h("span", { class: "mono", text: `${root.date || ""} ${label(root.account)} ${inr(root.amount_paise)}` })); top.appendChild(li); render(root.txn_id, li); holder.appendChild(top); return holder; })()));
  if (t.nodes.length === 1) out.appendChild(h("p", { class: "small mute", text: "Nothing traced onward within this depth (no later matching debits, or no transfer link into another case account)." }));
  onSet(new Set(t.nodes.map((n) => n.txn_id)));
}

// ====================================================================== Timeline map (default mode)
// One horizontal time lane per case account (+ "outside parties / cash"). The selected account's lane is fully opened
// (every transaction a dot, balance line); the other lanes are thin and only show a node on the dates they exchanged
// money with the selected account, joined by a vertical connector that carries the amount.
const TL = { W: 1400, LEFT: 210, RIGHT: 30, SELH: 260, THIN: 30, GAP: 6, TOP: 34, AGG_OVER: 400, EXT: "EXT" };
let tlTipEl = null;
function tlTip(ev, lines) {
  if (!tlTipEl) { tlTipEl = h("div", { class: "tltip hidden" }); document.body.appendChild(tlTipEl); }
  clear(tlTipEl);
  lines.forEach((l, i) => tlTipEl.appendChild(h(i === 0 || l.b ? "b" : "span", { text: l.t || l }, h("br"))));
  tlTipEl.classList.remove("hidden");
  const w = tlTipEl.offsetWidth;
  tlTipEl.style.left = Math.max(4, Math.min(ev.clientX + 14, window.innerWidth - w - 8)) + "px";
  tlTipEl.style.top = (ev.clientY + 14) + "px";
}
const tlHide = () => { if (tlTipEl) tlTipEl.classList.add("hidden"); };
const lakhFmt = (p) => { const r = p / 100; return r >= 1e7 ? RUPEE + (r / 1e7).toFixed(2) + " Cr" : r >= 1e5 ? RUPEE + (r / 1e5).toFixed(1) + " L" : RUPEE + Math.round(r).toLocaleString("en-IN"); };
const normName = (v) => String(v || "").toUpperCase().replace(/[^A-Z0-9 ]+/g, " ").replace(/\s+/g, " ").trim();
const dayMs = (d) => { const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(d || ""); return m ? Date.UTC(+m[1], +m[2] - 1, +m[3]) : null; };

async function tlLoadCase() {
  const [rh, G] = await Promise.all([api("/api/rule_hits").catch(() => ({ hits: [], transfer_links: [] })), api("/api/graph").catch(() => null)]);
  const docs = (state.docs || []).filter((d) => d.account_key && d.verdict !== "unreadable");
  const sts = await Promise.all(docs.map((d) => api("/api/doc/" + d.doc_id).catch(() => null)));
  const accts = new Map();
  sts.forEach((st, i) => {
    if (!st || !st.account) return;
    const a = st.account, key = a.key || docs[i].account_key;
    let ac = accts.get(key);
    if (!ac) { ac = { key, holder: a.holder || key, bank: a.bank || "", masked: a.number_masked || "", txns: [], docs: [] }; accts.set(key, ac); }
    ac.docs.push(docs[i].doc_id);
    for (const t of st.transactions || []) {
      const ms = dayMs(t.date); if (ms === null) continue;
      ac.txns.push({ id: t.txn_id, doc: docs[i].doc_id, date: t.date, t: ms, credit: t.direction === "credit", amt: t.amount_paise || 0,
        bal: t.balance_paise, ch: t.channel || "", cp: (t.counterparty && t.counterparty.name) || "", other: null });
    }
  });
  const byName = new Map();
  for (const ac of accts.values()) { ac.txns.sort((p, q) => p.t - q.t || p.id.localeCompare(q.id)); const n = normName(ac.holder); if (n) byName.set(n, ac.key); }
  const links = new Map();    // txn id -> other account key (both ends of every transfer link)
  for (const l of rh.transfer_links || []) { links.set(l.debit_txn, l.to_account); links.set(l.credit_txn, l.from_account); }
  for (const ac of accts.values()) for (const t of ac.txns) {
    let o = links.get(t.id);
    if (!o) { const n = normName(t.cp); o = byName.get(n); if (!o && n.split(" ").length >= 2) for (const [hn, k] of byName) if (k !== ac.key && hn.split(" ").length >= 2 && (n.includes(hn))) { o = k; break; } }
    t.other = o && o !== ac.key && accts.has(o) ? o : TL.EXT;
  }
  const flagged = new Set(); for (const x of rh.hits || []) for (const t of x.txn_ids || []) flagged.add(t);
  const creditOf = new Map((rh.transfer_links || []).map((l) => [l.debit_txn, l.credit_txn]));
  const setOf = (items) => { const st = new Set(); for (const it of items || []) for (const t of it.txn_ids || []) { st.add(t); if (creditOf.has(t)) st.add(creditOf.get(t)); } return st; };
  return { accts, flagged, circ: setOf(G && G.circular), lay: setOf(G && G.layered), nCirc: G ? G.circular.length : 0, nLay: G ? G.layered.length : 0 };
}

async function viewMap() {
  const parts = (location.hash || "#/map").slice(2).split("/");
  if (parts[1] && /^[0-9a-zA-Z_]+$/.test(parts[1])) mapState.tlSel = parts[1];
  $view.appendChild(h("h1", { text: "Fund Flow Map" }));
  const modeRow = h("div", { class: "chips tlmode" }, h("span", { class: "small mute", text: "View:" }),
    [["timeline", "Timeline"], ["flow", "Flow overview"]].map(([m, t]) => h("button", { class: "btn" + (mapState.mode === m ? " on" : ""), text: t,
      onclick: () => { if (mapState.mode === m) return; mapState.mode = m; clear($view); closePanel(); viewMap(); } })));
  $view.appendChild(modeRow);
  if (mapState.mode === "flow") return viewFlowMap();
  return viewTimeline();
}

async function viewTimeline() {
  const D = await tlLoadCase();
  if (!D.accts.size) { $view.appendChild(h("div", { class: "banner", text: "No statements with an account yet." })); return; }
  if (!D.accts.has(mapState.tlSel)) mapState.tlSel = [...D.accts.values()].sort((p, q) => q.txns.length - p.txns.length)[0].key;
  const channels = [...new Set([...D.accts.values()].flatMap((a) => a.txns.map((t) => t.ch)))].sort();
  $view.appendChild(h("div", { class: "notice", text: "Each case account has a time lane. The selected account is fully opened (money in above the line, money out below, dot size = amount, thin line = balance). All other accounts are shrunk to thin lanes and show a node only on the dates they exchanged money with the selected account; the vertical line carries the amount (+ received by the selected account, \u2212 sent). Matching of accounts is by amount, date and name \u2014 candidates for CA review, not findings." }));
  const chipRow = h("div", { class: "chips tlchips" });
  $view.appendChild(chipRow);
  const ui = h("div", { class: "filters" });
  const fin = (label, key, type, ph) => { const el = h("input", { type, placeholder: ph || label }); el.value = mapState[key]; el.oninput = el.onchange = () => { mapState[key] = el.value; draw(); }; return h("label", {}, label, el); };
  const chk = (label, key) => { const el = h("input", { type: "checkbox" }); el.checked = !!mapState[key]; el.onchange = () => { mapState[key] = el.checked; draw(); }; return h("label", { class: "chk" }, el, label); };
  ui.appendChild(fin("From date", "from", "date")); ui.appendChild(fin("To date", "to", "date"));
  ui.appendChild(fin("Min amount (" + RUPEE + ")", "amin", "text", "e.g. 10,000"));
  ui.appendChild(h("div", { class: "chips" }, h("span", { class: "small mute", text: "Channels:" }), channels.map((c) => {
    const el = h("input", { type: "checkbox" }); el.checked = !mapState.chOff.has(c);
    el.onchange = () => { if (el.checked) mapState.chOff.delete(c); else mapState.chOff.add(c); draw(); };
    return h("label", { class: "chk chip", title: c || "" }, el, lbl(c) || "(none)");
  })));
  ui.appendChild(chk("Show every transaction of the selected account", "tlAll"));
  ui.appendChild(chk("Show outside parties lane", "tlExt"));
  ui.appendChild(chk("Only flagged", "flagged"));
  ui.appendChild(chk("Ring circular paths (" + D.nCirc + ")", "circ"));
  ui.appendChild(chk("Ring layered chains (" + D.nLay + ")", "lay"));
  $view.appendChild(ui);
  const legend = h("p", { class: "small legend" });
  for (const [cls, t] of [["lg-in", "money into the selected account"], ["lg-out", "money out of it"], ["lg-flag", "ring = cited by a rule hit (flag for review)"], ["lg-circ", "circular path"], ["lg-lay", "layered chain"]]) legend.appendChild(h("span", { class: "lg " + cls, text: t }));
  const info = h("p", { class: "small mute" });
  $view.appendChild(h("div", { class: "row" }, info, legend));
  const wrap = h("div", { class: "mapwrap tlwrap" });
  const svg = s("svg", { class: "tlmap" });
  wrap.appendChild(svg); $view.appendChild(wrap);
  const nm = (k) => k === TL.EXT ? "Outside parties / cash" : D.accts.get(k).holder;
  const trunc = (t, n) => (t.length > n ? t.slice(0, n - 1) + "\u2026" : t);
  const select = (k) => { mapState.tlSel = k; try { history.replaceState(null, "", "#/map/" + k); } catch (e) { /* ignore */ } closePanel(); draw(); };

  function groupPanel(title, rows) {
    clear($panel); $panel.classList.remove("hidden");
    $panel.appendChild(h("button", { class: "close", onclick: closePanel, text: "Close" }));
    $panel.appendChild(h("h2", { text: title }));
    $panel.appendChild(h("div", { class: "scroll small" }, h("table", {}, h("thead", {}, h("tr", {}, ["Date", "Dir", "Channel", "Counterparty", "Amount", ""].map((t, i) => h("th", { class: i === 4 ? "num" : "", text: t })))),
      h("tbody", {}, rows.slice(0, 300).map((t) => h("tr", {}, h("td", { class: "mono", text: t.date }), h("td", { text: t.credit ? "in" : "out" }), h("td", { title: t.ch || "", text: lbl(t.ch) }), h("td", { text: t.cp }),
        h("td", { class: "num", text: inr(t.amt) }), h("td", {}, h("a", { class: "txlink", onclick: () => go(`#/doc/${t.doc}/txns/${t.id}`), text: "row" }))))))));
    if (rows.length > 300) $panel.appendChild(h("p", { class: "small mute", text: `First 300 of ${rows.length} shown.` }));
  }

  function draw() {
    tlHide(); clear(svg);
    // chips
    clear(chipRow); chipRow.appendChild(h("b", { class: "small", text: "Selected account:" }));
    for (const a of D.accts.values()) chipRow.appendChild(h("button", { class: "chip tlchip" + (a.key === mapState.tlSel ? " on" : ""), text: trunc(a.holder, 26), title: a.bank, onclick: () => select(a.key) }));
    // filters
    const amin = parseRupees(mapState.amin) || 0;
    const keep = (t) => !mapState.chOff.has(t.ch) && (!mapState.from || t.date >= mapState.from) && (!mapState.to || t.date <= mapState.to) && t.amt >= amin
      && (!mapState.flagged || D.flagged.has(t.id));
    const sel = D.accts.get(mapState.tlSel);
    const mine = sel.txns.filter(keep);
    const all = [].concat(...[...D.accts.values()].map((a) => a.txns));
    let t0 = Infinity, t1 = -Infinity;
    for (const t of all) { if (mapState.from && t.date < mapState.from) continue; if (mapState.to && t.date > mapState.to) continue; if (t.t < t0) t0 = t.t; if (t.t > t1) t1 = t.t; }
    if (!isFinite(t0)) { t0 = Date.UTC(2025, 0, 1); t1 = t0 + 86400000; }
    if (t1 <= t0) t1 = t0 + 86400000;
    const pad = (t1 - t0) * 0.01; t0 -= pad; t1 += pad;
    const X = (t) => TL.LEFT + (t - t0) / (t1 - t0) * (TL.W - TL.LEFT - TL.RIGHT);
    // lanes: selected, other accounts by volume with it, outside
    const vol = new Map(); for (const t of mine) if (t.other !== TL.EXT) vol.set(t.other, (vol.get(t.other) || 0) + t.amt);
    const others = [...D.accts.values()].filter((a) => a.key !== sel.key).sort((p, q) => (vol.get(q.key) || 0) - (vol.get(p.key) || 0));
    const lanes = [{ id: sel.key, h: TL.SELH }, ...others.map((a) => ({ id: a.key, h: TL.THIN }))];
    if (mapState.tlExt) lanes.push({ id: TL.EXT, h: TL.THIN });
    let y = TL.TOP; for (const L of lanes) { L.y = y; y += L.h + TL.GAP; }
    const H = y + 10;
    svg.setAttribute("viewBox", `0 0 ${TL.W} ${H}`); svg.setAttribute("height", H);
    const laneOf = new Map(lanes.map((l) => [l.id, l]));
    // month / year grid
    const spanM = (t1 - t0) / 86400000 / 30.4, step = spanM > 84 ? 12 : spanM > 40 ? 6 : spanM > 20 ? 3 : spanM > 10 ? 2 : 1;
    const d0 = new Date(t0); let gy = d0.getUTCFullYear(), gm = d0.getUTCMonth();
    gm = Math.floor(gm / step) * step;
    for (let n = 0; n < 200; n++) {
      const t = Date.UTC(gy, gm + n * step, 1); if (t > t1) break; if (t < t0) continue;
      const x = X(t); svg.appendChild(s("line", { x1: x, x2: x, y1: TL.TOP - 6, y2: H - 6, class: "tl-grid" })); if (x > TL.W - 70) continue;
      svg.appendChild(s("text", { x: x + 4, y: TL.TOP - 12, class: "tl-tick", text: new Date(t).toLocaleString("en-GB", { month: "short", year: "numeric", timeZone: "UTC" }) }));
    }
    info.textContent = `${sel.holder} \u2014 ${mine.length} of ${sel.txns.length} transactions shown, ${others.length} other case accounts, ${D.accts.size} case accounts in total.`;
    // lane backgrounds, names, axes
    for (const L of lanes) {
      const isSel = L.id === sel.key;
      svg.appendChild(s("rect", { x: 0, y: L.y, width: TL.W, height: L.h, rx: 6, class: "tl-bg" + (isSel ? " sel" : "") }));
      const lbl = s("text", { x: 12, y: L.y + (isSel ? 22 : L.h / 2 + 4), class: "tl-lbl" + (L.id === TL.EXT ? " ext" : ""), text: trunc(nm(L.id), 27) });
      if (L.id !== TL.EXT && !isSel) lbl.onclick = () => select(L.id);
      lbl.appendChild(s("title", { text: nm(L.id) + (L.id === TL.EXT ? "" : " \u2014 click to select") }));
      svg.appendChild(lbl);
      if (isSel) {
        svg.appendChild(s("text", { x: 12, y: L.y + 38, class: "tl-sub", text: trunc(sel.bank, 30) }));
        svg.appendChild(s("text", { x: 12, y: L.y + 52, class: "tl-sub", text: sel.masked }));
        svg.appendChild(s("text", { x: 12, y: L.y + 66, class: "tl-sub", text: mine.length + " transactions" }));
      }
      const mid = L.y + L.h / 2;
      svg.appendChild(s("line", { x1: TL.LEFT, x2: TL.W - TL.RIGHT, y1: mid, y2: mid, class: isSel ? "tl-axis" : "tl-thin" }));
    }
    const S = laneOf.get(sel.key), mid = S.y + S.h / 2;
    const ringCls = (ids) => ids.some((i) => D.circ.has(i)) && mapState.circ ? "ring-circ" : ids.some((i) => D.lay.has(i)) && mapState.lay ? "ring-lay" : ids.some((i) => D.flagged.has(i)) ? "ring-flag" : null;
    const dotTxns = mapState.tlAll ? mine : mine.filter((t) => t.other !== TL.EXT || D.flagged.has(t.id));
    const maxA = Math.max(1, ...mine.map((t) => t.amt));
    // balance line (printed running balance, last of each day)
    const dayBal = new Map(); for (const t of sel.txns) if (t.bal !== null && t.bal !== undefined && t.t >= t0 && t.t <= t1) dayBal.set(t.t, t.bal);
    if (dayBal.size > 1) {
      const pts = [...dayBal.entries()].sort((p, q) => p[0] - q[0]); let lo = Infinity, hi = -Infinity;
      for (const [, b] of pts) { if (b < lo) lo = b; if (b > hi) hi = b; }
      const yb = (b) => S.y + 14 + (1 - (hi === lo ? 0.5 : (b - lo) / (hi - lo))) * (S.h - 28);
      svg.appendChild(s("polyline", { points: pts.map(([t, b]) => `${X(t).toFixed(1)},${yb(b).toFixed(1)}`).join(" "), class: "tl-bal" }));
    }
    // dots (aggregated per day + direction when the lane is busy)
    let units;
    if (dotTxns.length > TL.AGG_OVER) {
      const m = new Map();
      for (const t of dotTxns) { const k = t.t + (t.credit ? "i" : "o"); let u = m.get(k); if (!u) { u = { t: t.t, date: t.date, credit: t.credit, amt: 0, list: [] }; m.set(k, u); } u.amt += t.amt; u.list.push(t); }
      units = [...m.values()];
    } else units = dotTxns.map((t) => ({ t: t.t, date: t.date, credit: t.credit, amt: t.amt, list: [t] }));
    const maxU = Math.max(1, ...units.map((u) => u.amt));
    const gDots = s("g"); svg.appendChild(gDots);
    for (const u of units) {
      const off = Math.min(S.h / 2 - 16, 8 + 70 * Math.sqrt(u.amt / maxU)), r = 2.5 + 10 * Math.sqrt(u.amt / maxU);
      const cx = X(u.t), cy = mid + (u.credit ? -off : off), ring = ringCls(u.list.map((q) => q.id));
      if (ring) gDots.appendChild(s("circle", { cx, cy, r: r + 3, class: "tl-ring " + ring }));
      const c = s("circle", { cx, cy, r, class: u.credit ? "tl-in" : "tl-out" });
      const one = u.list.length === 1 ? u.list[0] : null;
      c.onmousemove = (ev) => tlTip(ev, one ? [one.date + " \u00b7 " + one.ch, (u.credit ? "IN from " : "OUT to ") + (one.cp || nm(one.other)), { t: inr(one.amt), b: true }]
        : [u.date + " \u00b7 " + u.list.length + " transactions", u.credit ? "money in" : "money out", { t: inr(u.amt), b: true }]);
      c.onmouseleave = tlHide;
      c.onclick = () => { if (one) go(`#/doc/${one.doc}/txns/${one.id}`); else groupPanel(`${u.date}: ${u.credit ? "money in" : "money out"}, ${u.list.length} transactions`, u.list); };
      gDots.appendChild(c);
    }
    // other lanes: connector + node per (account, day, direction)
    const groups = new Map();
    for (const t of mine) {
      if (t.other === TL.EXT || !laneOf.has(t.other)) { if (t.other === TL.EXT && mapState.tlExt) { /* outside lane: node only */ } else continue; }
      const k = t.other + "|" + t.t + "|" + (t.credit ? "i" : "o"); let g = groups.get(k);
      if (!g) { g = { other: t.other, t: t.t, date: t.date, credit: t.credit, amt: 0, list: [] }; groups.set(k, g); }
      g.amt += t.amt; g.list.push(t);
    }
    const gl = [...groups.values()].sort((p, q) => p.t - q.t);
    const gLines = s("g"), gNodes = s("g"), gLbl = s("g"); svg.appendChild(gLines); svg.appendChild(gNodes); svg.appendChild(gLbl);
    const lastLbl = new Map(), yA = S.y + S.h;
    for (const g of gl) {
      const L = laneOf.get(g.other), x = X(g.t), ym = L.y + L.h / 2, ext = g.other === TL.EXT, cls = g.credit ? "in" : "out";
      const ring = ringCls(g.list.map((q) => q.id));
      const tipf = (ev) => tlTip(ev, [g.date + " \u00b7 " + [...new Set(g.list.map((q) => q.ch))].join(", "), g.credit ? nm(g.other) + " \u2192 selected" : "selected \u2192 " + nm(g.other),
        { t: inr(g.amt) + (g.list.length > 1 ? " in " + g.list.length + " transactions" : ""), b: true }]);
      const open = () => groupPanel(`${g.date}: ${g.credit ? "from" : "to"} ${nm(g.other)}`, g.list);
      if (!ext) {
        const wd = 1.2 + 3.5 * Math.sqrt(g.amt / maxA);
        gLines.appendChild(s("line", { x1: x, y1: yA, x2: x, y2: ym, class: "tl-link " + cls, "stroke-width": wd.toFixed(1) }));
        const hit = s("line", { x1: x, y1: yA, x2: x, y2: ym, class: "tl-hit" }); hit.onmousemove = tipf; hit.onmouseleave = tlHide; hit.onclick = open; gLines.appendChild(hit);
        const lx = lastLbl.has(g.other) ? lastLbl.get(g.other) : -1e9;
        if (x - lx > 70) { lastLbl.set(g.other, x); gLbl.appendChild(s("text", { x: x + 8, y: ym - 8, class: "tl-amt " + cls, text: (g.credit ? "+" : "\u2212") + lakhFmt(g.amt) + (g.list.length > 1 ? " \u00d7" + g.list.length : "") })); }
      }
      if (ring) gNodes.appendChild(s("circle", { cx: x, cy: ym, r: (ext ? 2.5 + 5 * Math.sqrt(g.amt / maxA) : 5.5) + 3, class: "tl-ring " + ring }));
      const node = s("circle", { cx: x, cy: ym, r: ext ? 2.5 + 5 * Math.sqrt(g.amt / maxA) : 5.5, class: "tl-node " + cls });
      node.onmousemove = tipf; node.onmouseleave = tlHide; node.onclick = ext ? open : () => select(g.other);
      gNodes.appendChild(node);
    }
    if (!mine.length) svg.appendChild(s("text", { x: TL.LEFT + 20, y: mid, class: "tl-sub", text: "No transactions match the filters." }));
  }
  mapRedraw = draw;
  draw();
}
