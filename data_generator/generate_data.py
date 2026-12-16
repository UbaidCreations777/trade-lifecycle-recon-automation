"""Builds a synthetic but realistic "trade world" for one buy-side/sell-side desk:

  fo_trades.csv            front-office blotter (source of truth for what was traded)
  bo_trades.csv            back-office / settlement system bookings (different layout)
  custodian_confirms.csv   broker / custodian confirmations (different layout again)
  settlement_status.csv    settlement status feed (what an MT548 / sese.024 tells you)
  ssi_master.csv           standing settlement instructions per counterparty & market
  security_master.csv, counterparty_master.csv, opening_positions.csv, opening_balances.csv
  internal_cash_ledger.csv expected cash per our books
  swift/MT950_*.fin        daily bank statements per currency
  swift/MT535_*.fin        custodian statements of holdings
  injected_breaks.csv      ground truth: every break deliberately planted, so the
                           recon engine can be scored (precision / recall)

All data is fictional. Counterparty names, BICs and accounts are invented.
"""
import random
from datetime import date

import pandas as pd

from common.settings import (AS_OF, DATA_DIR, N_TRADES, OPENING_DATE, SEED, SETTLE_LAG,
                             STATEMENT_START, SWIFT_DIR, TRADE_START)
from common.utils import add_business_days, business_days, is_valid_isin, isin_check_digit


def _isin(body11: str) -> str:
    return body11 + isin_check_digit(body11)


SECURITIES = [
    # isin, name, ccy, asset_class, market, price, liquidity
    ("US0378331005", "APPLE INC", "USD", "EQUITY", "US", 230.00, "LIQUID"),
    ("US5949181045", "MICROSOFT CORP", "USD", "EQUITY", "US", 430.00, "LIQUID"),
    ("US0231351067", "AMAZON.COM INC", "USD", "EQUITY", "US", 210.00, "LIQUID"),
    ("US67066G1040", "NVIDIA CORP", "USD", "EQUITY", "US", 140.00, "LIQUID"),
    ("GB0005405286", "HSBC HOLDINGS PLC", "GBP", "EQUITY", "UK", 8.90, "LIQUID"),
    ("GB0007980591", "BP PLC", "GBP", "EQUITY", "UK", 4.10, "LIQUID"),
    ("DE0007164600", "SAP SE", "EUR", "EQUITY", "EU", 240.00, "LIQUID"),
    ("FR0000120271", "TOTALENERGIES SE", "EUR", "EQUITY", "EU", 56.00, "LIQUID"),
    ("NL0010273215", "ASML HOLDING NV", "EUR", "EQUITY", "EU", 680.00, "LIQUID"),
    ("INE002A01018", "RELIANCE INDUSTRIES LTD", "INR", "EQUITY", "IN", 1300.00, "LIQUID"),
    ("INE467B01029", "TATA CONSULTANCY SERVICES", "INR", "EQUITY", "IN", 4100.00, "LIQUID"),
    (_isin("US91282CZZ1"), "UST 4.25% 15NOV2034 (SIM)", "USD", "GOVT_BOND", "US", 98.50, "LIQUID"),
    (_isin("DE000BU2ZZ1"), "BUND 2.60% 15AUG2034 (SIM)", "EUR", "GOVT_BOND", "EU", 99.20, "LIQUID"),
    (_isin("XS299991234"), "NORTHWIND CAP 5.00% 2031 (SIM)", "EUR", "CORP_BOND", "EU", 101.30, "ILLIQUID"),
]

COUNTERPARTIES = [
    # code, legal name, aliases seen on confirmations, (fictional) BIC
    ("NBS", "Northbridge Securities", ["NORTHBRIDGE SECS", "Northbridge Sec. LLC"], "NBSCUS33XXX"),
    ("ACM", "Atlas Capital Markets", ["ATLAS CAP MKTS", "Atlas Capital Mkts Ltd"], "ATCMGB2LXXX"),
    ("MPB", "Meridian Prime Brokerage", ["MERIDIAN PB", "Meridian Prime"], "MRPBUS44XXX"),
    ("HPB", "Harbor Point Bank", ["HARBOR POINT", "Harbor Point Bank AG"], "HPBKDEFFXXX"),
    ("SLC", "Silverline Clearing", ["SILVERLINE CLR", "Silverline Clearing SA"], "SLCLFRPPXXX"),
    ("CGM", "Crescent Global Markets", ["CRESCENT GM", "Crescent Global Mkts"], "CGMKINBBXXX"),
]
ACCOUNTS = ["FUND-ALPHA", "FUND-BETA", "FUND-GAMMA", "FUND-DELTA"]
TRADERS = ["AKS", "RMN", "JLW", "PDS", "TKV"]
BOOKS = {("EQUITY", "US"): "EQ-CASH-NY", ("EQUITY", "UK"): "EQ-CASH-LDN", ("EQUITY", "EU"): "EQ-CASH-EU",
         ("EQUITY", "IN"): "EQ-INDIA", ("GOVT_BOND", "US"): "RATES-US", ("GOVT_BOND", "EU"): "RATES-EU",
         ("CORP_BOND", "EU"): "CREDIT-EU"}
