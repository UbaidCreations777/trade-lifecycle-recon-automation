"""Re-runs the FO vs BO recon in SQL (in-memory SQLite) and checks it lands on
exactly the same break counts as the pandas engine. Two independent
implementations agreeing is a cheap, strong control."""
import sqlite3
from pathlib import Path

import pandas as pd

from common.settings import AMOUNT_ABS_TOL, AMOUNT_REL_TOL, PRICE_ABS_TOL, PRICE_REL_TOL

SQL = (Path(__file__).resolve().parent / "recon_fo_bo.sql").read_text()
COLS = ["ref", "trade_date", "settle_date", "side", "isin", "qty", "price", "ccy", "cpty", "net_amount"]


def _prep(df):
    out = df[COLS].copy()
    for c in ("trade_date", "settle_date"):
        out[c] = out[c].dt.strftime("%Y-%m-%d")
    return out


def sql_crosscheck(fo: pd.DataFrame, bo: pd.DataFrame, engine_breaks: pd.DataFrame):
    con = sqlite3.connect(":memory:")
    _prep(fo).to_sql("fo", con, index=False)
    _prep(bo).to_sql("bo", con, index=False)
    res = pd.read_sql_query(SQL, con, params=dict(px_abs=PRICE_ABS_TOL, px_rel=PRICE_REL_TOL,
                                                  amt_abs=AMOUNT_ABS_TOL, amt_rel=AMOUNT_REL_TOL))
    con.close()
    sql_counts = res[res.recon_status != "MATCHED"].groupby("recon_status").size()
    eng_counts = engine_breaks[engine_breaks.leg == "FO_BO"].groupby("break_type").size()
    types = sorted(set(sql_counts.index) | set(eng_counts.index))
    rows = pd.DataFrame(dict(break_type=types,
                             sql_count=[int(sql_counts.get(t, 0)) for t in types],
                             engine_count=[int(eng_counts.get(t, 0)) for t in types]))
    rows["check"] = ["PASS" if a == b else "FAIL" for a, b in zip(rows.sql_count, rows.engine_count)]
    return rows, bool((rows["check"] == "PASS").all())
