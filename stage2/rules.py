"""Rules engine: transactions -> FLAGS FOR CA REVIEW (never findings that anyone committed an offence).

Thresholds come from rules/transaction_rules.yaml (each with source law, source URL, access date, verification).
Each hit cites its rule id, the law, the verification status and the exact transactions it rests on.
Rules with no detector (they need data a statement does not have, e.g. declared income, NPO status, wire
transfers, KYC records) are listed under not_implemented with the reason — never silently ignored.
Income-tax references: transactions on/after 2026-04-01 cite the Income-tax Act 2025 section, earlier ones the
1961 Act (both are in each rule's source_law text).
Logs: rule ids and counts only.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Callable

import yaml

from stage1.logging_setup import log_event

ROOT = Path(__file__).resolve().parents[1]
CASH_IN = {"CASH_DEPOSIT"}
CASH_OUT = {"CASH_WITHDRAWAL", "ATM"}
TRANSFER_CH = {"NEFT", "RTGS", "IMPS", "UPI", "CHEQUE", "TRANSFER"}
IT_ACT_2025_FROM = "2026-04-01"
NOT_IMPLEMENTED = {
    "pml_npo_receipts_gt_10l": "needs_account_type_npo",
    "pml_counterfeit_or_forgery_cash": "not_visible_in_statement",
    "pml_str_unusual_complexity": "judgement_only",
    "pml_cross_border_wire_gt_5l": "no_wire_channel_in_statements",
    "pml_immovable_property_50l": "needs_purpose_of_payment",
    "pml_record_retention_5y": "process_rule_not_transaction_rule",
    "pml_str_timeline": "process_rule_not_transaction_rule",
    "pml_occasional_txn_cdd_50k": "needs_kyc_records",
    "rbi_kyc_third_party_cheque_then_cash": "covered_by_heur_cheque_credit_then_cash_out",
    "rbi_kyc_shell_company_pattern": "judgement_only",
    "rbi_kyc_dd_remittance_50k_not_cash": "needs_dd_identification",
    "rbi_kyc_pan_form60_rule114b": "covered_by_it_rule114b_pan_quoting",
    "rbi_kyc_risk_review_6m": "process_rule_not_transaction_rule",
    "rbi_kyc_monitor_high_turnover_vs_balance": "covered_by_heur_turnover_to_balance",
    "it_269ss_loan_deposit_cash_20k": "needs_loan_identification",
    "it_269t_loan_repay_cash_20k": "needs_loan_identification",
    "it_40a3_cash_expense_10k": "covered_by_heur_cash_expense_possible_40a3",
    "it_68_unexplained_credit": "needs_explanations_from_assessee",
    "heur_profile_mismatch": "needs_declared_income_case_input",
    "heur_third_party_credits_cash": "depositor_not_in_statement",
    "heur_many_small_cash_deposits": "location_not_parsed",
    "heur_similar_amount_cheques": "pending",
    "heur_unusual_spike_vs_history": "pending",
    "heur_layering_chain": "after_money_map",
    "heur_smurfing_mules": "pending",
    "heur_high_risk_geography_wire": "no_wire_channel_in_statements",
}


def load_rules(cfg: dict) -> dict[str, dict]:
    p = Path(cfg.get("stage2", {}).get("rules_file", "rules/transaction_rules.yaml"))
    p = p if p.is_absolute() else ROOT / p
    data = yaml.safe_load(p.read_text(encoding="utf-8"))
    rules = data["rules"] if isinstance(data, dict) else data
    return {r["id"]: r for r in rules}


def _d(s: str) -> date:
    return date.fromisoformat(s)


def _fy(s: str) -> str:
    d = _d(s)
    y = d.year if d.month >= 4 else d.year - 1
    return f"FY{y}-{(y + 1) % 100:02d}"


def _cmp(value: int, threshold_rupees: float, op: str) -> bool:
    t = int(round(threshold_rupees * 100))
    return value > t if op == ">" else value >= t


def _rs(paise: int) -> float:
    return round(paise / 100, 2)


def _hit_id(rule_id: str, account_key: str, txns: list[dict], values: dict) -> str:
    """Stable across reruns (same rule + same cited transactions -> same id), so CA decisions stay attached."""
    import hashlib

    basis = "|".join([rule_id, account_key, ",".join(sorted(t["txn_id"] for t in txns)),
                      json.dumps({k: v for k, v in values.items() if isinstance(v, str)}, sort_keys=True)])
    return "h_" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:12]


class _Ctx:
    def __init__(self, rules: dict[str, dict]):
        self.rules, self.hits, self.extra = rules, [], {}

    def hit(self, rule_id: str, account_key: str, txns: list[dict], values: dict, message: str) -> None:
        r = self.rules[rule_id]
        dates = sorted(t["date"] for t in txns if t.get("date"))
        law = r.get("source_law", "")
        it_note = None
        if rule_id.startswith("it_") and dates:
            it_note = "Income-tax Act 2025" if dates[-1] >= IT_ACT_2025_FROM else "Income-tax Act 1961"
        self.hits.append({
            "hit_id": _hit_id(rule_id, account_key, txns, values), "rule_id": rule_id, "rule_title": r.get("title"),
            "rule_kind": r.get("kind"), "verification": r.get("verification"),
            "account_key": account_key, "txn_ids": [t["txn_id"] for t in txns],
            "window": {"from": dates[0] if dates else None, "to": dates[-1] if dates else None},
            "values": values, "source_law": law, "applicable_act": it_note,
            "source_url": r.get("source_url"), "accessed": str(r.get("accessed")),
            "message": message + " — flag for CA review, not a finding of any offence.",
        })


def _usable(stmts: list[dict]) -> dict[str, list[dict]]:
    """Per account: dated, directed, amounted transactions, date-sorted (statements of one account merged)."""
    acc: dict[str, list[dict]] = defaultdict(list)
    seen = set()
    for s in stmts:
        for t in s["transactions"]:
            if t.get("date") and t.get("direction") and t.get("amount_paise"):
                if t["txn_id"] in seen:
                    continue
                seen.add(t["txn_id"])
                acc[t["account_key"]].append(t)
    for k in acc:
        acc[k].sort(key=lambda t: (t["date"], t["seq"]))
    return acc


# ------------------------------------------------------------------------------------------------ detectors
def r_ctr_single(c: _Ctx, acc: str, tx: list[dict]) -> None:
    th = c.rules["pml_ctr_single_cash_gt_10l"]["threshold"]
    for t in tx:
        if t["channel"] in CASH_IN | CASH_OUT and _cmp(t["amount_paise"], th["amount"], th.get("operator", ">")):
            c.hit("pml_ctr_single_cash_gt_10l", acc, [t], {"amount_inr": _rs(t["amount_paise"])},
                  "Single cash transaction above the CTR threshold")


def r_ctr_month(c: _Ctx, acc: str, tx: list[dict]) -> None:
    th = c.rules["pml_ctr_integrally_connected_month"]["threshold"]
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for t in tx:
        if t["channel"] in CASH_IN | CASH_OUT and not _cmp(t["amount_paise"], th["each_below"], ">="):
            groups[(t["date"][:7], t["direction"])].append(t)
    for (month, direction), g in groups.items():
        total = sum(t["amount_paise"] for t in g)
        if len(g) >= 2 and _cmp(total, th["monthly_aggregate_above"], ">"):
            c.hit("pml_ctr_integrally_connected_month", acc, g,
                  {"month": month, "direction": direction, "count": len(g), "total_inr": _rs(total)},
                  f"Cash {direction}s each below ₹10 lakh but together above ₹10 lakh in {month}")


def r_269st(c: _Ctx, acc: str, tx: list[dict]) -> None:
    th = c.rules["it_269st_cash_receipt_2l"]["threshold"]
    by_day: dict[str, list[dict]] = defaultdict(list)
    for t in tx:
        if t["channel"] in CASH_IN and t["direction"] == "credit":
            by_day[t["date"]].append(t)
    for day, g in by_day.items():
        total = sum(t["amount_paise"] for t in g)
        if _cmp(total, th["amount"], th.get("operator", ">=")):
            c.hit("it_269st_cash_receipt_2l", acc, g, {"day": day, "count": len(g), "total_inr": _rs(total)},
                  "Cash credited in one day at or above ₹2 lakh — check source of the cash")


def r_114b(c: _Ctx, acc: str, tx: list[dict]) -> None:
    th = c.rules["it_rule114b_pan_quoting"]["threshold"]
    by_day: dict[str, list[dict]] = defaultdict(list)
    for t in tx:
        if t["channel"] in CASH_IN and t["direction"] == "credit":
            by_day[t["date"]].append(t)
    for day, g in by_day.items():
        total = sum(t["amount_paise"] for t in g)
        if _cmp(total, th["cash_deposit_per_day"], th.get("operator", ">")):
            c.hit("it_rule114b_pan_quoting", acc, g, {"day": day, "total_inr": _rs(total)},
                  "Cash deposits in one day above the PAN-quoting limit")


def r_114e(c: _Ctx, acc: str, tx: list[dict]) -> None:
    th = c.rules["it_rule114e_sft_cash_10l"]["threshold"]
    by_fy: dict[str, list[dict]] = defaultdict(list)
    for t in tx:
        if t["channel"] in CASH_IN and t["direction"] == "credit":
            by_fy[_fy(t["date"])].append(t)
    for fy, g in by_fy.items():
        total = sum(t["amount_paise"] for t in g)
        if _cmp(total, th["savings_cash_deposits_per_fy"], th.get("operator", ">=")):
            c.hit("it_rule114e_sft_cash_10l", acc, g, {"fy": fy, "count": len(g), "total_inr": _rs(total)},
                  f"Cash deposits in {fy} at or above the SFT reporting level (savings-account band)")


def r_194n(c: _Ctx, acc: str, tx: list[dict]) -> None:
    th = c.rules["it_194n_cash_withdrawal_tds_1cr"]["threshold"]
    by_fy: dict[str, list[dict]] = defaultdict(list)
    for t in tx:
        if t["channel"] in CASH_OUT and t["direction"] == "debit":
            by_fy[_fy(t["date"])].append(t)
    for fy, g in by_fy.items():
        total = sum(t["amount_paise"] for t in g)
        if _cmp(total, th["amount"], th.get("operator", ">")):
            c.hit("it_194n_cash_withdrawal_tds_1cr", acc, g, {"fy": fy, "total_inr": _rs(total)},
                  f"Cash withdrawals in {fy} above ₹1 crore")


def r_40a3(c: _Ctx, acc: str, tx: list[dict]) -> None:
    th = c.rules["heur_cash_expense_possible_40a3"]["threshold"]
    by_day: dict[str, list[dict]] = defaultdict(list)
    for t in tx:
        if t["channel"] in CASH_OUT and t["direction"] == "debit":
            by_day[t["date"]].append(t)
    for day, g in by_day.items():
        total = sum(t["amount_paise"] for t in g)
        if _cmp(total, th["day_total"], ">"):
            c.hit("heur_cash_expense_possible_40a3", acc, g, {"day": day, "total_inr": _rs(total)},
                  "Cash withdrawn in one day above ₹10,000 — possible cash expense (relevant only for business)")


def r_structuring(c: _Ctx, acc: str, tx: list[dict]) -> None:
    th = c.rules["heur_structuring_below_threshold"]["threshold"]
    cash = [t for t in tx if t["channel"] in CASH_IN | CASH_OUT]
    for band in th["bands"]:
        lo = band * (1 - th["below_pct"] / 100)
        near = [t for t in cash if lo * 100 <= t["amount_paise"] < band * 100]
        i = 0
        while i < len(near):
            j = i
            while j + 1 < len(near) and (_d(near[j + 1]["date"]) - _d(near[i]["date"])).days <= th["window_days"]:
                j += 1
            if j - i + 1 >= th["min_count"]:
                g = near[i:j + 1]
                c.hit("heur_structuring_below_threshold", acc, g,
                      {"band_inr": band, "count": len(g), "total_inr": _rs(sum(t["amount_paise"] for t in g))},
                      f"{len(g)} cash transactions just below ₹{band:,} within {th['window_days']} days")
                i = j + 1
            else:
                i += 1


def r_same_day_split(c: _Ctx, acc: str, tx: list[dict]) -> None:
    th = c.rules["heur_same_day_split_cash"]["threshold"]
    cash = [t for t in tx if t["channel"] in CASH_IN and t["direction"] == "credit"]
    for limit in th["thresholds"]:
        used: set[str] = set()
        for i, t in enumerate(cash):
            if t["txn_id"] in used or t["amount_paise"] >= limit * 100:
                continue
            g = [u for u in cash[i:] if u["amount_paise"] < limit * 100
                 and (_d(u["date"]) - _d(t["date"])).days <= th["max_gap_days"]]
            total = sum(u["amount_paise"] for u in g)
            if len(g) >= th["min_rows"] and total >= limit * 100:
                used |= {u["txn_id"] for u in g}
                c.hit("heur_same_day_split_cash", acc, g, {"limit_inr": limit, "count": len(g),
                                                            "total_inr": _rs(total)},
                      f"Cash deposits each below ₹{limit:,} that together reach it within "
                      f"{th['max_gap_days'] + 1} day(s)")


def r_round(c: _Ctx, acc: str, tx: list[dict]) -> None:
    th = c.rules["heur_round_amounts"]["threshold"]
    big = [t for t in tx if t["amount_paise"] >= th["min_amount"] * 100]
    rnd = [t for t in big if t["amount_paise"] % (min(th["round_multiple"]) * 100) == 0]
    if len(rnd) >= th["min_rows"] and big and 100 * len(rnd) / len(big) >= th["share_of_rows_pct"]:
        c.hit("heur_round_amounts", acc, rnd, {"round_rows": len(rnd), "rows_considered": len(big),
                                                "share_pct": round(100 * len(rnd) / len(big), 1)},
              "High share of round-figure amounts")


def r_rapid(c: _Ctx, acc: str, tx: list[dict]) -> None:
    th = c.rules["heur_rapid_in_out"]["threshold"]
    days = max(1, round(th["within_hours"] / 24))
    for i, t in enumerate(tx):
        if t["direction"] != "credit" or t["amount_paise"] < th["min_amount"] * 100:
            continue
        outs, total = [], 0
        for u in tx[i + 1:]:
            if (_d(u["date"]) - _d(t["date"])).days > days:
                break
            if u["direction"] == "debit":
                outs.append(u)
                total += u["amount_paise"]
                if total * 100 >= th["out_in_pct"] * t["amount_paise"]:
                    break
        if outs and total * 100 >= th["out_in_pct"] * t["amount_paise"]:
            c.hit("heur_rapid_in_out", acc, [t] + outs,
                  {"credit_inr": _rs(t["amount_paise"]), "out_inr": _rs(total),
                   "out_pct": round(100 * total / t["amount_paise"], 1), "within_days": days},
                  f"{round(100 * total / t['amount_paise'])}% of a credit left the account within {days} day(s)")


def _monthly(tx: list[dict]) -> dict[str, list[dict]]:
    m: dict[str, list[dict]] = defaultdict(list)
    for t in tx:
        m[t["date"][:7]].append(t)
    return m


def _avg_balance(g: list[dict]) -> float | None:
    b = [t["balance_paise"] for t in g if t.get("balance_paise") is not None]
    return sum(b) / len(b) if b else None


def r_pass_through(c: _Ctx, acc: str, tx: list[dict]) -> None:
    th = c.rules["heur_pass_through_account"]["threshold"]
    for month, g in _monthly(tx).items():
        cr = sum(t["amount_paise"] for t in g if t["direction"] == "credit")
        dr = sum(t["amount_paise"] for t in g if t["direction"] == "debit")
        avg = _avg_balance(g)
        if cr < th["min_total_credits"] * 100 or avg is None:
            continue
        retained = 100 * (cr - dr) / cr
        ratio = cr / max(avg, 100)
        if ratio >= th["turnover_to_avg_balance"] and retained <= th["retained_pct_max"]:
            c.hit("heur_pass_through_account", acc, g, {"month": month, "credits_inr": _rs(cr), "debits_inr": _rs(dr),
                                                         "turnover_to_avg_balance": round(ratio, 1),
                                                         "retained_pct": round(retained, 1)},
                  f"In {month} money came in and went out with little retained (conduit pattern)")


def r_turnover(c: _Ctx, acc: str, tx: list[dict]) -> None:
    th = c.rules["heur_turnover_to_balance"]["threshold"]
    for month, g in _monthly(tx).items():
        cr = sum(t["amount_paise"] for t in g if t["direction"] == "credit")
        avg = _avg_balance(g)
        if avg is None or cr == 0:
            continue
        ratio = cr / max(avg, 100)
        if ratio >= th["ratio"] and cr >= 10_000_000:   # ignore tiny accounts (₹1 lakh credits)
            c.hit("heur_turnover_to_balance", acc, g, {"month": month, "credits_inr": _rs(cr),
                                                        "avg_balance_inr": _rs(int(avg)), "ratio": round(ratio, 1)},
                  f"Credits in {month} are {round(ratio)}x the average balance")


def r_dormant(c: _Ctx, acc: str, tx: list[dict]) -> None:
    th = c.rules["heur_dormant_revival"]["threshold"]
    for a, b in zip(tx, tx[1:]):
        gap = (_d(b["date"]) - _d(a["date"])).days
        if gap >= th["dormant_days"]:
            win = [t for t in tx if 0 <= (_d(t["date"]) - _d(b["date"])).days <= th["revival_window_days"]]
            total = sum(t["amount_paise"] for t in win)
            if total >= th["revival_amount"] * 100:
                c.hit("heur_dormant_revival", acc, win, {"gap_days": gap, "revival_total_inr": _rs(total)},
                      f"Account quiet for {gap} days, then ₹{_rs(total):,.2f} moved within "
                      f"{th['revival_window_days']} days")


def _fan(c: _Ctx, acc: str, tx: list[dict], rule_id: str, direction: str) -> None:
    th = c.rules[rule_id]["threshold"]
    g = [t for t in tx if t["direction"] == direction and (t.get("counterparty") or {}).get("key")]
    done: set[str] = set()
    for i, t in enumerate(g):
        if t["txn_id"] in done:
            continue
        win = [u for u in g[i:] if (_d(u["date"]) - _d(t["date"])).days <= th["window_days"]]
        cps = {u["counterparty"]["key"] for u in win}
        total = sum(u["amount_paise"] for u in win)
        if len(cps) >= th["min_counterparties"] and total >= th["min_total"] * 100:
            if "max_single_pct_of_total" in th:
                top = max(sum(u["amount_paise"] for u in win if u["counterparty"]["key"] == k) for k in cps)
                if 100 * top / total > th["max_single_pct_of_total"]:
                    continue
            done |= {u["txn_id"] for u in win}
            word = "senders" if direction == "credit" else "receivers"
            c.hit(rule_id, acc, win, {"counterparties": len(cps), "total_inr": _rs(total),
                                      "window_days": th["window_days"]},
                  f"{len(cps)} different {word} within {th['window_days']} days")


def r_many_to_one(c: _Ctx, acc: str, tx: list[dict]) -> None:
    _fan(c, acc, tx, "heur_many_to_one", "credit")


def r_one_to_many(c: _Ctx, acc: str, tx: list[dict]) -> None:
    _fan(c, acc, tx, "heur_one_to_many", "debit")


def r_cash_intensive(c: _Ctx, acc: str, tx: list[dict]) -> None:
    th = c.rules["heur_cash_intensive"]["threshold"]
    cr = [t for t in tx if t["direction"] == "credit"]
    tot = sum(t["amount_paise"] for t in cr)
    cash = [t for t in cr if t["channel"] in CASH_IN]
    cs = sum(t["amount_paise"] for t in cash)
    if tot >= th["min_total_credits"] * 100 and 100 * cs / tot >= th["cash_share_of_credits_pct"]:
        c.hit("heur_cash_intensive", acc, cash, {"cash_share_pct": round(100 * cs / tot, 1),
                                                  "cash_credits_inr": _rs(cs), "total_credits_inr": _rs(tot)},
              f"Cash is {round(100 * cs / tot)}% of all credits")


def r_cheque_then_cash(c: _Ctx, acc: str, tx: list[dict]) -> None:
    th = c.rules["heur_cheque_credit_then_cash_out"]["threshold"]
    for i, t in enumerate(tx):
        if t["direction"] != "credit" or t["channel"] != "CHEQUE" or t["amount_paise"] < th["min_cheque_credit"] * 100:
            continue
        outs = [u for u in tx[i + 1:] if u["direction"] == "debit" and u["channel"] in CASH_OUT
                and (_d(u["date"]) - _d(t["date"])).days <= th["within_days"]]
        total = sum(u["amount_paise"] for u in outs)
        if outs and 100 * total >= th["cash_out_pct"] * t["amount_paise"]:
            c.hit("heur_cheque_credit_then_cash_out", acc, [t] + outs,
                  {"cheque_inr": _rs(t["amount_paise"]), "cash_out_inr": _rs(total)},
                  f"Cheque credit followed by cash withdrawals of {round(100 * total / t['amount_paise'])}% "
                  f"within {th['within_days']} days")


PER_ACCOUNT: dict[str, Callable] = {
    "pml_ctr_single_cash_gt_10l": r_ctr_single, "pml_ctr_integrally_connected_month": r_ctr_month,
    "it_269st_cash_receipt_2l": r_269st, "it_rule114b_pan_quoting": r_114b, "it_rule114e_sft_cash_10l": r_114e,
    "it_194n_cash_withdrawal_tds_1cr": r_194n, "heur_cash_expense_possible_40a3": r_40a3,
    "heur_structuring_below_threshold": r_structuring, "heur_same_day_split_cash": r_same_day_split,
    "heur_round_amounts": r_round, "heur_rapid_in_out": r_rapid, "heur_pass_through_account": r_pass_through,
    "heur_turnover_to_balance": r_turnover, "heur_dormant_revival": r_dormant,
    "heur_many_to_one": r_many_to_one, "heur_one_to_many": r_one_to_many,
    "heur_cash_intensive": r_cash_intensive, "heur_cheque_credit_then_cash_out": r_cheque_then_cash,
}


# ------------------------------------------------------------------------------------------------ cross-account
def transfer_links(accts: dict[str, list[dict]], max_days: int = 2) -> list[dict]:
    """Candidate transfers between two case accounts: a debit in A and a credit of the SAME amount in B within
    max_days. Candidates only (amount + date match), recorded with how they matched."""
    credits = defaultdict(list)
    for a, tx in accts.items():
        for t in tx:
            if t["direction"] == "credit" and t["channel"] in TRANSFER_CH:
                credits[t["amount_paise"]].append((a, t))
    links = []
    for a, tx in accts.items():
        for t in tx:
            if t["direction"] != "debit" or t["channel"] not in TRANSFER_CH:
                continue
            for b, u in credits.get(t["amount_paise"], []):
                if b != a and 0 <= (_d(u["date"]) - _d(t["date"])).days <= max_days:
                    links.append({"from_account": a, "to_account": b, "debit_txn": t["txn_id"],
                                  "credit_txn": u["txn_id"], "amount_paise": t["amount_paise"],
                                  "debit_date": t["date"], "credit_date": u["date"], "match": "amount_and_date"})
    return links


def r_circular(c: _Ctx, accts: dict[str, list[dict]], links: list[dict]) -> None:
    th = c.rules["heur_circular_flow"]["threshold"]
    by_id = {t["txn_id"]: t for tx in accts.values() for t in tx}
    out_links = defaultdict(list)
    for l in links:
        out_links[l["from_account"]].append(l)
    reported: set[tuple] = set()
    for l1 in links:              # A -> B -> ... -> A, up to max_hops
        stack = [(l1, [l1])]
        while stack:
            cur, path = stack.pop()
            if len(path) > th["max_hops"]:
                continue
            for nxt in out_links[cur["to_account"]]:
                if nxt in path or nxt["debit_date"] < cur["credit_date"]:
                    continue
                if (_d(nxt["credit_date"]) - _d(l1["debit_date"])).days > th["max_days"]:
                    continue
                p2 = path + [nxt]
                if nxt["to_account"] == l1["from_account"] and \
                        100 * nxt["amount_paise"] >= th["return_pct_min"] * l1["amount_paise"]:
                    key = tuple(sorted(x["debit_txn"] for x in p2))
                    if key not in reported:
                        reported.add(key)
                        txs = [by_id[x[k]] for x in p2 for k in ("debit_txn", "credit_txn")]
                        c.hit("heur_circular_flow", l1["from_account"], txs,
                              {"hops": len(p2), "out_inr": _rs(l1["amount_paise"]),
                               "back_inr": _rs(nxt["amount_paise"])},
                              f"Money left this account and came back through {len(p2)} transfer(s) "
                              "between case accounts (matched by amount and date)")
                elif len(p2) < th["max_hops"]:
                    stack.append((nxt, p2))


def r_recon(c: _Ctx, stmts: list[dict]) -> None:
    for s in stmts:
        rc = s["reconciliation"]
        if rc["status"] == "break":
            br = set(rc["break_txn_ids"])
            c.hit("dq_balance_reconciliation_break", s["account"]["key"],
                  [t for t in s["transactions"] if t["txn_id"] in br],
                  {"row_breaks": rc["row_breaks"], "statement_diff_inr": None if rc["check"]["diff_paise"] is None
                   else _rs(rc["check"]["diff_paise"])},
                  "Balances do not reconcile: extracted data may be wrong or the statement altered")


# ------------------------------------------------------------------------------------------------ entry
def r_profile_mismatch(c: _Ctx, accts: dict[str, list[dict]], stmts: list[dict], inputs_dir) -> int:
    """Credits in a financial year vs the declared income the investigator entered (case input declared_income).
    Transfers between case accounts are excluded from credits. Returns rows of declared income used."""
    from stage2.case_inputs import load_input

    rows = load_input("declared_income", inputs_dir)["rows"] if inputs_dir else []
    if not rows:
        return 0
    th = c.rules["heur_profile_mismatch"]["threshold"]
    masked = {s["account"]["key"]: s["account"].get("number_masked") for s in stmts}
    linked = {l for l in c.extra.get("linked_credit_txns", set())}
    for r in rows:
        who = r["account_key_or_masked"]
        accs = [a for a in accts if a == who or (masked.get(a) and masked[a] == who)]
        for a in accs:
            cr = [t for t in accts[a] if t["direction"] == "credit" and _fy(t["date"]) == r["financial_year"]
                  and t["txn_id"] not in linked]
            total = sum(t["amount_paise"] for t in cr)
            dec = r["declared_income_paise"]
            if dec > 0 and total >= th["annual_credits_to_declared_income"] * dec:
                c.hit("heur_profile_mismatch", a, cr, {"fy": r["financial_year"], "credits_inr": _rs(total),
                                                       "declared_inr": _rs(dec), "ratio": round(total / dec, 2)},
                      f"Credits in {r['financial_year']} are {round(total / dec, 1)}x the declared income entered "
                      "for this account")
    return len(rows)


def run_rules(stmts: list[dict], cfg: dict, inputs_dir=None) -> dict:
    rules = load_rules(cfg)
    c = _Ctx(rules)
    accts = _usable(stmts)
    for acc, tx in accts.items():
        for rid, fn in PER_ACCOUNT.items():
            if rid in rules:
                fn(c, acc, tx)
    links = transfer_links(accts)
    if "heur_circular_flow" in rules:
        r_circular(c, accts, links)
    if "dq_balance_reconciliation_break" in rules:
        r_recon(c, stmts)
    c.extra["linked_credit_txns"] = {l["credit_txn"] for l in links}
    implemented = set(PER_ACCOUNT) | {"heur_circular_flow", "dq_balance_reconciliation_break"}
    if "heur_profile_mismatch" in rules and r_profile_mismatch(c, accts, stmts, inputs_dir):
        implemented.add("heur_profile_mismatch")
    not_impl = [{"rule_id": rid, "reason": NOT_IMPLEMENTED.get(rid, "pending")}
                for rid in rules if rid not in implemented]
    counts = defaultdict(int)
    for h in c.hits:
        counts[h["rule_id"]] += 1
    log_event("stage2_rules", status="done", hits=len(c.hits), accounts=len(accts), transfer_links=len(links),
              rules_run=len(implemented & set(rules)), rules_not_implemented=len(not_impl))
    return {"note": "Flags for CA review — not findings of any offence. Heuristic thresholds are placeholders.",
            "hits": c.hits, "hit_counts": dict(counts), "transfer_links": links,
            "not_implemented": not_impl, "rules_run": sorted(implemented & set(rules))}


def write_hits(result: dict, out_dir: str | Path) -> Path:
    """rule_hits.json + rules_audit.jsonl (one line per hit: ids, rule, numbers; no narration text)."""
    import time

    p = Path(out_dir) / "rule_hits.json"
    p.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    with (Path(out_dir) / "rules_audit.jsonl").open("w", encoding="utf-8") as f:
        for h in result["hits"]:
            f.write(json.dumps({"ts": round(time.time(), 3), "step": "rule", "decision": "hit",
                                "hit_id": h["hit_id"], "rule_id": h["rule_id"], "account_key": h["account_key"],
                                "txn_ids": h["txn_ids"], "verification": h["verification"],
                                "values": {k: v for k, v in h["values"].items()
                                           if isinstance(v, (int, float)) or v is None}}) + "\n")
    return p
