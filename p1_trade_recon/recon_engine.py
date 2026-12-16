"""PROJECT 1 - Three-way trade reconciliation engine.

Front Office blotter  <->  Back Office bookings      (did we book what we traded?)
Front Office blotter  <->  Broker/custodian confirms (does the street agree with us?)

Pipeline
  1. Normalise each source onto one canonical layout (config driven: recon_config.json)
  2. Data-quality gate (ISIN check digit, mandatory fields, unmapped counterparties...)
  3. Duplicate detection
  4. Match: pass 1 exact reference, pass 2 composite key (ISIN + trade date + side + qty)
     for confirms that arrive without our reference
  5. Field-level compare with tolerances -> one break per trade per leg, primary break
     type chosen by severity, all breaking fields listed
  6. Enrich every break: USD exposure, age, days to settlement, priority, owner, action
  7. Self-test against the planted ground truth + independent SQL cross-check
  8. Excel report + CSV/JSON hand-off to Project 3
"""
import json
from pathlib import Path

import pandas as pd

from common.excel import save_report
from common.settings import (AMOUNT_ABS_TOL, AMOUNT_REL_TOL, AS_OF, DATA_DIR, OUTPUT_DIR, PRICE_ABS_TOL,
                             PRICE_REL_TOL)
from common.utils import business_days_between, is_valid_isin, norm_ref, to_usd, within_tol

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "recon_config.json").read_text())

OWNER_ACTION = {
    "MISSING_IN_BO": ("Trade Support", "Trade not in settlement system - check the STP interface queue, book it and confirm with the trader."),
    "MISSING_IN_FO": ("Trade Support / Desk", "Booking with no executed trade - verify with the desk; cancel if it is an erroneous manual booking."),
    "DUPLICATE": ("Trade Support", "Duplicate booking - cancel the duplicate before the settlement instruction is released."),
    "MISSING_AT_CUSTODIAN": ("Confirmations", "No confirmation from the counterparty - chase today; unmatched instructions fail (CMIS)."),
    "UNMATCHED_AT_CUSTODIAN": ("Confirmations", "Confirm with no matching trade - search for an unbooked trade, otherwise DK (don't know) it."),
    "SIDE_MISMATCH": ("Confirmations", "Direction mismatch - call the broker now; high risk of a DK or a wrong-way settlement."),
    "ISIN_MISMATCH": ("Static Data", "Security differs - check security master / booking; ISIN typo blocks matching at the CSD."),
    "QTY_MISMATCH": ("Trade Support", "Quantity differs - compare with execution report/allocations and amend the wrong side."),
    "PRICE_MISMATCH": ("Trade Support", "Price outside tolerance - check average-price/allocation logic and amend."),
    "SETTLE_DATE_MISMATCH": ("Settlements", "Settlement date differs - align before cut-off, otherwise the trade fails (DDAT)."),
    "TRADE_DATE_MISMATCH": ("Trade Support", "Trade date differs - check late booking / as-of booking."),
    "CPTY_MISMATCH": ("Static Data", "Counterparty differs - fix the booking; wrong counterparty means wrong SSI and a failed settlement."),
    "CCY_MISMATCH": ("Trade Support", "Currency differs - check the booking and the security master."),
    "AMOUNT_MISMATCH": ("Confirmations", "Net amount differs - check commission/fees/accrued interest with the broker."),
}
SEVERE = {"SIDE_MISMATCH", "DUPLICATE", "MISSING_IN_BO", "MISSING_AT_CUSTODIAN", "ISIN_MISMATCH"}


# ------------------------------------------------------------------ static data
def load_static():
    cps = pd.read_csv(DATA_DIR / "counterparty_master.csv", keep_default_na=False)
    alias = {}
    for c in cps.itertuples():
        for name in [c.code, c.name] + c.aliases.split("|"):
            alias[name.strip().upper()] = c.code
    sec = pd.read_csv(DATA_DIR / "security_master.csv").set_index("isin")
    return alias, sec, dict(zip(cps.code, cps.name))


