"""PROJECT 2 - Nostro cash & custody position reconciliation from raw SWIFT messages.

CASH:  internal cash ledger  vs  MT950 bank statements (USD / EUR / GBP / INR)
  pass 1  our reference on the statement line          -> one-to-one
  pass 2  hint match for non-trade items (DIV / CHG)    -> ISIN or text in the narrative
  pass 3  amount + value date                           -> one-to-one, no reference
  pass 4  NETTING: one bank movement = several trades   -> subset-sum search per counterparty/day
  then    classify what is left (failed trade? unbooked bank charge? withholding tax?)
  proof   bank balance vs ledger balance fully explained to 0.00

POSITIONS:  internal books  vs  MT535 custodian holdings
  differences explained by failed (unsettled) trades are timing; whatever is left
  is a real break, and a clean ratio (2:1, 3:1...) is flagged as a likely unbooked
  corporate action.
"""
import json
import re
from itertools import combinations

import pandas as pd

from common.excel import save_report
from common.settings import AMOUNT_ABS_TOL, AMOUNT_REL_TOL, AS_OF, DATA_DIR, OUTPUT_DIR, SWIFT_DIR
from common.utils import business_days_between, norm_ref, to_usd, within_tol
from p2_cash_position_recon.swift_parser import parse_mt535, parse_mt950

WHT_RATES = {0.85: "US 15% treaty rate", 0.70: "US 30% statutory rate", 0.75: "FR 25% rate",
             0.73625: "DE 26.375% rate", 0.80: "20% rate", 0.90: "10% rate"}


# ------------------------------------------------------------------ load inputs
def load_statements():
    stmts = [parse_mt950(f.read_text(encoding="ascii"), f.name) for f in sorted(SWIFT_DIR.glob("MT950_*.fin"))]
    integrity, entries, last = [], [], {}
    for s in stmts:
        prev = last.get(s["account"])
        continuity = prev is None or abs(prev["closing"]["amount"] - s["opening"]["amount"]) < 0.005
        seq_ok = prev is None or int(s["stmt_no"].split("/")[0]) == int(prev["stmt_no"].split("/")[0]) + 1
        integrity.append(dict(file=s["source"], account=s["account"], ccy=s["ccy"], stmt_no=s["stmt_no"],
                              statement_date=pd.Timestamp(s["closing"]["date"]), opening=s["opening"]["amount"],
                              entries=len(s["entries"]), closing=s["closing"]["amount"],
                              check="PASS" if s["balance_check"] and continuity and seq_ok else "FAIL",
                              detail="" if s["balance_check"] and continuity and seq_ok else
                              f"balance={s['balance_check']} continuity={continuity} sequence={seq_ok}"))
        last[s["account"]] = s
        for e in s["entries"]:
            entries.append(dict(ccy=s["ccy"], account=s["account"], file=s["source"], **e))
    ent = pd.DataFrame(entries)
    ent.insert(0, "stmt_id", [f"S{i:05d}" for i in range(1, len(ent) + 1)])
    bank = {acc: dict(ccy=s["ccy"], opening=stmts_first["opening"]["amount"], closing=s["closing"]["amount"])
            for acc, s in last.items()
            for stmts_first in [next(x for x in stmts if x["account"] == acc)]}
    return ent, pd.DataFrame(integrity), bank