COMM_BPS = {"US": 5, "UK": 5, "EU": 5, "IN": 3}
CUSTODY_ACCT = {"US": "SAFE-US-0001", "UK": "SAFE-UK-0001", "EU": "SAFE-EU-0001", "IN": "SAFE-IN-0001"}
NOSTRO = {"USD": "NOSTRO-USD-7781", "EUR": "NOSTRO-EUR-4410", "GBP": "NOSTRO-GBP-3302", "INR": "CASH-INR-9020"}
OPENING_CASH = {"USD": 250_000_000.00, "EUR": 180_000_000.00, "GBP": 60_000_000.00, "INR": 4_000_000_000.00}

# Simulated issues planted in reference data
SSI_MISSING = {("HPB", "IN")}
SSI_STALE = {("SLC", "UK")}

REASON_TEXT = {
    "LACK": "Lack of securities",
    "MONY": "Insufficient money",
    "CMIS": "Unmatched - counterparty instruction missing",
    "DQUA": "Unmatched - quantity mismatch",
    "DMON": "Unmatched - settlement amount mismatch",
    "DDAT": "Unmatched - settlement date mismatch",
    "DSEC": "Unmatched - security (ISIN) mismatch",
    "SAFE": "Unmatched - safekeeping account / SSI mismatch",
}
# Which planted break makes a trade fail at the CSD, and with what reason code
FAIL_FROM_INJECTION = {
    "BO:MISSING": "CMIS", "BO:QTY": "DQUA", "BO:PRICE": "DMON", "BO:SD": "DDAT", "BO:CPTY": "CMIS",
    "BO:ISIN": "DSEC", "CU:MISSING": "CMIS", "CU:QTY": "DQUA", "CU:SIDE": "CMIS", "CU:SD": "DDAT",
}


def _net(side, qty, price, asset_class, market, comm_bps=None):
    gross = qty * price / 100 if asset_class != "EQUITY" else qty * price
    bps = 0 if asset_class != "EQUITY" else (COMM_BPS[market] if comm_bps is None else comm_bps)
    comm = round(gross * bps / 10000, 2)
    return round(gross + comm if side == "BUY" else gross - comm, 2), gross


