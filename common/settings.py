"""Shared settings for all three projects.

Everything that a real operations team would tune (business date, tolerances,
FX rates) lives here, so the engines themselves contain no magic numbers.
"""
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
SWIFT_DIR = DATA_DIR / "swift"
OUTPUT_DIR = ROOT / "output"

# Business date the recon runs "as of" (a Tuesday). Trades are generated from
# TRADE_START up to and including AS_OF.
AS_OF = date(2026, 12, 15)
TRADE_START = date(2026, 11, 30)
OPENING_DATE = date(2026, 11, 30)      # opening positions / balances (close of business)
STATEMENT_START = date(2026, 12, 1)    # first bank statement day

SEED = 2026
N_TRADES = 500

# Indicative FX used only to express exposure in one currency (USD).
FX_TO_USD = {"USD": 1.0, "EUR": 1.08, "GBP": 1.27, "INR": 0.0118}

# Matching tolerances (the same numbers are used by the pandas engine and the SQL cross-check).
PRICE_ABS_TOL = 0.01        # price units
PRICE_REL_TOL = 0.0001      # 1 bp of price
AMOUNT_ABS_TOL = 1.00       # currency units
AMOUNT_REL_TOL = 0.00005    # 0.5 bp of amount

# Settlement cycles in force in Dec 2026 (US/India T+1; EU/UK still T+2 until Oct 2027).
SETTLE_LAG = {"US": 1, "IN": 1, "UK": 2, "EU": 2}

# Illustrative CSDR cash-penalty daily rates (basis points of the failed value).
# Real rates are set by ESMA and change; treat these as a model input.
CSDR_DAILY_BPS = {
    ("EQUITY", "LIQUID"): 1.0,
    ("EQUITY", "ILLIQUID"): 0.5,
    ("GOVT_BOND", "LIQUID"): 0.10,
    ("CORP_BOND", "LIQUID"): 0.20,
    ("CORP_BOND", "ILLIQUID"): 0.20,
}
CSDR_MARKETS = {"EU"}       # UK did not adopt the EU penalty regime post-Brexit