# ----------------------------------------------------------------- cash matching
def _evaluate(stmt_amt, ledger_rows, s_vd):
    ledger_amt = round(sum(r["amount"] for r in ledger_rows), 2)
    diff = round(stmt_amt - ledger_amt, 2)
    contractual = max(r["value_date"] for r in ledger_rows)
    ltype = ledger_rows[0]["type"]
    if within_tol(ledger_amt, stmt_amt, AMOUNT_ABS_TOL, AMOUNT_REL_TOL):
        if s_vd != contractual:
            n = business_days_between(contractual, s_vd)
            return diff, "LATE_VALUE", (f"Cash moved {n} business day(s) after contractual date {contractual} - "
                                        "late settlement: check penalty / interest claim")
        return diff, "MATCHED", ""
    if ltype == "DIV" and ledger_amt:
        ratio = stmt_amt / ledger_amt
        for r, label in WHT_RATES.items():
            if abs(ratio - r) < 0.002:
                return diff, "EXPLAINED_WHT", (f"Received {ratio:.2%} of gross - withholding tax at {label}. "
                                               "Book WHT and assess reclaim eligibility.")
    if ltype == "SEC":
        return diff, "BREAK_AMOUNT", ("Settled cash differs from booked net amount - check broker commission/fees "
                                      "against the confirmation; amend booking or claim from broker")
    return diff, "BREAK_AMOUNT", "Amount differs - investigate"


def match_cash(stmt: pd.DataFrame, ledger: pd.DataFrame, status: pd.DataFrame, cpty_codes):
    s_open, l_open = set(stmt.index), set(ledger.index)
    S, L = stmt.to_dict("index"), ledger.to_dict("index")
    results = []

    def record(i, js, method):
        s_open.discard(i)
        for j in js:
            l_open.discard(j)
        lrows = [L[j] for j in js]
        diff, st, comment = _evaluate(S[i]["amount"], lrows, S[i]["value_date"])
        results.append(dict(method=method, status=st, ccy=S[i]["ccy"], stmt_id=S[i]["stmt_id"],
                            ledger_ids=", ".join(r["ledger_id"] for r in lrows),
                            refs=", ".join(r["ref"] for r in lrows), n_ledger_items=len(lrows),
                            stmt_value_date=pd.Timestamp(S[i]["value_date"]),
                            ledger_value_date=pd.Timestamp(max(r["value_date"] for r in lrows)),
                            stmt_amount=S[i]["amount"], ledger_amount=round(sum(r["amount"] for r in lrows), 2),
                            difference=diff, narrative=S[i]["supp"], commentary=comment))

    # pass 1 - reference
    l_by_ref = {norm_ref(L[j]["ref"]): j for j in L}
    for i in sorted(s_open):
        if S[i]["ref"] != "NONREF":
            j = l_by_ref.get(norm_ref(S[i]["ref"]))
            if j in l_open and L[j]["ccy"] == S[i]["ccy"]:
                record(i, [j], "1-REFERENCE")
    # pass 2 - hint in narrative (dividends, fees, interest)
    for i in sorted(s_open):
        if S[i]["ttype"] in ("NDIV", "NCHG", "NINT"):
            for j in sorted(l_open):
                if (L[j]["ccy"] == S[i]["ccy"] and L[j]["type"] == S[i]["ttype"][1:]
                        and str(L[j]["hint"]).upper() in S[i]["supp"].upper()):
                    record(i, [j], "2-NARRATIVE")
                    break
    # pass 3 - amount + value date
    for i in sorted(s_open):
        cands = [j for j in l_open if L[j]["ccy"] == S[i]["ccy"] and L[j]["value_date"] == S[i]["value_date"]
                 and within_tol(L[j]["amount"], S[i]["amount"], AMOUNT_ABS_TOL, 0)]
        if cands:
            record(i, [min(cands, key=lambda j: abs(L[j]["amount"] - S[i]["amount"]))], "3-AMOUNT+DATE")
    # pass 4 - netting (many ledger items -> one bank movement)
    for i in sorted(s_open):
        codes = [c for c in cpty_codes if re.search(rf"\b{c}\b", S[i]["supp"])]
        if not codes:
            continue
        cands = sorted(j for j in l_open if L[j]["ccy"] == S[i]["ccy"] and L[j]["value_date"] == S[i]["value_date"]
                       and L[j]["cpty"] == codes[0] and L[j]["type"] == "SEC")
        found = None
        if len(cands) <= 14:
            for k in range(2, min(5, len(cands)) + 1):
                found = next((c for c in combinations(cands, k)
                              if abs(sum(L[j]["amount"] for j in c) - S[i]["amount"]) <= AMOUNT_ABS_TOL), None)
                if found:
                    break
        if found:
            record(i, list(found), "4-NETTING")

    # leftovers
    st_by_ref = status.set_index("TradeRef").to_dict("index")
    for j in sorted(l_open):
        r = L[j]
        st = st_by_ref.get(r["ref"])
        if st and st["Status"] == "FAILED":
            s, c = "EXPLAINED_FAILED_TRADE", (f"Trade failed to settle ({st['ReasonCode']} - {st['ReasonText']}); "
                                              "cash moves when it settles. No booking needed - track in fails report")
        else:
            s, c = "BREAK_MISSING_ON_STATEMENT", "Expected cash not on bank statement - chase bank / counterparty"
        results.append(dict(method="UNMATCHED", status=s, ccy=r["ccy"], stmt_id="", ledger_ids=r["ledger_id"],
                            refs=r["ref"], n_ledger_items=1, stmt_value_date=pd.NaT,
                            ledger_value_date=pd.Timestamp(r["value_date"]), stmt_amount=0.0,
                            ledger_amount=r["amount"], difference=-r["amount"], narrative=r["description"],
                            commentary=c))
    for i in sorted(s_open):
        r = S[i]
        if r["ttype"] == "NCHG":
            c = "Bank charge not booked internally - book the expense / raise accrual"
        elif r["amount"] > 0:
            c = "Unidentified receipt - investigate remitter, park in suspense, return if unclaimed"
        else:
            c = "Unidentified payment - query the bank immediately (possible unauthorised debit)"
        results.append(dict(method="UNMATCHED", status="BREAK_UNBOOKED_BANK_ITEM", ccy=r["ccy"], stmt_id=r["stmt_id"],
                            ledger_ids="", refs=r["ref"], n_ledger_items=0,
                            stmt_value_date=pd.Timestamp(r["value_date"]), ledger_value_date=pd.NaT,
                            stmt_amount=r["amount"], ledger_amount=0.0, difference=r["amount"], narrative=r["supp"],
                            commentary=c))
    return pd.DataFrame(results)


