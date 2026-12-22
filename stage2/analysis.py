"""Case-level analysis for the investigation pages (contract: stage2/API.md). Aids for CA review, never findings.

Built only from Stage 2 outputs (<doc_id>.transactions.json, rule_hits.json) + case inputs + CA decisions.
Logs: ids and counts only.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from datetime import date, timedelta
from difflib import SequenceMatcher
from pathlib import Path

from stage1.logging_setup import log_event
from stage2.case_inputs import EXAMPLES, KINDS, load_decisions, load_input
from stage2.schema import _norm

RISK_WEIGHTS = {"statutory": 3.0, "heuristic": 1.0, "unverified_factor": 0.5, "reconciliation_break": 2.0}
CASH = {"CASH_DEPOSIT", "CASH_WITHDRAWAL", "ATM"}
LARGE_PAISE = 10_000_000          # ₹1 lakh: "large" timeline event (display only, placeholder)


def _d(s: str) -> date:
    return date.fromisoformat(s)


def _h(prefix: str, *parts: str, n: int = 16) -> str:
    return prefix + hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:n]


class Case:
    def __init__(self, statements: list[dict], hits: dict, inputs_dir: Path | None):
        self.statements = statements
        self.rule_result = hits or {"hits": [], "transfer_links": []}
        self.inputs_dir = inputs_dir
        self.decisions = load_decisions(inputs_dir)
        self.txns: dict[str, dict] = {}
        self.by_account: dict[str, list[dict]] = defaultdict(list)
        self.account_meta: dict[str, dict] = {}
        for s in statements:
            a = s["account"]["key"]
            self.account_meta.setdefault(a, {"masked": s["account"].get("number_masked"),
                                             "bank": s["account"].get("bank"), "docs": []})["docs"].append(s["doc_id"])
            for t in s["transactions"]:
                self.txns[t["txn_id"]] = t
                self.by_account[a].append(t)
        for a in self.by_account:
            self.by_account[a].sort(key=lambda t: (t.get("date") or "", t["seq"]))
        self.links = self.rule_result.get("transfer_links", [])
        self._link_by_debit = {l["debit_txn"]: l for l in self.links}
        self._link_by_credit = {l["credit_txn"]: l for l in self.links}
        self._related = self._related_parties()
        self._merge_map = self._accepted_merges()

    # ------------------------------------------------------------------------------------------ loading
    @classmethod
    def load(cls, out_dir: Path, inputs_dir: Path | None = None) -> "Case":
        out_dir = Path(out_dir)
        stmts = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(out_dir.glob("doc_*.transactions.json"))]
        hp = out_dir / "rule_hits.json"
        hits = json.loads(hp.read_text(encoding="utf-8")) if hp.exists() else None
        c = cls(stmts, hits, Path(inputs_dir) if inputs_dir else out_dir / "case_inputs")
        log_event("case_load", status="done", statements=len(stmts), transactions=len(c.txns),
                  accounts=len(c.by_account), hits=len((hits or {}).get("hits", [])))
        return c

    # ------------------------------------------------------------------------------------------ helpers
    def _related_parties(self) -> dict[str, str]:
        out = {}
        for r in load_input("related_parties", self.inputs_dir)["rows"]:
            out[_norm(r["name_or_vpa_or_account"])] = r.get("relation") or "related"
        return out

    def _is_related(self, cp: dict) -> str | None:
        for v in (cp.get("vpa"), cp.get("name"), cp.get("account_masked")):
            if v and _norm(v) in self._related:
                return self._related[_norm(v)]
        return None

    def _accepted_merges(self) -> dict[str, str]:
        """cp key -> entity id, from CA-accepted merge decisions (union-find)."""
        parent: dict[str, str] = {}

        def find(x):
            while parent.get(x, x) != x:
                x = parent[x]
            return x
        for dec in self.decisions.get("merge", {}).values():
            if dec.get("status") == "accepted":
                a, b = dec["keys"]
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[max(ra, rb)] = min(ra, rb)
        groups: dict[str, list[str]] = defaultdict(list)
        for k in list(parent):
            groups[find(k)].append(k)
        out = {}
        for root, ks in groups.items():
            members = sorted(set(ks) | {root})
            eid = _h("ent_", *members)
            for k in members:
                out[k] = eid
        return out

    def _entity_of(self, cp_key: str | None) -> str | None:
        if not cp_key:
            return None
        return self._merge_map.get(cp_key, cp_key)

    def _hits(self) -> list[dict]:
        return self.rule_result.get("hits", [])

    def _hit_count_by(self) -> tuple[dict, dict]:
        acc, txn = defaultdict(int), defaultdict(list)
        for h in self._hits():
            acc[h["account_key"]] += 1
            for t in h["txn_ids"]:
                txn[t].append(h["hit_id"])
        return acc, txn

    # ------------------------------------------------------------------------------------------ 1. graph
    def graph(self) -> dict:
        acc_hits, txn_hits = self._hit_count_by()
        nodes: dict[str, dict] = {}
        for a, meta in self.account_meta.items():
            nodes[a] = {"id": a, "kind": "account", "label": meta["masked"] or a[-6:], "masked": meta["masked"],
                        "n_txns": 0, "in_paise": 0, "out_paise": 0, "hit_count": acc_hits.get(a, 0),
                        "related_party": False, "case_account": True}
        flows = []
        for a, tx in self.by_account.items():
            for t in tx:
                if not (t.get("direction") and t.get("amount_paise")):
                    continue
                # transfer between two case accounts: draw it once, account -> account (from the debit side)
                link = self._link_by_debit.get(t["txn_id"]) or self._link_by_credit.get(t["txn_id"])
                if link and t["direction"] == "credit":
                    continue
                if link:
                    other = link["to_account"]
                else:
                    cp = t.get("counterparty") or {}
                    ent = self._entity_of(cp.get("key"))
                    other = ent or ("unk_cash" if t["channel"] in CASH else f"unk_{t['channel'].lower()}")
                    if other not in nodes:
                        label = cp.get("name") or cp.get("vpa") or ("Cash (deposits / withdrawals / ATM)"
                                                                    if other == "unk_cash"
                                                                    else f"Unidentified {t['channel']}")
                        nodes[other] = {"id": other, "kind": "entity" if other.startswith("ent_") else "counterparty",
                                        "label": label, "masked": cp.get("account_masked"), "n_txns": 0,
                                        "in_paise": 0, "out_paise": 0, "hit_count": 0,
                                        "related_party": bool(self._is_related(cp)), "case_account": False}
                src, dst = (other, a) if t["direction"] == "credit" else (a, other)
                amt = t["amount_paise"]
                nodes[src]["out_paise"] += amt
                nodes[dst]["in_paise"] += amt
                nodes[src]["n_txns"] += 1
                nodes[dst]["n_txns"] += 1
                if not nodes[other]["case_account"]:
                    nodes[other]["hit_count"] += len(txn_hits.get(t["txn_id"], []))
                flows.append({"txn_id": t["txn_id"], "doc_id": t["doc_id"], "date": t["date"], "source": src,
                              "target": dst, "amount_paise": amt, "channel": t["channel"],
                              "direction": t["direction"], "flagged": bool(txn_hits.get(t["txn_id"])),
                              "link_credit_txn": link["credit_txn"] if link else None})
        circular = [{"hit_id": h["hit_id"], "txn_ids": h["txn_ids"],
                     "accounts": sorted({self.txns[x]["account_key"] for x in h["txn_ids"] if x in self.txns})}
                    for h in self._hits() if h["rule_id"] == "heur_circular_flow"]
        return {"nodes": list(nodes.values()), "flows": flows, "transfer_links": self.links,
                "circular": circular, "layered": self.layered_chains()}

    def layered_chains(self, min_hops: int = 3, max_gap_days: int = 2, min_retained_pct: float = 85.0) -> list[dict]:
        """A -> B -> C -> ... across case accounts via transfer links, each hop leaving within max_gap_days of the
        previous arrival and keeping >= min_retained_pct of the starting amount (placeholders from
        heur_layering_chain, which is UNVERIFIED)."""
        out_links = defaultdict(list)
        for l in self.links:
            out_links[l["from_account"]].append(l)
        chains, seen = [], set()

        def walk(path):
            last = path[-1]
            ext = False
            for nxt in out_links[last["to_account"]]:
                if nxt in path or nxt["debit_date"] < last["credit_date"]:
                    continue
                if (_d(nxt["debit_date"]) - _d(last["credit_date"])).days > max_gap_days:
                    continue
                if 100 * nxt["amount_paise"] < min_retained_pct * path[0]["amount_paise"]:
                    continue
                ext = True
                walk(path + [nxt])
            if not ext and len(path) >= min_hops:
                key = tuple(x["debit_txn"] for x in path)
                if key not in seen:
                    seen.add(key)
                    accts = [path[0]["from_account"]] + [x["to_account"] for x in path]
                    chains.append({"chain_id": _h("ch_", *key, n=12), "hops": len(path),
                                   "txn_ids": [x[k] for x in path for k in ("debit_txn", "credit_txn")],
                                   "accounts": accts, "start_date": path[0]["debit_date"],
                                   "end_date": path[-1]["credit_date"], "start_paise": path[0]["amount_paise"],
                                   "end_paise": path[-1]["amount_paise"],
                                   "retained_pct": round(100 * path[-1]["amount_paise"] / path[0]["amount_paise"], 1),
                                   "note": "candidate chain matched by amount and date; for CA review"})
        for l in self.links:
            walk([l])
        # keep maximal chains only: drop a chain that is a contiguous part of a longer one
        keys = {c["chain_id"]: tuple(c["txn_ids"]) for c in chains}

        def inside(small, big):
            n = len(small)
            return n < len(big) and any(big[i:i + n] == small for i in range(0, len(big) - n + 1, 2))
        return [c for c in chains if not any(inside(keys[c["chain_id"]], keys[o["chain_id"]]) for o in chains)]

    # ------------------------------------------------------------------------------------------ trace
    def trace(self, txn_id: str, depth: int = 4, direction: str = "forward") -> dict:
        root = self.txns.get(txn_id)
        if root is None:
            return {"root": txn_id, "direction": direction, "nodes": [], "truncated": False, "error": "unknown_txn"}
        nodes, truncated = [], False
        limit = 400

        def emit(t, hop, parent, match, share):
            nodes.append({"txn_id": t["txn_id"], "account": t["account_key"], "date": t["date"],
                          "amount_paise": t["amount_paise"], "direction": t["direction"], "hop": hop,
                          "parent": parent, "match": match, "traced_paise": share,
                          "counterparty": (t.get("counterparty") or {}).get("name")})

        def forward(credit, hop, parent, amount):
            nonlocal truncated
            if hop > depth or len(nodes) >= limit:
                truncated = truncated or hop <= depth
                return
            tx = self.by_account[credit["account_key"]]
            i = next((k for k, x in enumerate(tx) if x["txn_id"] == credit["txn_id"]), None)
            if i is None:
                return
            left = amount
            for d in tx[i + 1:]:          # FIFO: debits after the credit consume it until it is used up
                if left <= 0:
                    break
                if d.get("direction") != "debit" or not d.get("amount_paise"):
                    continue
                take = min(left, d["amount_paise"])
                left -= take
                emit(d, hop, parent, "same_account_fifo", take)
                link = self._link_by_debit.get(d["txn_id"])
                if link and link["credit_txn"] in self.txns:
                    c = self.txns[link["credit_txn"]]
                    emit(c, hop, d["txn_id"], "transfer_link", take)
                    forward(c, hop + 1, c["txn_id"], take)

        def backward(debit, hop, parent, amount):
            nonlocal truncated
            if hop > depth or len(nodes) >= limit:
                truncated = truncated or hop <= depth
                return
            tx = self.by_account[debit["account_key"]]
            i = next((k for k, x in enumerate(tx) if x["txn_id"] == debit["txn_id"]), None)
            if i is None:
                return
            need = amount
            for c in reversed(tx[:i]):    # LIFO: the most recent credits before the debit funded it
                if need <= 0:
                    break
                if c.get("direction") != "credit" or not c.get("amount_paise"):
                    continue
                take = min(need, c["amount_paise"])
                need -= take
                emit(c, hop, parent, "same_account_lifo", take)
                link = self._link_by_credit.get(c["txn_id"])
                if link and link["debit_txn"] in self.txns:
                    d = self.txns[link["debit_txn"]]
                    emit(d, hop, c["txn_id"], "transfer_link", take)
                    backward(d, hop + 1, d["txn_id"], take)

        emit(root, 0, None, "root", root["amount_paise"])
        if direction == "forward":
            if root["direction"] == "debit":
                link = self._link_by_debit.get(root["txn_id"])
                if link and link["credit_txn"] in self.txns:
                    c = self.txns[link["credit_txn"]]
                    emit(c, 1, root["txn_id"], "transfer_link", root["amount_paise"])
                    forward(c, 2, c["txn_id"], root["amount_paise"])
            else:
                forward(root, 1, root["txn_id"], root["amount_paise"])
        else:
            if root["direction"] == "credit":
                link = self._link_by_credit.get(root["txn_id"])
                if link and link["debit_txn"] in self.txns:
                    d = self.txns[link["debit_txn"]]
                    emit(d, 1, root["txn_id"], "transfer_link", root["amount_paise"])
                    backward(d, 2, d["txn_id"], root["amount_paise"])
            else:
                backward(root, 1, root["txn_id"], root["amount_paise"])
        return {"root": txn_id, "direction": direction, "depth": depth, "nodes": nodes, "truncated": truncated,
                "method": "FIFO within an account (forward) / most-recent credits (backward); across case accounts "
                          "only via amount+date transfer links. An approximation for CA review."}

    # ------------------------------------------------------------------------------------------ 2. entities
    def entities(self) -> dict:
        _, txn_hits = self._hit_count_by()
        ents: dict[str, dict] = {}
        for a, tx in self.by_account.items():
            for t in tx:
                cp = t.get("counterparty") or {}
                k = cp.get("key")
                if not k or not t.get("amount_paise") or not t.get("direction"):
                    continue
                eid = self._entity_of(k)
                e = ents.setdefault(eid, {"id": eid, "keys": set(), "names": set(), "vpas": set(), "ifscs": set(),
                                          "accounts": set(), "n_txns": 0, "in_paise": 0, "out_paise": 0,
                                          "first_date": None, "last_date": None, "related_party": False,
                                          "related_note": None, "hit_count": 0})
                e["keys"].add(k)
                for f, s in (("name", "names"), ("vpa", "vpas"), ("ifsc", "ifscs")):
                    if cp.get(f):
                        e[s].add(cp[f])
                e["accounts"].add(a)
                e["n_txns"] += 1
                # in/out from the ENTITY's view: account credit = money from the entity
                e["out_paise" if t["direction"] == "credit" else "in_paise"] += t["amount_paise"]
                if t.get("date"):
                    e["first_date"] = min(filter(None, [e["first_date"], t["date"]]))
                    e["last_date"] = max(filter(None, [e["last_date"], t["date"]]))
                rel = self._is_related(cp)
                if rel:
                    e["related_party"], e["related_note"] = True, rel
                e["hit_count"] += len(txn_hits.get(t["txn_id"], []))
        out = []
        for e in ents.values():
            out.append({**e, "keys": sorted(e["keys"]), "names": sorted(e["names"]), "vpas": sorted(e["vpas"]),
                        "ifscs": sorted(e["ifscs"]), "accounts": sorted(e["accounts"])})
        out.sort(key=lambda e: -(e["in_paise"] + e["out_paise"]))
        common = [e["id"] for e in sorted(out, key=lambda e: (-len(e["accounts"]), -(e["in_paise"] + e["out_paise"])))
                  if len(e["accounts"]) >= 2]
        return {"entities": out, "common": common, "proposals": self._merge_proposals(out),
                "links": self._entity_links(out)}

    def _merge_proposals(self, ents: list[dict]) -> list[dict]:
        """Possible duplicates for the CA to accept/reject. Never applied automatically."""
        dec = self.decisions.get("merge", {})
        by_key = {k: e for e in ents for k in e["keys"]}
        props = {}

        def add(k1, k2, reason, score):
            if k1 == k2 or self._entity_of(k1) == self._entity_of(k2):
                return
            a, b = sorted((k1, k2))
            pid = _h("mp_", a, b, n=12)
            if pid in props and props[pid]["score"] >= score:
                return
            names = sorted(set(by_key[a]["names"]) | set(by_key[b]["names"])) if a in by_key and b in by_key else []
            props[pid] = {"id": pid, "keys": [a, b], "names": names, "reason": reason, "score": round(score, 2),
                          "status": dec.get(pid, {}).get("status", "proposed")}
        # same normalised name under different keys (e.g. VPA key vs name-only key in another statement)
        by_name = defaultdict(set)
        for t in self.txns.values():
            cp = t.get("counterparty") or {}
            if cp.get("key") and cp.get("name"):
                by_name[_norm(cp["name"])].add(cp["key"])
        for name, ks in by_name.items():
            ks = sorted(ks)
            for i in range(len(ks)):
                for j in range(i + 1, len(ks)):
                    add(ks[i], ks[j], "same_name", 0.9)
        # similar names (initials / spelling), only among names >= 6 chars, capped
        names = sorted(by_name)[:1500]
        for i, n1 in enumerate(names):
            if len(n1) < 6:
                continue
            for n2 in names[i + 1:]:
                if len(n2) < 6 or abs(len(n1) - len(n2)) > 6 or n1[:2] != n2[:2]:
                    continue
                r = SequenceMatcher(None, n1, n2).ratio()
                if r >= 0.85:
                    add(min(by_name[n1]), min(by_name[n2]), "similar_name", r * 0.8)
        # decided proposals stay listed with their status (so an accepted merge can be seen and undone)
        for pid, d in dec.items():
            if pid not in props and len(d.get("keys", [])) == 2:
                a, b = sorted(d["keys"])
                names = sorted(set(by_key.get(a, {}).get("names", [])) | set(by_key.get(b, {}).get("names", [])))
                props[pid] = {"id": pid, "keys": [a, b], "names": names, "reason": "decided", "score": 1.0,
                              "status": d.get("status", "proposed")}
        return sorted(props.values(), key=lambda p: (p["status"] == "proposed", -p["score"]))[:500]

    def _entity_links(self, ents: list[dict]) -> list[dict]:
        links = []
        agg = defaultdict(lambda: [0, 0])
        for l in self.links:
            k = (l["from_account"], l["to_account"])
            agg[k][0] += 1
            agg[k][1] += l["amount_paise"]
        links += [{"a": a, "b": b, "kind": "transfer", "count": c, "paise": p} for (a, b), (c, p) in agg.items()]
        for e in ents:
            if len(e["accounts"]) >= 2:
                for a in e["accounts"]:
                    links.append({"a": a, "b": e["id"], "kind": "shared_counterparty", "count": 1,
                                  "paise": e["in_paise"] + e["out_paise"]})
        names = {_norm(n): e["id"] for e in ents for n in e["names"]}
        for r in load_input("entity_links", self.inputs_dir)["rows"]:
            a = names.get(_norm(r["entity_a"]), "declared:" + r["entity_a"])
            b = names.get(_norm(r["entity_b"]), "declared:" + r["entity_b"])
            links.append({"a": a, "b": b, "kind": "declared", "relation": r.get("relation"),
                          "source": r.get("source"), "count": 1, "paise": 0})
        return links

    # ------------------------------------------------------------------------------------------ 3. sources
    def sources(self) -> dict:
        stmts = []
        cov = defaultdict(list)
        for s in self.statements:
            a = s["account"]["key"]
            p = s.get("period") or {}
            stmts.append({"doc_id": s["doc_id"], "account_key": a, "masked": s["account"].get("number_masked"),
                          "bank": s["account"].get("bank"), "period": p, "n_txns": len(s["transactions"]),
                          "verdict": s["verdict"], "reconciliation": s["reconciliation"]["status"]})
            if p.get("from") and p.get("to"):
                cov[a].append({"from": p["from"], "to": p["to"], "doc_id": s["doc_id"]})
        accounts = []
        for a, meta in self.account_meta.items():
            c = sorted(cov.get(a, []), key=lambda x: x["from"])
            gaps, overlaps = [], []
            for x, y in zip(c, c[1:]):
                gx = (_d(y["from"]) - _d(x["to"])).days
                if gx > 1:
                    gaps.append({"from": (_d(x["to"]) + timedelta(days=1)).isoformat(),
                                 "to": (_d(y["from"]) - timedelta(days=1)).isoformat(), "days": gx - 1})
                elif gx < 1:
                    overlaps.append({"from": y["from"], "to": min(x["to"], y["to"]),
                                     "doc_ids": [x["doc_id"], y["doc_id"]]})
            sig = defaultdict(int)
            for t in self.by_account[a]:
                sig[(t.get("date"), t.get("amount_paise"), t.get("direction"), t.get("balance_paise"))] += 1
            dup = sum(v - 1 for v in sig.values() if v > 1)
            accounts.append({"account_key": a, "masked": meta["masked"], "statements": len(meta["docs"]),
                             "coverage": c, "gaps": gaps, "overlaps": overlaps, "duplicate_txns": dup})
        inputs = {}
        for k in KINDS:
            d = load_input(k, self.inputs_dir)
            inputs[k] = {"rows": len(d["rows"]), "updated": d["updated"]}
        return {"statements": stmts, "accounts": accounts, "inputs": inputs,
                "input_formats": {k: ",".join(v) + "\n" + EXAMPLES[k] for k, v in KINDS.items()},
                "input_help": {"related_parties": "Case intelligence: known family, partners, own firms",
                               "declared_income": "Tax records: declared income per account and financial year",
                               "entity_links": "Corporate registry / tax / case intelligence links between parties"}}

    # ------------------------------------------------------------------------------------------ 4. risk
    def _hit_score(self, h: dict) -> float:
        w = RISK_WEIGHTS["reconciliation_break"] if h["rule_id"].startswith("dq_") else \
            RISK_WEIGHTS.get(h.get("rule_kind") or "heuristic", 1.0)
        if h.get("verification") != "verified":
            w *= RISK_WEIGHTS["unverified_factor"]
        return w

    def risk(self) -> dict:
        fdec = self.decisions.get("flag", {})
        hits = []
        acc = defaultdict(lambda: {"score": 0.0, "hits": 0, "by_kind": {"statutory": 0, "heuristic": 0},
                                   "rules": defaultdict(int), "breaks": 0,
                                   "review_status": {"open": 0, "explained": 0, "follow_up": 0, "not_relevant": 0}})
        ent = defaultdict(lambda: {"score": 0.0, "hits": 0, "accounts": set(), "label": None})
        for h in self._hits():
            sc = self._hit_score(h)
            d = fdec.get(h["hit_id"])
            st = (d or {}).get("status", "open")
            hits.append({**h, "score": sc, "decision": d})
            a = acc[h["account_key"]]
            if st != "not_relevant":
                a["score"] += sc
            a["hits"] += 1
            a["by_kind"][h.get("rule_kind") or "heuristic"] = a["by_kind"].get(h.get("rule_kind") or "heuristic", 0) + 1
            a["rules"][h["rule_id"]] += 1
            a["review_status"][st] += 1
            if h["rule_id"].startswith("dq_"):
                a["breaks"] += h["values"].get("row_breaks") or 1
            for tid in h["txn_ids"]:
                t = self.txns.get(tid)
                cp = (t or {}).get("counterparty") or {}
                eid = self._entity_of(cp.get("key"))
                if eid:
                    e = ent[eid]
                    e["score"] += sc / max(len(h["txn_ids"]), 1)
                    e["hits"] += 1
                    e["accounts"].add(t["account_key"])
                    e["label"] = e["label"] or cp.get("name") or cp.get("vpa")
        accounts = sorted(({"account_key": k, "masked": self.account_meta.get(k, {}).get("masked"),
                            "score": round(v["score"], 2), "hits": v["hits"], "by_kind": v["by_kind"],
                            "top_rules": [r for r, _ in sorted(v["rules"].items(), key=lambda x: -x[1])[:5]],
                            "breaks": v["breaks"], "review_status": v["review_status"]}
                           for k, v in acc.items()), key=lambda x: -x["score"])
        entities = sorted(({"id": k, "label": v["label"], "score": round(v["score"], 2), "hits": v["hits"],
                            "accounts": len(v["accounts"])} for k, v in ent.items()), key=lambda x: -x["score"])
        leads = []
        for x in accounts[:10]:
            leads.append({"kind": "account", "id": x["account_key"], "score": x["score"],
                          "why": x["top_rules"][:3] + (["reconciliation_break"] if x["breaks"] else [])})
        for x in entities[:10]:
            if x["accounts"] >= 2 or x["score"] >= 3:
                leads.append({"kind": "entity", "id": x["id"], "score": x["score"],
                              "why": ["in_%d_case_accounts" % x["accounts"]] if x["accounts"] >= 2 else ["flagged"]})
        leads.sort(key=lambda x: -x["score"])
        for i, l in enumerate(leads, 1):
            l["rank"] = i
        hits.sort(key=lambda h: -h["score"])
        return {"note": "Prioritisation aid for CA review — not a risk verdict or finding.",
                "weights": RISK_WEIGHTS, "accounts": accounts, "entities": entities[:200], "hits": hits,
                "leads": leads}

    # ------------------------------------------------------------------------------------------ 5. timeline
    def timeline(self, account_key: str) -> dict:
        tx = self.by_account.get(account_key, [])
        _, txn_hits = self._hit_count_by()
        days: dict[str, dict] = {}
        months: dict[str, dict] = {}
        events = []
        for t in tx:
            if not t.get("date"):
                continue
            d = days.setdefault(t["date"], {"date": t["date"], "credits_paise": 0, "debits_paise": 0,
                                            "cash_in_paise": 0, "cash_out_paise": 0, "end_balance_paise": None,
                                            "n": 0, "hit_ids": []})
            m = months.setdefault(t["date"][:7], {"month": t["date"][:7], "credits_paise": 0, "debits_paise": 0,
                                                  "cash_in_paise": 0, "cash_out_paise": 0, "n": 0})
            amt = t.get("amount_paise") or 0
            for bucket in (d, m):
                bucket["n"] += 1
                if t.get("direction") == "credit":
                    bucket["credits_paise"] += amt
                    if t["channel"] in CASH:
                        bucket["cash_in_paise"] += amt
                elif t.get("direction") == "debit":
                    bucket["debits_paise"] += amt
                    if t["channel"] in CASH:
                        bucket["cash_out_paise"] += amt
            if t.get("balance_paise") is not None:
                d["end_balance_paise"] = t["balance_paise"]
            hid = txn_hits.get(t["txn_id"], [])
            d["hit_ids"] += [h for h in hid if h not in d["hit_ids"]]
            kinds = []
            if t["reconciliation"]["status"] == "break":
                kinds.append("break")
            if hid:
                kinds.append("flagged")
            if t["txn_id"] in self._link_by_debit or t["txn_id"] in self._link_by_credit:
                kinds.append("transfer_link")
            if t["channel"] in CASH and amt >= LARGE_PAISE // 2:
                kinds.append("cash")
            if amt >= LARGE_PAISE:
                kinds.append("large")
            rules = sorted({h["rule_id"] for h in self._hits() if h["hit_id"] in hid})
            for k in kinds[:1]:
                events.append({"date": t["date"], "txn_id": t["txn_id"], "kind": k, "kinds": kinds,
                               "amount_paise": amt, "direction": t.get("direction"), "rule_ids": rules})
        return {"account_key": account_key, "masked": self.account_meta.get(account_key, {}).get("masked"),
                "days": sorted(days.values(), key=lambda x: x["date"]), "events": events,
                "monthly": sorted(months.values(), key=lambda x: x["month"])}
