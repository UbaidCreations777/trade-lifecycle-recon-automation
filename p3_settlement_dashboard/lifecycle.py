"""PROJECT 3 - Trade lifecycle tracker, settlement-fails manager and control dashboard.

For every trade it works out how far it got through the lifecycle
    Captured -> Booked (FO=BO) -> Enriched (valid SSI) -> Confirmed (FO=street) -> Settled
then, for every failed settlement:
    root cause (our side vs counterparty), age, escalation level, CSDR penalty
    estimate (pay / receive), a priority score, and an auto-drafted chase email.
Inputs come from the raw data plus Project 1's break register, so an upstream
recon break is automatically linked to the downstream settlement fail it caused.
"""
import json
from datetime import timedelta

import pandas as pd

from common.excel import save_report
from common.settings import AS_OF, CSDR_DAILY_BPS, CSDR_MARKETS, DATA_DIR, OUTPUT_DIR
from common.utils import business_days_between, norm_ref, to_usd

EMAIL_DIR = OUTPUT_DIR / "p3_emails"
INTERNAL_OWNER = {"BOOKING": "Trade Support", "SSI": "Static Data / SSI team",
                  "LACK": "Securities Lending / Inventory", "MONY": "Treasury / Funding"}


def escalation(age):
    if age <= 1:
        return "L1 - Monitor"
    if age <= 3:
        return "L2 - Chase & fix"
    if age <= 5:
        return "L3 - Team Lead"
    return "L4 - Desk Head + Risk"


def build_lifecycle():
    fo = pd.read_csv(DATA_DIR / "fo_trades.csv", parse_dates=["TradeDate", "SettleDate"])
    sec = pd.read_csv(DATA_DIR / "security_master.csv").set_index("isin")
    cps = pd.read_csv(DATA_DIR / "counterparty_master.csv")
    ssi = pd.read_csv(DATA_DIR / "ssi_master.csv", parse_dates=["last_verified"])
    status = pd.read_csv(DATA_DIR / "settlement_status.csv", parse_dates=["IntendedSettleDate", "ActualSettleDate"])
    status[["ReasonCode", "ReasonText"]] = status[["ReasonCode", "ReasonText"]].fillna("")
    p1 = pd.read_csv(OUTPUT_DIR / "p1_breaks.csv", keep_default_na=False)

    fo["cpty_code"] = fo.Counterparty.map(dict(zip(cps.name, cps.code)))
    fo["market"] = fo.ISIN.map(sec.market)
    fo["asset_class"] = fo.ISIN.map(sec.asset_class)
    fo["liquidity"] = fo.ISIN.map(sec.liquidity)
    fo["usd_value"] = [round(abs(to_usd(a, c)), 2) for a, c in zip(fo.NetAmount, fo.Currency)]
    fo["ref_norm"] = fo.TradeID.map(norm_ref)
    fo = fo.merge(status, left_on="TradeID", right_on="TradeRef", how="left")

    ssi_key = {(r.cpty_code, r.market): r.last_verified for r in ssi.itertuples()}
    stale_cutoff = pd.Timestamp(AS_OF - timedelta(days=365))

    def ssi_state(r):
        lv = ssi_key.get((r.cpty_code, r.market))
        if lv is None:
            return "MISSING"
        return "STALE" if lv < stale_cutoff else "OK"

    fo["ssi_state"] = [ssi_state(r) for r in fo.itertuples()]
    bo_brk = p1[p1.leg == "FO_BO"].groupby("trade_ref")["break_type"].first()
    cu_brk = p1[p1.leg == "FO_CUST"].groupby("trade_ref")["break_type"].first()
    fo["booking_break"] = fo.ref_norm.map(bo_brk).fillna("")
    fo["confirm_break"] = fo.ref_norm.map(cu_brk).fillna("")

    fo["g_booked"] = fo.booking_break == ""
    fo["g_enriched"] = fo.ssi_state == "OK"
    fo["g_confirmed"] = fo.confirm_break == ""
    fo["due"] = fo.SettleDate.dt.date <= AS_OF
    fo["settled_on_time"] = (fo.Status == "SETTLED") & (fo.ActualSettleDate == fo.IntendedSettleDate)
    fo["settled_late"] = (fo.Status == "SETTLED") & (fo.ActualSettleDate > fo.IntendedSettleDate)
    fo["stp"] = fo.g_booked & fo.g_enriched & fo.g_confirmed & (fo.settled_on_time | ~fo.due)

    def stage(r):
        if not r.g_booked:
            return "Stuck: booking"
        if not r.g_enriched:
            return "Stuck: SSI enrichment"
        if not r.g_confirmed:
            return "Stuck: confirmation"
        if not r.due:
            return "Pending settlement"
        if r.Status == "FAILED":
            return "Failed settlement"
        return "Settled late" if r.settled_late else "Settled on time"

    fo["lifecycle_stage"] = [stage(r) for r in fo.itertuples()]
    return fo