def cash_proof(results, ledger, bank, opening):
    rows = []
    for acc, b in bank.items():
        ccy = b["ccy"]
        led_open = float(opening.loc[opening.ccy == ccy, "balance"].iloc[0])
        led_close = round(led_open + ledger.loc[ledger.ccy == ccy, "amount"].sum(), 2)
        r = results[results.ccy == ccy]
        unrec_bank = round(r.loc[r.status == "BREAK_UNBOOKED_BANK_ITEM", "stmt_amount"].sum(), 2)
        unrec_ledger = round(r.loc[r.method == "UNMATCHED", "ledger_amount"].sum(), 2)
        matched_diffs = round(r.loc[r.method != "UNMATCHED", "difference"].sum(), 2)
        explained = round(unrec_bank - unrec_ledger + matched_diffs, 2)
        unexplained = round((b["closing"] - led_close) - (b["opening"] - led_open) - explained, 2) + 0.0  # no "-0.00"
        rows.append(dict(ccy=ccy, account=acc, bank_opening=b["opening"], ledger_opening=led_open,
                         bank_closing=b["closing"], ledger_closing=led_close,
                         difference=round(b["closing"] - led_close, 2),
                         less_items_on_ledger_not_bank=-unrec_ledger, plus_items_on_bank_not_ledger=unrec_bank,
                         plus_amount_diffs_on_matched=matched_diffs, unexplained=unexplained,
                         check="PASS" if abs(unexplained) < 0.005 else "FAIL",
                         items_matched=int((r.method != "UNMATCHED").sum()),
                         open_breaks=int(r.status.str.startswith("BREAK").sum())))
    return pd.DataFrame(rows)