# ---------------------------------------------------------------- normalisation
def normalize(name: str, cfg: dict, cpty_alias: dict):
    raw = pd.read_csv(DATA_DIR / cfg["file"], dtype=str, keep_default_na=False)
    df = pd.DataFrame({canon: raw[src] for canon, src in cfg["columns"].items()})
    if "ext_ref" not in df:
        df["ext_ref"] = ""
    df["source"] = name
    df["source_row"] = range(2, len(df) + 2)          # row number as seen in Excel
    df["ref"] = df["ref"].map(norm_ref)
    df["ext_ref"] = df["ext_ref"].map(norm_ref)
    for c in ("trade_date", "settle_date"):
        df[c] = pd.to_datetime(df[c].str.strip(), format=cfg["date_format"], errors="coerce")
    df["side"] = df["side"].str.strip().str.upper().map(cfg["side_map"])
    for c in ("isin", "ccy"):
        df[c] = df[c].str.strip().str.upper()
    for c in ("qty", "price", "net_amount"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    raw_cpty = df["cpty"].str.strip()
    if cfg["cpty_is"] == "name":
        df["cpty"] = raw_cpty.str.upper().map(cpty_alias)
        df.loc[df["cpty"].isna(), "cpty"] = "UNMAPPED:" + raw_cpty
    else:
        df["cpty"] = raw_cpty.str.upper()

    dq = []

    def flag(mask, check, detail):
        for r in df[mask].itertuples():
            dq.append(dict(source=name, source_row=r.source_row, ref=r.ref or r.ext_ref, check=check,
                           detail=detail(r) if callable(detail) else detail))

    flag(~df["isin"].map(is_valid_isin), "INVALID_ISIN", lambda r: f"{r.isin} fails ISO 6166 check digit")
    for c in ("trade_date", "settle_date", "side", "qty", "price", "net_amount"):
        flag(df[c].isna(), "MISSING_OR_UNPARSEABLE", f"{c} is blank or could not be parsed")
    flag(df["qty"] <= 0, "NON_POSITIVE_QTY", lambda r: f"qty={r.qty}")
    flag(df["settle_date"] < df["trade_date"], "SETTLE_BEFORE_TRADE", "settle date earlier than trade date")
    flag(df["cpty"].str.startswith("UNMAPPED:"), "UNMAPPED_COUNTERPARTY", lambda r: r.cpty)
    flag(df["ref"] == "", "MISSING_REFERENCE", "no client reference - composite-key matching will be used")
    return df, dq


# --------------------------------------------------------------------- matching
def _fmt(v):
    if isinstance(v, pd.Timestamp):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, float):
        return f"{v:,.4f}".rstrip("0").rstrip(".")
    return "" if v is None else str(v)


def compare(left: dict, right: dict):
    diffs = []
    for field, btype, mode in CONFIG["compare_order"]:
        a, b = left[field], right[field]
        if mode == "price":
            ok = within_tol(a, b, PRICE_ABS_TOL, PRICE_REL_TOL)
        elif mode == "amount":
            ok = within_tol(a, b, AMOUNT_ABS_TOL, AMOUNT_REL_TOL)
        else:
            ok = bool(a == b)
        if not ok:
            diffs.append((field, btype, a, b))
    return diffs


def match_leg(L: pd.DataFrame, R: pd.DataFrame, leg: dict):
    """Returns (pairs, left_only, right_only, duplicates) as lists of dict records."""
    dups = []
    for df in (L, R):
        has_ref = df[df["ref"] != ""]
        dups += has_ref[has_ref.duplicated("ref", keep="first")].to_dict("records")
    left = L[L["ref"] != ""].drop_duplicates("ref").to_dict("records")
    r_by_ref = {r["ref"]: r for r in R[R["ref"] != ""].drop_duplicates("ref").to_dict("records")}
    right_noref = R[R["ref"] == ""].to_dict("records")

    pairs, left_only = [], []
    for l in left:
        r = r_by_ref.pop(l["ref"], None)
        if r is not None:
            pairs.append((l, r, "EXACT_REF"))
        else:
            left_only.append(l)
    right_only = list(r_by_ref.values()) + right_noref

    if leg["composite_fallback"] and left_only and right_only:
        key_cols = CONFIG["composite_key"]
        index = {}
        for r in right_only:
            index.setdefault(tuple(r[k] for k in key_cols), []).append(r)
        still = []
        for l in left_only:
            cands = index.get(tuple(l[k] for k in key_cols))
            if cands:
                cands.sort(key=lambda r: abs(r["price"] - l["price"]))
                r = cands.pop(0)
                right_only.remove(r)
                pairs.append((l, r, "COMPOSITE_KEY"))
            else:
                still.append(l)
        left_only = still
    return pairs, left_only, right_only, dups


# ------------------------------------------------------------------ break build
def _priority(btype, usd, dts):
    if usd >= 5_000_000 or (dts <= 0 and usd >= 250_000) or (btype in SEVERE and dts <= 1):
        return "HIGH"
    if dts <= 1 or usd >= 250_000:
        return "MEDIUM"
    return "LOW"