def root_cause(r):
    """Returns (category, detail, fault side, internal owner key)."""
    if r.booking_break:
        return "Internal booking", r.booking_break, "OURS", "BOOKING"
    if r.ssi_state != "OK":
        return "Static data", f"SSI {r.ssi_state} for {r.cpty_code}/{r.market}", "OURS", "SSI"
    if r.confirm_break:
        return "Confirmation", r.confirm_break, "COUNTERPARTY", None
    if r.ReasonCode == "LACK":
        return ("Inventory", "We lack securities to deliver", "OURS", "LACK") if r.Side == "SELL" else \
               ("Counterparty", "Counterparty lacks securities", "COUNTERPARTY", None)
    if r.ReasonCode == "MONY":
        return ("Funding", "Insufficient cash on our side", "OURS", "MONY") if r.Side == "BUY" else \
               ("Counterparty", "Counterparty lacks cash", "COUNTERPARTY", None)
    return "Other", r.ReasonText, "COUNTERPARTY", None


def penalty(r, days):
    if r.market not in CSDR_MARKETS or days <= 0:
        return 0.0, 0.0
    bps = CSDR_DAILY_BPS.get((r.asset_class, r.liquidity), 0.0)
    return bps, round(r.usd_value * bps / 10_000 * days, 2)


def build_fails(fo):
    rows = []
    for r in fo[(fo.Status == "FAILED") | fo.settled_late].itertuples():
        cat, detail, fault, owner_key = root_cause(r)
        intended = r.IntendedSettleDate.date()
        if r.Status == "FAILED":
            days = business_days_between(intended, AS_OF)
        else:
            days = business_days_between(intended, r.ActualSettleDate.date())
        bps, pen = penalty(r, days)
        rows.append(dict(
            trade_ref=r.TradeID, status=r.Status, counterparty=r.Counterparty, cpty_code=r.cpty_code,
            side=r.Side, isin=r.ISIN, security=r.SecurityName, quantity=r.Quantity, ccy=r.Currency,
            net_amount=r.NetAmount, usd_value=r.usd_value, market=r.market,
            intended_settle=r.IntendedSettleDate, actual_settle=r.ActualSettleDate,
            reason_code=r.ReasonCode, reason_text=r.ReasonText, root_cause=cat, root_cause_detail=detail,
            fault=fault, fail_days=days, csdr_rate_bps=bps, csdr_penalty_usd=pen,
            csdr_direction=("PAY" if fault == "OURS" else "RECEIVE") if pen else "",
            escalation_level=escalation(days) if r.Status == "FAILED" else "Closed (settled late)",
            owner=INTERNAL_OWNER[owner_key] if owner_key else "Settlements (chase counterparty)"))
    fails = pd.DataFrame(rows)
    open_ = fails.status == "FAILED"
    fails["priority_score"] = 0.0
    fails.loc[open_, "priority_score"] = (fails.usd_value / 1e6 * 2 + fails.fail_days * 3 +
                                          fails.csdr_penalty_usd / 50 + (fails.fault == "OURS") * 5).round(1)
    fails["next_action"] = [next_action(r) for r in fails.itertuples()]
    return fails.sort_values(["status", "priority_score"], ascending=[True, False]).reset_index(drop=True)