def generate(verbose=True):
    rng = random.Random(SEED)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SWIFT_DIR.mkdir(parents=True, exist_ok=True)
    for f in SWIFT_DIR.glob("*.fin"):
        f.unlink()

    for s in SECURITIES:
        assert is_valid_isin(s[0]), f"bad ISIN in master: {s[0]}"
    sec = {s[0]: dict(isin=s[0], name=s[1], ccy=s[2], asset_class=s[3], market=s[4], price=s[5], liquidity=s[6])
           for s in SECURITIES}
    cps = {c[0]: dict(code=c[0], name=c[1], aliases=c[2], bic=c[3]) for c in COUNTERPARTIES}

    # ------------------------------------------------------------------ FO trades
    days = business_days(TRADE_START, AS_OF)
    raw = []
    for _ in range(N_TRADES):
        s = rng.choice(SECURITIES)
        isin, _, ccy, ac, mkt, base, _ = s
        td = rng.choice(days)
        side = rng.choice(["BUY", "SELL"])
        if ac != "EQUITY":
            qty = rng.randint(1, 20) * 250_000
        else:
            qty = {"US": rng.randint(1, 100) * 100, "UK": rng.randint(5, 500) * 100,
                   "EU": rng.randint(1, 80) * 50, "IN": rng.randint(1, 200) * 25}[mkt]
        price = round(base * (1 + rng.gauss(0, 0.008)), 4)
        net, _ = _net(side, qty, price, ac, mkt)
        raw.append(dict(
            TradeDate=td, ExecTime=f"{rng.randint(8, 16):02d}:{rng.randint(0, 59):02d}:{rng.randint(0, 59):02d}",
            SettleDate=add_business_days(td, SETTLE_LAG[mkt]), Side=side, ISIN=isin, SecurityName=s[1],
            Quantity=qty, Price=price, Currency=ccy, Counterparty=cps[rng.choice(list(cps))]["name"],
            Account=rng.choice(ACCOUNTS), Book=BOOKS[(ac, mkt)], Trader=rng.choice(TRADERS), NetAmount=net,
            _ac=ac, _mkt=mkt))
    raw.sort(key=lambda r: (r["TradeDate"], r["ExecTime"]))
    for i, r in enumerate(raw, start=1):
        r["TradeID"] = f"FO-2026{i:06d}"
    name_to_code = {c["name"]: c["code"] for c in cps.values()}
    for r in raw:
        r["_cpty"] = name_to_code[r["Counterparty"]]

    # ------------------------------------------------------------ plant breaks
    plan = {"BO:MISSING": 6, "BO:QTY": 5, "BO:PRICE": 5, "BO:ROUND": 12, "BO:SD": 4, "BO:CPTY": 3,
            "BO:ISIN": 2, "BO:DUP": 3, "CU:MISSING": 6, "CU:QTY": 4, "CU:SIDE": 2, "CU:AMT": 4,
            "CU:SD": 3, "CU:NOREF": 20, "CU:ROUNDAMT": 15}
    # composite key must be unique for trades whose confirm arrives with no client reference
    key_count = {}
    for r in raw:
        k = (r["ISIN"], r["TradeDate"], r["Side"], r["Quantity"])
        key_count[k] = key_count.get(k, 0) + 1
    pool = [r["TradeID"] for r in raw]
    rng.shuffle(pool)
    inj = {}
    for tag, n in plan.items():
        taken = 0
        for ref in list(pool):
            if taken == n:
                break
            r = next(x for x in raw if x["TradeID"] == ref)
            if tag == "CU:NOREF" and key_count[(r["ISIN"], r["TradeDate"], r["Side"], r["Quantity"])] > 1:
                continue
            inj[ref] = tag
            pool.remove(ref)
            taken += 1
    truth = []

    # ------------------------------------------------------------------ BO bookings
    bo = []
    for r in raw:
        tag = inj.get(r["TradeID"])
        bref = r["TradeID"].replace("-", "")
        if tag == "BO:MISSING":
            truth.append(dict(trade_ref=bref, leg="FO_BO", break_type="MISSING_IN_BO"))
            continue
        row = dict(TRADE_REF=bref, TRD_DT=r["TradeDate"].strftime("%d/%m/%Y"),
                   STL_DT=r["SettleDate"].strftime("%d/%m/%Y"), B_S=r["Side"][0], ISIN=r["ISIN"],
                   QTY=r["Quantity"], PRICE=r["Price"], CCY=r["Currency"], CPTY_CODE=r["_cpty"],
                   NET_AMT=r["NetAmount"], ACCOUNT=r["Account"], STATUS="NEW")
        if tag == "BO:QTY":
            lot = 250_000 if r["_ac"] != "EQUITY" else {"US": 100, "UK": 100, "EU": 50, "IN": 25}[r["_mkt"]]
            row["QTY"] = r["Quantity"] + lot * rng.choice([-1, 1]) * rng.randint(1, 3)
            row["NET_AMT"], _ = _net(r["Side"], row["QTY"], r["Price"], r["_ac"], r["_mkt"])
            truth.append(dict(trade_ref=bref, leg="FO_BO", break_type="QTY_MISMATCH"))
        elif tag == "BO:PRICE":
            row["PRICE"] = round(r["Price"] * (1 + rng.choice([-1, 1]) * rng.uniform(0.005, 0.02)), 4)
            row["NET_AMT"], _ = _net(r["Side"], r["Quantity"], row["PRICE"], r["_ac"], r["_mkt"])
            truth.append(dict(trade_ref=bref, leg="FO_BO", break_type="PRICE_MISMATCH"))
        elif tag == "BO:ROUND":           # display rounding only - must auto-match
            row["PRICE"] = round(r["Price"], 2)
        elif tag == "BO:SD":
            row["STL_DT"] = add_business_days(r["SettleDate"], 1).strftime("%d/%m/%Y")
            truth.append(dict(trade_ref=bref, leg="FO_BO", break_type="SETTLE_DATE_MISMATCH"))
        elif tag == "BO:CPTY":
            row["CPTY_CODE"] = rng.choice([c for c in cps if c != r["_cpty"]])
            truth.append(dict(trade_ref=bref, leg="FO_BO", break_type="CPTY_MISMATCH"))
        elif tag == "BO:ISIN":            # typo -> fails ISO 6166 check digit
            row["ISIN"] = r["ISIN"][:11] + str((int(r["ISIN"][11]) + 1) % 10)
            truth.append(dict(trade_ref=bref, leg="FO_BO", break_type="ISIN_MISMATCH"))
        bo.append(row)
        if tag == "BO:DUP":
            bo.append(dict(row))
            truth.append(dict(trade_ref=bref, leg="FO_BO", break_type="DUPLICATE"))
    for k in range(1, 4):                 # manual bookings with no FO trade
        s = rng.choice(SECURITIES)
        td = rng.choice(days)
        qty = 1000 if s[3] == "EQUITY" else 500_000
        side = rng.choice(["BUY", "SELL"])
        net, _ = _net(side, qty, s[5], s[3], s[4])
        bref = f"FO2026990{k:03d}"
        bo.append(dict(TRADE_REF=bref, TRD_DT=td.strftime("%d/%m/%Y"),
                       STL_DT=add_business_days(td, SETTLE_LAG[s[4]]).strftime("%d/%m/%Y"), B_S=side[0],
                       ISIN=s[0], QTY=qty, PRICE=s[5], CCY=s[2], CPTY_CODE=rng.choice(list(cps)), NET_AMT=net,
                       ACCOUNT=rng.choice(ACCOUNTS), STATUS="MANUAL"))
        truth.append(dict(trade_ref=bref, leg="FO_BO", break_type="MISSING_IN_FO"))
    rng.shuffle(bo)

    # --------------------------------------------------------- custodian confirms
    cust, amount_adj = [], {}
    for r in raw:
        tag = inj.get(r["TradeID"])
        ref = r["TradeID"]
        nref = ref.replace("-", "")
        if tag == "CU:MISSING":
            truth.append(dict(trade_ref=nref, leg="FO_CUST", break_type="MISSING_AT_CUSTODIAN"))
            continue
        client_ref = rng.choice([ref, ref, ref, ref.lower(), f" {ref} ", ref.replace("-", "")])
        side, qty, net = r["Side"], r["Quantity"], r["NetAmount"]
        sd = r["SettleDate"]
        if tag == "CU:NOREF":
            client_ref = ""
        elif tag == "CU:QTY":
            qty = r["Quantity"] + (100 if r["_ac"] == "EQUITY" else 250_000)
            net, _ = _net(side, qty, r["Price"], r["_ac"], r["_mkt"])
            truth.append(dict(trade_ref=nref, leg="FO_CUST", break_type="QTY_MISMATCH"))
        elif tag == "CU:SIDE":
            side = "SELL" if side == "BUY" else "BUY"
            net, _ = _net(side, qty, r["Price"], r["_ac"], r["_mkt"])
            truth.append(dict(trade_ref=nref, leg="FO_CUST", break_type="SIDE_MISMATCH"))
        elif tag == "CU:AMT":             # broker charged a different commission + a fee
            _, gross = _net(side, qty, r["Price"], r["_ac"], r["_mkt"])
            extra = round(gross * 0.0003 + 25, 2)
            net = round(net + extra if side == "BUY" else net - extra, 2)
            amount_adj[ref] = net - r["NetAmount"]
            truth.append(dict(trade_ref=nref, leg="FO_CUST", break_type="AMOUNT_MISMATCH"))
        elif tag == "CU:SD":
            sd = add_business_days(sd, 1)
            truth.append(dict(trade_ref=nref, leg="FO_CUST", break_type="SETTLE_DATE_MISMATCH"))
        elif tag == "CU:ROUNDAMT":        # pennies difference - inside tolerance
            net = round(net + rng.choice([-1, 1]) * rng.randint(1, 40) / 100, 2)
            amount_adj[ref] = net - r["NetAmount"]
        cp = cps[r["_cpty"]]
        cust.append(dict(BrokerRef=f"BRK{rng.randint(10**7, 10**8 - 1)}", ClientRef=client_ref,
                         TradeDate=r["TradeDate"].isoformat(), SettlementDate=sd.isoformat(),
                         ClientDirection=side.title(), SecurityId=r["ISIN"], Quantity=qty, ExecPrice=r["Price"],
                         Currency=r["Currency"], Broker=rng.choice([cp["name"]] + cp["aliases"]),
                         NetSettlementAmount=net))
    for _ in range(2):                    # confirms for trades we never did (DK candidates)
        s = rng.choice(SECURITIES[:4])
        td = rng.choice(days)
        bref = f"BRK{rng.randint(10**7, 10**8 - 1)}"
        cust.append(dict(BrokerRef=bref, ClientRef="", TradeDate=td.isoformat(),
                         SettlementDate=add_business_days(td, 1).isoformat(), ClientDirection="Buy",
                         SecurityId=s[0], Quantity=1234, ExecPrice=s[5], Currency=s[2],
                         Broker=rng.choice(COUNTERPARTIES)[1], NetSettlementAmount=round(1234 * s[5] * 1.0005, 2)))
        truth.append(dict(trade_ref=bref, leg="FO_CUST", break_type="UNMATCHED_AT_CUSTODIAN"))
    rng.shuffle(cust)

    # --------------------------------------------------------- settlement status
    status = []
    for r in raw:
        ref, sd, mkt = r["TradeID"], r["SettleDate"], r["_mkt"]
        tag = inj.get(ref)
        if sd > AS_OF:
            status.append(dict(TradeRef=ref, IntendedSettleDate=sd, Status="PENDING", ActualSettleDate=None,
                               ReasonCode="", ReasonText=""))
            continue
        reason = FAIL_FROM_INJECTION.get(tag)
        if reason is None and (r["_cpty"], mkt) in SSI_MISSING | SSI_STALE:
            reason = "SAFE"
        if reason is None and rng.random() < 0.04:
            reason = rng.choice(["LACK", "LACK", "MONY"])
        if reason is None:
            status.append(dict(TradeRef=ref, IntendedSettleDate=sd, Status="SETTLED", ActualSettleDate=sd,
                               ReasonCode="", ReasonText=""))
            continue
        if reason == "DDAT":
            delay = 1
        elif reason in ("LACK", "MONY"):
            delay = rng.choice([1, 2, 3, None])
        else:
            delay = rng.choice([2, 3, None, None])
        actual = add_business_days(sd, delay) if delay else None
        settled = actual is not None and actual <= AS_OF
        status.append(dict(TradeRef=ref, IntendedSettleDate=sd, Status="SETTLED" if settled else "FAILED",
                           ActualSettleDate=actual if settled else None, ReasonCode=reason,
                           ReasonText=REASON_TEXT[reason]))
    st_by_ref = {s["TradeRef"]: s for s in status}

    # ------------------------------------------------------------------- SSI master
    ssi = []
    for c in cps.values():
        for mkt in ("US", "UK", "EU", "IN"):
            if (c["code"], mkt) in SSI_MISSING:
                continue
            stale = (c["code"], mkt) in SSI_STALE
            ssi.append(dict(cpty_code=c["code"], market=mkt, agent_bic=c["bic"],
                            safekeeping_account=f"{c['code']}-{mkt}-{rng.randint(100000, 999999)}",
                            last_verified=date(2024, 3, 1) if stale else date(2026, rng.randint(1, 11), rng.randint(1, 28))))

    # ------------------------------------------------- positions & custody (MT535)
    opening_pos = {}
    for isin, s in sec.items():
        sells = sum(r["Quantity"] for r in raw if r["ISIN"] == isin and r["Side"] == "SELL")
        lot = 1_000_000 if s["asset_class"] != "EQUITY" else 1000
        opening_pos[isin] = int(round(sells * 1.5 / lot + 5)) * lot
    cust_pos = dict(opening_pos)
    for r in raw:
        st = st_by_ref[r["TradeID"]]
        if st["Status"] == "SETTLED" and st["ActualSettleDate"] <= AS_OF:
            cust_pos[r["ISIN"]] += r["Quantity"] if r["Side"] == "BUY" else -r["Quantity"]
    cust_pos["INE467B01029"] *= 2         # simulated 1:1 bonus issue, not yet booked internally
    cust_pos["NL0010273215"] -= 150       # unexplained difference

    for mkt in ("US", "UK", "EU", "IN"):
        lines = ["{1:F01OURBANKAXXX0000000000}{2:O5351800" + AS_OF.strftime("%y%m%d") + "CUSTBANKXXXX00000000002612151800N}{4:",
                 ":16R:GENL", ":28E:00001/ONLY", f":20C::SEME//POS{AS_OF:%Y%m%d}{mkt}", ":23G:NEWM",
                 f":98A::STAT//{AS_OF:%Y%m%d}", ":22F::STTY//CUST", f":97A::SAFE//{CUSTODY_ACCT[mkt]}",
                 ":17B::ACTI//Y", ":16S:GENL"]
        for isin, s in sec.items():
            if s["market"] != mkt:
                continue
            qtype = "FAMT" if s["asset_class"] != "EQUITY" else "UNIT"
            lines += [":16R:FIN", f":35B:ISIN {isin}", s["name"], f":93B::AGGR//{qtype}/{cust_pos[isin]},", ":16S:FIN"]
        lines.append("-}")
        (SWIFT_DIR / f"MT535_{mkt}_{AS_OF:%Y%m%d}.fin").write_text("\n".join(lines) + "\n", encoding="ascii")

    # -------------------------------------------- internal cash ledger + MT950s
    ledger = []
    for r in raw:
        if STATEMENT_START <= r["SettleDate"] <= AS_OF:
            signed = r["NetAmount"] if r["Side"] == "SELL" else -r["NetAmount"]
            ledger.append(dict(ledger_id=f"L-{r['TradeID']}", ccy=r["Currency"], value_date=r["SettleDate"],
                               amount=signed, type="SEC", ref=r["TradeID"], cpty=r["_cpty"], hint=r["ISIN"],
                               description=f"{r['Side']} {r['Quantity']:,} {r['SecurityName']}"))
    div_events = [("US0378331005", "USD", date(2026, 12, 10), 0.26, 0.85),
                  ("FR0000120271", "EUR", date(2026, 12, 11), 0.79, 0.75)]
    stmt_items = []
    for isin, ccy, vd, dps, paid_ratio in div_events:
        gross = round(opening_pos[isin] * dps, 2)
        ledger.append(dict(ledger_id=f"L-DIV-{isin}", ccy=ccy, value_date=vd, amount=gross, type="DIV",
                           ref=f"DIV-{isin}", cpty="", hint=isin, description=f"Dividend {sec[isin]['name']} (gross)"))
        stmt_items.append(dict(ccy=ccy, value_date=vd, amount=round(gross * paid_ratio, 2), ttype="NDIV",
                               ref="NONREF", supp=f"DIV {isin} {sec[isin]['name'][:16]}"))
    ledger.append(dict(ledger_id="L-FEE-NOV-USD", ccy="USD", value_date=date(2026, 12, 2), amount=-1250.00,
                       type="CHG", ref="FEE-NOV-USD", cpty="", hint="CUSTODY FEE", description="Custody fee Nov-26 accrual"))
    stmt_items.append(dict(ccy="USD", value_date=date(2026, 12, 2), amount=-1250.00, ttype="NCHG", ref="NONREF",
                           supp="CUSTODY FEE NOV 2026"))
    stmt_items.append(dict(ccy="USD", value_date=date(2026, 12, 8), amount=-35.00, ttype="NCHG", ref="NONREF",
                           supp="SWIFT/WIRE CHARGES"))
    stmt_items.append(dict(ccy="EUR", value_date=date(2026, 12, 9), amount=5000.00, ttype="NTRF", ref="NONREF",
                           supp="UNKNOWN REMITTER"))

    settled_trades = []
    for r in raw:
        st = st_by_ref[r["TradeID"]]
        if st["Status"] == "SETTLED" and STATEMENT_START <= st["ActualSettleDate"] <= AS_OF:
            cash = r["NetAmount"] + amount_adj.get(r["TradeID"], 0.0)
            signed = round(cash if r["Side"] == "SELL" else -cash, 2)
            settled_trades.append((r, st["ActualSettleDate"], signed))

    # bank nets some same-day, same-counterparty trades into one movement
    groups = {}
    for r, ad, signed in settled_trades:
        if ad == r["SettleDate"] and r["TradeID"] not in amount_adj:
            groups.setdefault((r["_cpty"], r["Currency"], ad), []).append((r, ad, signed))
    netted_refs = set()
    candidates = [g for g in groups.values() if 2 <= len(g) <= 4]
    rng.shuffle(candidates)
    for g in candidates[:3]:
        total = round(sum(x[2] for x in g), 2)
        stmt_items.append(dict(ccy=g[0][0]["Currency"], value_date=g[0][1], amount=total, ttype="NSEC",
                               ref="NONREF", supp=f"NET {len(g)} TRADES {g[0][0]['_cpty']}"))
        netted_refs |= {x[0]["TradeID"] for x in g}
    for r, ad, signed in settled_trades:
        if r["TradeID"] not in netted_refs:
            stmt_items.append(dict(ccy=r["Currency"], value_date=ad, amount=signed, ttype="NSEC",
                                   ref=r["TradeID"], supp=f"{r['_cpty']} {r['ISIN']}"))

    for ccy, opening in OPENING_CASH.items():
        bal, seq = opening, 0
        for d in business_days(STATEMENT_START, AS_OF):
            seq += 1
            items = [x for x in stmt_items if x["ccy"] == ccy and x["value_date"] == d]
            lines = ["{1:F01OURBANKAXXX0000000000}{2:O9501700" + d.strftime("%y%m%d") + "NOSTROBKXXXX00000000002612151700N}{4:",
                     f":20:ST{ccy}{d:%Y%m%d}", f":25:{NOSTRO[ccy]}", f":28C:{seq:05d}/001", _bal(":60F:", bal, d, ccy)]
            for x in items:
                dc = "C" if x["amount"] >= 0 else "D"
                amt = f"{abs(x['amount']):.2f}".replace(".", ",")
                lines.append(f":61:{d:%y%m%d}{d:%m%d}{dc}{amt}{x['ttype']}{x['ref']}//B{rng.randint(10**8, 10**9 - 1)}")
                lines.append(x["supp"][:34])
                bal = round(bal + x["amount"], 2)
            lines += [_bal(":62F:", bal, d, ccy), "-}"]
            (SWIFT_DIR / f"MT950_{ccy}_{d:%Y%m%d}.fin").write_text("\n".join(lines) + "\n", encoding="ascii")

    # --------------------------------------------------------------- write files
    fo = pd.DataFrame(raw)[["TradeID", "TradeDate", "ExecTime", "SettleDate", "Side", "ISIN", "SecurityName",
                            "Quantity", "Price", "Currency", "Counterparty", "Account", "Book", "Trader", "NetAmount"]]
    fo.to_csv(DATA_DIR / "fo_trades.csv", index=False)
    pd.DataFrame(bo).to_csv(DATA_DIR / "bo_trades.csv", index=False)
    pd.DataFrame(cust).to_csv(DATA_DIR / "custodian_confirms.csv", index=False)
    pd.DataFrame(status).to_csv(DATA_DIR / "settlement_status.csv", index=False)
    pd.DataFrame(ssi).to_csv(DATA_DIR / "ssi_master.csv", index=False)
    pd.DataFrame(sec.values()).to_csv(DATA_DIR / "security_master.csv", index=False)
    pd.DataFrame([dict(code=c["code"], name=c["name"], aliases="|".join(c["aliases"]), bic=c["bic"])
                  for c in cps.values()]).to_csv(DATA_DIR / "counterparty_master.csv", index=False)
    pd.DataFrame([dict(isin=k, quantity=v, as_of=OPENING_DATE) for k, v in opening_pos.items()]).to_csv(
        DATA_DIR / "opening_positions.csv", index=False)
    pd.DataFrame([dict(ccy=k, account=NOSTRO[k], balance=v, as_of=OPENING_DATE) for k, v in OPENING_CASH.items()]).to_csv(
        DATA_DIR / "opening_balances.csv", index=False)
    pd.DataFrame(ledger).to_csv(DATA_DIR / "internal_cash_ledger.csv", index=False)
    pd.DataFrame(truth).to_csv(DATA_DIR / "injected_breaks.csv", index=False)

    if verbose:
        n_fail = sum(1 for s in status if s["Status"] == "FAILED")
        print(f"  {len(raw)} FO trades, {len(bo)} BO bookings, {len(cust)} confirms, "
              f"{len(truth)} planted breaks, {n_fail} open fails, "
              f"{len(list(SWIFT_DIR.glob('*.fin')))} SWIFT files")


def _bal(tag, amount, d, ccy):
    dc = "C" if amount >= 0 else "D"
    return f"{tag}{dc}{d:%y%m%d}{ccy}{abs(amount):.2f}".replace(".", ",")


if __name__ == "__main__":
    generate()