def make_break(leg, btype, rec, sec, cpty_names, method="", diffs=None, other=None):
    td = rec["trade_date"].date() if pd.notna(rec["trade_date"]) else AS_OF
    sd = rec["settle_date"].date() if pd.notna(rec["settle_date"]) else AS_OF
    net = rec["net_amount"] if pd.notna(rec["net_amount"]) else 0.0
    usd = abs(to_usd(net, rec["ccy"]))
    dts = business_days_between(AS_OF, sd)
    field = left_v = right_v = diff = ""
    if diffs:
        field, _, a, b = diffs[0]
        left_v, right_v = _fmt(a), _fmt(b)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            diff = round(b - a, 4)
        elif isinstance(a, pd.Timestamp) and isinstance(b, pd.Timestamp):
            diff = f"{(b - a).days:+d} days"
    owner, action = OWNER_ACTION.get(btype, ("Operations", "Investigate"))
    ref = rec["ref"] or rec["ext_ref"]
    return dict(
        leg=leg, trade_ref=ref, broker_ref=(other or rec).get("ext_ref", ""), break_type=btype,
        breaking_fields=", ".join(d[0] for d in diffs) if diffs else "", field=field,
        left_value=left_v, right_value=right_v, difference=diff, match_method=method,
        isin=rec["isin"], security=sec["name"].get(rec["isin"], "UNKNOWN SECURITY"),
        counterparty=cpty_names.get(rec["cpty"], rec["cpty"]), ccy=rec["ccy"],
        trade_date=pd.Timestamp(td), settle_date=pd.Timestamp(sd), net_amount=round(float(net), 2),
        usd_exposure=round(usd, 2), age_bd=business_days_between(td, AS_OF), days_to_settle=dts,
        priority=_priority(btype, usd, dts), owner=owner, suggested_action=action)


def run_recon():
    alias, sec, cpty_names = load_static()
    data, dq = {}, []
    for name, cfg in CONFIG["sources"].items():
        data[name], issues = normalize(name, cfg, alias)
        dq += issues

    breaks, matched, leg_stats = [], [], []
    for leg in CONFIG["legs"]:
        L, R = data[leg["left"]], data[leg["right"]]
        pairs, left_only, right_only, dups = match_leg(L, R, leg)
        n_clean = 0
        for l, r, method in pairs:
            diffs = compare(l, r)
            if diffs:
                breaks.append(make_break(leg["name"], diffs[0][1], l, sec, cpty_names, method, diffs, other=r))
            else:
                n_clean += 1
                matched.append(dict(leg=leg["name"], trade_ref=l["ref"], broker_ref=r["ext_ref"], match_method=method,
                                    isin=l["isin"], side=l["side"], qty=l["qty"], price_left=l["price"],
                                    price_right=r["price"], net_left=l["net_amount"], net_right=r["net_amount"],
                                    amount_diff=round(r["net_amount"] - l["net_amount"], 2)))
        for l in left_only:
            breaks.append(make_break(leg["name"], leg["missing_right"], l, sec, cpty_names))
        for r in right_only:
            breaks.append(make_break(leg["name"], leg["missing_left"], r, sec, cpty_names))
        for d in dups:
            breaks.append(make_break(leg["name"], "DUPLICATE", d, sec, cpty_names))
        leg_stats.append(dict(
            leg=leg["name"], left=CONFIG["sources"][leg["left"]]["label"], right=CONFIG["sources"][leg["right"]]["label"],
            left_records=len(L), right_records=len(R), matched_exact_ref=sum(1 for p in pairs if p[2] == "EXACT_REF"),
            matched_composite_key=sum(1 for p in pairs if p[2] == "COMPOSITE_KEY"), clean_matches=n_clean,
            matched_with_breaks=len(pairs) - n_clean, missing_on_right=len(left_only), missing_on_left=len(right_only),
            duplicates=len(dups), clean_match_rate_pct=round(100 * n_clean / max(len(L), 1), 2)))

    brk = pd.DataFrame(breaks)
    brk = brk.sort_values(["priority", "usd_exposure"], key=lambda s: s.map({"HIGH": 0, "MEDIUM": 1, "LOW": 2})
                          if s.name == "priority" else -s).reset_index(drop=True)
    brk.insert(0, "break_id", [f"BRK-{AS_OF:%Y%m%d}-{i:04d}" for i in range(1, len(brk) + 1)])
    return data, brk, pd.DataFrame(matched), pd.DataFrame(leg_stats), pd.DataFrame(dq)