def next_action(r):
    if r.status != "FAILED":
        return "Settled late - validate CSDR penalty on the monthly CSD report" if r.csdr_penalty_usd else "None - settled late"
    if r.root_cause == "Internal booking":
        return f"Fix booking ({r.root_cause_detail}) and re-instruct before today's cut-off"
    if r.root_cause == "Static data":
        return "Obtain & verify SSI (call-back), update static, re-release instruction"
    if r.root_cause == "Inventory":
        return "Borrow / recall stock via securities lending; consider partial settlement"
    if r.root_cause == "Funding":
        return "Fund the account with Treasury; check cash forecast vs cut-off"
    if r.root_cause == "Confirmation":
        return f"Resolve {r.root_cause_detail} with counterparty, get matching instruction"
    return "Chase counterparty for delivery / payment; request ETA; consider buy-in if aged"


def write_emails(fails):
    EMAIL_DIR.mkdir(parents=True, exist_ok=True)
    for f in EMAIL_DIR.glob("*.txt"):
        f.unlink()
    log = []
    open_ = fails[fails.status == "FAILED"]
    for code, g in open_[open_.fault == "COUNTERPARTY"].groupby("cpty_code"):
        name = g.counterparty.iloc[0]
        lines = [f"To: {name} - Settlements desk", "From: Settlements Operations",
                 f"Subject: [ACTION] {len(g)} failing trade(s) - please confirm status / ETA - {AS_OF:%d-%b-%Y}", "",
                 "Hi team,", "", "The trades below have passed their intended settlement date and remain unsettled.",
                 "Please confirm your instruction status, the reason for the fail and an expected settlement date.", "",
                 f"{'Our ref':<15}{'Side':<6}{'ISIN':<14}{'Quantity':>14}  {'Ccy':<4}{'Amount':>18}  {'ISD':<11}{'Age':>4}  Reason"]
        for r in g.itertuples():
            lines.append(f"{r.trade_ref:<15}{r.side:<6}{r.isin:<14}{r.quantity:>14,.0f}  {r.ccy:<4}{r.net_amount:>18,.2f}  "
                         f"{r.intended_settle:%Y-%m-%d} {r.fail_days:>4}  {r.reason_code} {r.root_cause_detail}")
        lines += ["", "Trades in EU markets accrue CSDR cash penalties daily - your prompt reply is appreciated.", "",
                  "Kind regards,", "Settlements Operations"]
        path = EMAIL_DIR / f"CHASE_{code}_{AS_OF:%Y%m%d}.txt"
        path.write_text("\n".join(lines), encoding="utf-8")
        log.append(dict(type="External chase", recipient=name, trades=len(g), usd_value=round(g.usd_value.sum(), 2), file=path.name))
    for owner, g in open_[open_.fault == "OURS"].groupby("owner"):
        lines = [f"To: {owner}", "From: Settlements Operations",
                 f"Subject: [INTERNAL] {len(g)} fail(s) caused on our side - fix before cut-off - {AS_OF:%d-%b-%Y}", "",
                 "Hi,", "", "These fails are caused by an issue on our side. Proposed fix per trade:", ""]
        for r in g.itertuples():
            lines.append(f"- {r.trade_ref} | {r.counterparty} | {r.security} | USD {r.usd_value:,.0f} | age {r.fail_days}bd | "
                         f"{r.root_cause_detail} -> {r.next_action}"
                         + (f" | CSDR est. USD {r.csdr_penalty_usd:,.2f} to PAY" if r.csdr_penalty_usd else ""))
        lines += ["", "Thanks,", "Settlements Operations"]
        safe = owner.replace("/", "-").replace(" ", "_")
        path = EMAIL_DIR / f"INTERNAL_{safe}_{AS_OF:%Y%m%d}.txt"
        path.write_text("\n".join(lines), encoding="utf-8")
        log.append(dict(type="Internal escalation", recipient=owner, trades=len(g), usd_value=round(g.usd_value.sum(), 2), file=path.name))
    return pd.DataFrame(log)


