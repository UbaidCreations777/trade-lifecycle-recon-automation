"""Unit + end-to-end tests.  Run:  python -m unittest discover -s tests -v"""
import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.utils import add_business_days, business_days_between, is_valid_isin, norm_ref, within_tol  # noqa: E402
from p2_cash_position_recon.swift_parser import parse_mt535, parse_mt950  # noqa: E402

MT950 = """{1:F01OURBANKAXXX0000000000}{2:O9501700261201NOSTROBKXXXX00000000002612151700N}{4:
:20:STUSD20261201
:25:NOSTRO-USD-7781
:28C:00001/001
:60F:C261201USD1000,00
:61:2612011201D250,50NSECFO-2026000001//B123
NBS US0378331005
:61:2612011201C100,00NTRFNONREF
:62F:C261201USD849,50
-}"""

MT535 = """{1:F01OURBANKAXXX0000000000}{2:O535...}{4:
:16R:GENL
:98A::STAT//20261215
:97A::SAFE//SAFE-US-0001
:16S:GENL
:16R:FIN
:35B:ISIN US0378331005
APPLE INC
:93B::AGGR//UNIT/1500,
:16S:FIN
-}"""


class Helpers(unittest.TestCase):
    def test_isin(self):
        self.assertTrue(is_valid_isin("US0378331005"))       # Apple
        self.assertTrue(is_valid_isin("GB0005405286"))       # HSBC
        self.assertFalse(is_valid_isin("US0378331006"))      # bad check digit
        self.assertFalse(is_valid_isin("US03783310"))        # too short

    def test_business_days(self):
        self.assertEqual(add_business_days(date(2026, 12, 11), 1), date(2026, 12, 14))   # Fri -> Mon
        self.assertEqual(business_days_between(date(2026, 12, 11), date(2026, 12, 15)), 2)

    def test_ref_and_tolerance(self):
        self.assertEqual(norm_ref(" fo-2026000123 "), norm_ref("FO2026000123"))
        self.assertTrue(within_tol(100.0, 100.009, 0.01, 0.0001))
        self.assertFalse(within_tol(100.0, 100.5, 0.01, 0.0001))


class Swift(unittest.TestCase):
    def test_mt950(self):
        s = parse_mt950(MT950)
        self.assertTrue(s["balance_check"])
        self.assertEqual(len(s["entries"]), 2)
        self.assertEqual(s["entries"][0]["amount"], -250.50)
        self.assertEqual(s["entries"][0]["ref"], "FO-2026000001")
        self.assertEqual(s["entries"][0]["supp"], "NBS US0378331005")

    def test_mt950_detects_tampering(self):
        self.assertFalse(parse_mt950(MT950.replace("C261201USD849,50", "C261201USD850,50"))["balance_check"])

    def test_mt535(self):
        h = parse_mt535(MT535)["holdings"][0]
        self.assertEqual((h["isin"], h["qty_type"], h["quantity"]), ("US0378331005", "UNIT", 1500.0))


class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from data_generator.generate_data import generate
        from p1_trade_recon.recon_engine import main as p1
        from p2_cash_position_recon.recon import main as p2
        from p3_settlement_dashboard.lifecycle import main as p3
        generate(verbose=False)
        cls.p1 = p1(verbose=False)
        cls.p2 = p2(verbose=False)
        cls.p3 = p3(verbose=False)

    def test_trade_recon_finds_every_planted_break(self):
        self.assertEqual(self.p1["score"]["recall_pct"], 100.0)
        self.assertEqual(self.p1["score"]["precision_pct"], 100.0)
        self.assertTrue(self.p1["sql_ok"])

    def test_cash_proof_balances(self):
        self.assertTrue((self.p2["proof"]["check"] == "PASS").all())
        self.assertEqual((self.p2["results"]["method"] == "4-NETTING").sum(), 3)

    def test_position_breaks(self):
        pos = self.p2["positions"].set_index("isin")
        self.assertEqual(pos.loc["INE467B01029", "status"], "BREAK")        # bonus issue
        self.assertIn("corporate action", pos.loc["INE467B01029", "commentary"])
        self.assertEqual(pos.loc["NL0010273215", "residual_break"], -150)   # unexplained

    def test_dashboard_kpis(self):
        self.assertGreater(self.p3["open_fails"], 0)
        self.assertEqual(self.p3["our_fault"] + self.p3["cpty_fault"], self.p3["open_fails"])


if __name__ == "__main__":
    unittest.main()