# ------------------------------------------------------------------- positions
def position_recon(status):
    fo = pd.read_csv(DATA_DIR / "fo_trades.csv", parse_dates=["TradeDate", "SettleDate"])
    sec = pd.read_csv(DATA_DIR / "security_master.csv").set_index("isin")
    opening = pd.read_csv(DATA_DIR / "opening_positions.csv").set_index("isin")["quantity"]
    fo["signed"] = fo.Quantity.where(fo.Side == "BUY", -fo.Quantity)
    due = fo[fo.SettleDate.dt.date <= AS_OF].merge(status[["TradeRef", "Status", "ReasonCode"]],
                                                   left_on="TradeID", right_on="TradeRef")
    pending = fo[fo.SettleDate.dt.date > AS_OF]

    custody = {}
    for f in sorted(SWIFT_DIR.glob("MT535_*.fin")):
        m = parse_mt535(f.read_text(encoding="ascii"), f.name)
        for h in m["holdings"]:
            custody[h["isin"]] = dict(qty=h["quantity"], qty_type=h["qty_type"], account=m["account"])

    rows = []
    for isin, s in sec.iterrows():
        internal = opening.get(isin, 0) + due.loc[due.ISIN == isin, "signed"].sum()
        failed = due[(due.ISIN == isin) & (due.Status == "FAILED")]
        failed_effect = failed["signed"].sum()
        cust = custody.get(isin, {}).get("qty", 0.0)
        expected_at_custodian = internal - failed_effect
        residual = cust - expected_at_custodian
        unit_value = s.price / 100 if s.asset_class != "EQUITY" else s.price
        if cust == internal:
            st, comment = "MATCHED", ""
        elif abs(residual) < 1e-6:
            st = "EXPLAINED_TIMING"
            comment = (f"Fully explained by {len(failed)} failed trade(s): {', '.join(failed.TradeID)} "
                       f"({', '.join(sorted(set(failed.ReasonCode)))})")
        else:
            st = "BREAK"
            ratio = cust / expected_at_custodian if expected_at_custodian else 0
            if any(abs(ratio - r) < 0.001 for r in (2.0, 3.0, 1.5, 0.5)):
                comment = (f"Custodian holds {ratio:g}x our expected position - pattern of an unbooked corporate "
                           "action (bonus issue / split). Check CA notices and book the event")
            else:
                comment = "Unexplained difference after allowing for failed trades - raise with custodian (MT535 vs books)"
            if len(failed):
                comment += f"; {len(failed)} failed trade(s) also open"
        rows.append(dict(isin=isin, security=s["name"], market=s.market, custody_account=custody.get(isin, {}).get("account", ""),
                         qty_type=custody.get(isin, {}).get("qty_type", ""), traded_position=internal + pending.loc[pending.ISIN == isin, "signed"].sum(),
                         contractual_settled_position=internal, custodian_position=cust,
                         difference=cust - internal, explained_by_fails=-failed_effect, residual_break=residual,
                         residual_value_usd=round(abs(to_usd(residual * unit_value, s.ccy)), 2),
                         status=st, commentary=comment))
    return pd.DataFrame(rows)