def main(verbose=True):
    from p3_settlement_dashboard.dashboard import build_dashboard

    fo = build_lifecycle()
    fails = build_fails(fo)
    emails = write_emails(fails)
    open_f = fails[fails.status == "FAILED"]
    due = fo[fo.due]

    kpi = dict(
        as_of=AS_OF.isoformat(), trades=len(fo), due=len(due), pending=int((~fo.due).sum()),
        stp_rate=round(100 * fo.stp.mean(), 1),
        settle_eff_count=round(100 * due.settled_on_time.mean(), 1),
        settle_eff_value=round(100 * due.loc[due.settled_on_time, "usd_value"].sum() / due.usd_value.sum(), 1),
        open_fails=len(open_f), open_fails_usd=round(open_f.usd_value.sum(), 2),
        oldest_fail=int(open_f.fail_days.max()) if len(open_f) else 0,
        our_fault=int((open_f.fault == "OURS").sum()), cpty_fault=int((open_f.fault == "COUNTERPARTY").sum()),
        csdr_pay=round(fails.loc[fails.csdr_direction == "PAY", "csdr_penalty_usd"].sum(), 2),
        csdr_receive=round(fails.loc[fails.csdr_direction == "RECEIVE", "csdr_penalty_usd"].sum(), 2),
        settled_late=int(fo.settled_late.sum()), emails=len(emails))
    funnel = [("Captured", len(due)), ("Booked clean (FO = BO)", int(due.g_booked.sum())),
              ("SSI enriched", int((due.g_booked & due.g_enriched).sum())),
              ("Confirmed (FO = street)", int((due.g_booked & due.g_enriched & due.g_confirmed).sum())),
              ("Settled on time (STP)", int(due.stp.sum()))]

    lifecycle_cols = ["TradeID", "TradeDate", "SettleDate", "Side", "ISIN", "SecurityName", "Quantity", "Currency",
                      "NetAmount", "usd_value", "Counterparty", "market", "booking_break", "ssi_state", "confirm_break",
                      "Status", "ActualSettleDate", "ReasonCode", "lifecycle_stage", "stp"]
    stage_counts = fo.groupby("lifecycle_stage").agg(trades=("TradeID", "count"), usd_value=("usd_value", "sum")).reset_index()
    by_reason = open_f.groupby(["reason_code", "reason_text"]).agg(fails=("trade_ref", "count"), usd_value=("usd_value", "sum")).reset_index()
    by_cpty = open_f.groupby("counterparty").agg(fails=("trade_ref", "count"), usd_value=("usd_value", "sum"),
                                                 csdr_usd=("csdr_penalty_usd", "sum")).reset_index().sort_values("usd_value", ascending=False)
    report = save_report(OUTPUT_DIR / f"P3_Settlement_Fails_{AS_OF:%Y%m%d}.xlsx", {
        "KPIs": pd.DataFrame(list(kpi.items()), columns=["metric", "value"]).astype(str),
        "Work Queue (open fails)": open_f, "Fails by Reason": by_reason, "Fails by Counterparty": by_cpty,
        "CSDR Penalties": fails[fails.csdr_penalty_usd > 0], "Settled Late": fails[fails.status != "FAILED"],
        "Lifecycle Stages": stage_counts, "Trade Lifecycle": fo[lifecycle_cols], "Email Log": emails})
    dash = build_dashboard(kpi, funnel, fo, fails)
    if verbose:
        print(f"  STP {kpi['stp_rate']}% | settlement efficiency {kpi['settle_eff_count']}% by count, "
              f"{kpi['settle_eff_value']}% by value | {kpi['open_fails']} open fails (USD {kpi['open_fails_usd']:,.0f}), "
              f"oldest {kpi['oldest_fail']}bd")
        print(f"  root cause: {kpi['our_fault']} ours / {kpi['cpty_fault']} counterparty | CSDR est. pay "
              f"USD {kpi['csdr_pay']:,.2f} / receive USD {kpi['csdr_receive']:,.2f} | {len(emails)} emails drafted")
        print(f"  -> {report}\n  -> {dash}")
    return kpi


if __name__ == "__main__":
    main()
