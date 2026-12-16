"""Minimal, dependency-free parsers for two SWIFT FIN (ISO 15022) messages:

  MT950  Statement Message           - what the nostro bank says moved on our cash account
  MT535  Statement of Holdings       - what the custodian says we hold

Only the fields a reconciliation needs are extracted, and every MT950 is
validated: opening balance + sum of entries must equal the closing balance.
"""
import re
from datetime import datetime

BLOCK4 = re.compile(r"\{4:\s*\n(.*?)\n-\}", re.S)
TAG = re.compile(r"^:(\d{2}[A-Z]?):(.*)$")
BALANCE = re.compile(r"^(?P<dc>[CD])(?P<date>\d{6})(?P<ccy>[A-Z]{3})(?P<amt>\d[\d,]*)$")
LINE61 = re.compile(
    r"^(?P<vdate>\d{6})(?P<edate>\d{4})?(?P<dc>RC|RD|C|D)(?P<funds>[A-Z])?(?P<amt>\d[\d,]*)"
    r"(?P<ttype>[SNF][A-Z0-9]{3})(?P<ref>[^/\n]{1,16})(?://(?P<bankref>[^\n]{1,16}))?(?:\n(?P<supp>.*))?$", re.S)
SIGN = {"C": 1, "D": -1, "RC": -1, "RD": 1}       # RC/RD are reversals


def _amount(s: str) -> float:
    return float(s.replace(",", "."))


def _fields(text: str):
    m = BLOCK4.search(text)
    if not m:
        raise ValueError("no block 4 found")
    fields = []
    for line in m.group(1).splitlines():
        t = TAG.match(line)
        if t:
            fields.append([t.group(1), t.group(2)])
        elif fields:
            fields[-1][1] += "\n" + line            # continuation line
    return fields


def _balance(value: str):
    b = BALANCE.match(value)
    if not b:
        raise ValueError(f"bad balance field: {value}")
    sign = 1 if b["dc"] == "C" else -1
    return dict(date=datetime.strptime(b["date"], "%y%m%d").date(), ccy=b["ccy"], amount=sign * _amount(b["amt"]))


def parse_mt950(text: str, source: str = ""):
    stmt = dict(source=source, entries=[])
    for tag, value in _fields(text):
        if tag == "20":
            stmt["stmt_ref"] = value.strip()
        elif tag == "25":
            stmt["account"] = value.strip()
        elif tag == "28C":
            stmt["stmt_no"] = value.strip()
        elif tag in ("60F", "60M"):
            stmt["opening"] = _balance(value.strip())
        elif tag in ("62F", "62M"):
            stmt["closing"] = _balance(value.strip())
        elif tag == "61":
            m = LINE61.match(value)
            if not m:
                raise ValueError(f"{source}: cannot parse :61: {value!r}")
            stmt["entries"].append(dict(
                value_date=datetime.strptime(m["vdate"], "%y%m%d").date(),
                amount=round(SIGN[m["dc"]] * _amount(m["amt"]), 2), ttype=m["ttype"], ref=m["ref"].strip(),
                bank_ref=(m["bankref"] or "").strip(), supp=(m["supp"] or "").strip()))
    total = round(stmt["opening"]["amount"] + sum(e["amount"] for e in stmt["entries"]), 2)
    stmt["ccy"] = stmt["opening"]["ccy"]
    stmt["balance_check"] = abs(total - stmt["closing"]["amount"]) < 0.005
    return stmt


def parse_mt535(text: str, source: str = ""):
    out = dict(source=source, holdings=[])
    current = None
    for tag, value in _fields(text):
        if tag == "97A" and value.startswith(":SAFE//"):
            out["account"] = value.split("//", 1)[1].strip()
        elif tag == "98A" and value.startswith(":STAT//"):
            out["stat_date"] = datetime.strptime(value.split("//", 1)[1].strip(), "%Y%m%d").date()
        elif tag == "16R" and value.strip() == "FIN":
            current = {}
        elif tag == "35B" and current is not None:
            first, *rest = value.split("\n")
            current["isin"] = first.replace("ISIN", "").strip()
            current["description"] = " ".join(rest).strip()
        elif tag == "93B" and current is not None and value.startswith(":AGGR//"):
            qtype, qty = value.split("//", 1)[1].split("/", 1)
            current["qty_type"] = qtype                 # UNIT = shares, FAMT = face amount
            current["quantity"] = _amount(qty.strip())
        elif tag == "16S" and value.strip() == "FIN" and current is not None:
            out["holdings"].append(current)
            current = None
    return out