# ------------------------------------------------------------------------ main
def main(verbose=True):
    stmt, integrity, bank = load_statements()
    ledger = pd.read_csv(DATA_DIR / "internal_cash_ledger.csv", keep_default_na=False)
    ledger["value_date"] = pd.to_datetime(ledger["value_date"]).dt.date
    status = pd.read_csv(DATA_DIR / "settlement_status.csv", keep_default_na=False)
    opening = pd.read_csv(DATA_DIR / "opening_balances.csv")
    cpty_codes = pd.read_csv(DATA_DIR / "counterparty_master.csv")["code"].tolist()

    results = match_cash(stmt, ledger, status, cpty_codes)
    proof = cash_proof(results, ledger, bank, opening)
    pos = position_recon(status)

    breaks = results[~results.status.isin(["MATCHED"])].copy()
    breaks["usd_value"] = [round(abs(to_usd(d, c)), 2) for d, c in zip(breaks.difference, breaks.ccy)]
    method_counts = results.groupby(["method", "status"]).size().reset_index(name="count")

    summary = pd.DataFrame([
        ("Business date", AS_OF.isoformat()),
        ("MT950 statements parsed", len(integrity)),
        ("Statement integrity checks passed", f"{(integrity.check == 'PASS').sum()}/{len(integrity)}"),
        ("Statement entries", len(stmt)),
        ("Ledger items", len(ledger)),
        ("Matched (incl. late value / explained)", int((results.method != "UNMATCHED").sum())),
        ("  matched by netting (subset-sum)", int((results.method == "4-NETTING").sum())),
        ("Open cash breaks", int(results.status.str.startswith("BREAK").sum())),
        ("Ledger items explained by failed trades", int((results.status == "EXPLAINED_FAILED_TRADE").sum())),
        ("Cash proof (all currencies)", "PASS" if (proof.check == "PASS").all() else "FAIL"),
        ("Positions reconciled", len(pos)),
        ("Position breaks (unexplained)", int((pos.status == "BREAK").sum())),
        ("Position differences explained by fails", int((pos.status == "EXPLAINED_TIMING").sum())),
    ], columns=["metric", "value"])
    summary["value"] = summary["value"].astype(str)

    OUTPUT_DIR.mkdir(exist_ok=True)
    report = save_report(OUTPUT_DIR / f"P2_Cash_Position_Recon_{AS_OF:%Y%m%d}.xlsx", {
        "Summary": summary, "Cash Proof": proof, "Cash Breaks & Exceptions": breaks, "Cash Recon (all)": results,
        "Match Methods": method_counts, "Position Recon": pos, "MT950 Integrity": integrity,
        "MT950 Entries": stmt})
    (OUTPUT_DIR / "p2_summary.json").write_text(json.dumps(dict(
        as_of=AS_OF.isoformat(), statements=len(integrity), integrity_pass=int((integrity.check == "PASS").sum()),
        entries=len(stmt), ledger_items=len(ledger), matched=int((results.method != "UNMATCHED").sum()),
        netted=int((results.method == "4-NETTING").sum()),
        open_cash_breaks=int(results.status.str.startswith("BREAK").sum()),
        explained_by_fails=int((results.status == "EXPLAINED_FAILED_TRADE").sum()),
        proof=proof[["ccy", "bank_closing", "ledger_closing", "difference", "unexplained", "check", "open_breaks"]].to_dict("records"),
        positions=pos[["isin", "security", "contractual_settled_position", "custodian_position", "difference",
                       "residual_break", "residual_value_usd", "status", "commentary"]].to_dict("records"),
        cash_breaks=breaks[breaks.status.str.startswith("BREAK") | (breaks.status == "EXPLAINED_WHT")][
            ["ccy", "status", "refs", "stmt_amount", "ledger_amount", "difference", "usd_value", "commentary"]
        ].to_dict("records")), indent=2, default=str))

    if verbose:
        print(f"  {len(integrity)} MT950s parsed ({(integrity.check == 'PASS').sum()} integrity PASS), "
              f"{len(stmt)} entries vs {len(ledger)} ledger items")
        print("  " + " | ".join(f"{m}: {n}" for m, n in results.method.value_counts().sort_index().items()))
        for p in proof.itertuples():
            print(f"  {p.ccy}: bank {p.bank_closing:>18,.2f}  ledger {p.ledger_closing:>18,.2f}  "
                  f"unexplained {p.unexplained:,.2f}  {p.check}  ({p.open_breaks} open breaks)")
        print("  positions: " + ", ".join(f"{k} {v}" for k, v in pos.status.value_counts().items()))
        print(f"  -> {report}")
    return dict(results=results, proof=proof, positions=pos)


if __name__ == "__main__":
    main()