# -------------------------------------------------------------------- self-test
def self_test(brk: pd.DataFrame):
    truth = pd.read_csv(DATA_DIR / "injected_breaks.csv")
    truth["trade_ref"] = truth["trade_ref"].map(norm_ref)
    t = set(map(tuple, truth[["trade_ref", "leg", "break_type"]].values))
    e = set(map(tuple, brk[["trade_ref", "leg", "break_type"]].values))
    rows = ([dict(trade_ref=a, leg=b, break_type=c, result="TP") for a, b, c in sorted(t & e)] +
            [dict(trade_ref=a, leg=b, break_type=c, result="FN (missed)") for a, b, c in sorted(t - e)] +
            [dict(trade_ref=a, leg=b, break_type=c, result="FP (false alarm)") for a, b, c in sorted(e - t)])
    tp = len(t & e)
    precision = tp / len(e) if e else 1.0
    recall = tp / len(t) if t else 1.0
    return pd.DataFrame(rows), dict(planted=len(t), detected=len(e), true_positives=tp,
                                    precision_pct=round(100 * precision, 2), recall_pct=round(100 * recall, 2))


def main(verbose=True):
    from p1_trade_recon.sql_crosscheck import sql_crosscheck

    data, brk, matched, legs, dq = run_recon()
    test_rows, score = self_test(brk)
    sql_rows, sql_ok = sql_crosscheck(data["FO"], data["BO"], brk)

    by_type = brk.groupby(["leg", "break_type"]).agg(breaks=("break_id", "count"),
                                                     usd_exposure=("usd_exposure", "sum")).reset_index()
    by_owner = brk.groupby(["owner", "priority"]).size().unstack(fill_value=0).reset_index()
    summary = pd.DataFrame([
        ("Business date", AS_OF.isoformat()),
        ("Trades in FO blotter", len(data["FO"])),
        ("Open breaks", len(brk)),
        ("  of which HIGH priority", int((brk["priority"] == "HIGH").sum())),
        ("USD exposure on open breaks", f"{brk['usd_exposure'].sum():,.0f}"),
        ("FO vs BO clean match rate %", legs.loc[legs.leg == "FO_BO", "clean_match_rate_pct"].iloc[0]),
        ("FO vs Custodian clean match rate %", legs.loc[legs.leg == "FO_CUST", "clean_match_rate_pct"].iloc[0]),
        ("Confirms matched without our reference", int(legs.loc[legs.leg == "FO_CUST", "matched_composite_key"].iloc[0])),
        ("Data-quality issues", len(dq)),
        ("Self-test precision %", score["precision_pct"]),
        ("Self-test recall %", score["recall_pct"]),
        ("SQL cross-check", "PASS" if sql_ok else "FAIL"),
    ], columns=["metric", "value"])
    summary["value"] = summary["value"].astype(str)

    OUTPUT_DIR.mkdir(exist_ok=True)
    report = save_report(OUTPUT_DIR / f"P1_Trade_Recon_{AS_OF:%Y%m%d}.xlsx", {
        "Summary": summary, "Leg Stats": legs, "Break Register": brk, "Breaks by Type": by_type,
        "Breaks by Owner": by_owner, "Matched": matched, "Data Quality": dq, "Self-Test": test_rows,
        "SQL Cross-Check": sql_rows})
    brk.to_csv(OUTPUT_DIR / "p1_breaks.csv", index=False)
    (OUTPUT_DIR / "p1_summary.json").write_text(json.dumps(dict(
        as_of=AS_OF.isoformat(), legs=legs.to_dict("records"), open_breaks=len(brk),
        high=int((brk["priority"] == "HIGH").sum()), usd_exposure=round(float(brk["usd_exposure"].sum()), 2),
        by_type=brk.groupby("break_type").size().to_dict(), dq_issues=len(dq), self_test=score,
        sql_crosscheck="PASS" if sql_ok else "FAIL"), indent=2, default=str))

    if verbose:
        for s in legs.itertuples():
            print(f"  {s.leg:8} clean match {s.clean_match_rate_pct:6.2f}%  "
                  f"(exact {s.matched_exact_ref}, composite {s.matched_composite_key}, breaks {s.matched_with_breaks}, "
                  f"missing R/L {s.missing_on_right}/{s.missing_on_left}, dups {s.duplicates})")
        print(f"  {len(brk)} breaks ({score['true_positives']}/{score['planted']} planted found) | precision "
              f"{score['precision_pct']}% recall {score['recall_pct']}% | SQL cross-check {'PASS' if sql_ok else 'FAIL'}")
        print(f"  -> {report}")
    return dict(breaks=brk, score=score, sql_ok=sql_ok)


if __name__ == "__main__":
    main()
