"""One command runs the whole pipeline end to end:
   generate data -> P1 trade recon -> P2 cash & position recon -> P3 lifecycle, fails & dashboard
Usage:  python run_all.py            (or double-click RUN_ALL.bat)
"""
import sys
import time
import webbrowser

from common.settings import AS_OF, OUTPUT_DIR


def step(title, fn):
    print(f"\n== {title}")
    t = time.perf_counter()
    out = fn()
    print(f"   done in {time.perf_counter() - t:.1f}s")
    return out


def main():
    from data_generator.generate_data import generate
    from p1_trade_recon.recon_engine import main as p1
    from p2_cash_position_recon.recon import main as p2
    from p3_settlement_dashboard.lifecycle import main as p3

    print(f"Trade lifecycle recon & automation suite - business date {AS_OF:%d %b %Y}")
    step("0. Generating synthetic trade world", generate)
    step("1. Three-way trade reconciliation (FO / BO / custodian)", p1)
    step("2. Nostro cash (MT950) & custody position (MT535) reconciliation", p2)
    step("3. Lifecycle, settlement fails & control dashboard", p3)
    dash = OUTPUT_DIR / f"P3_Control_Dashboard_{AS_OF:%Y%m%d}.html"
    print(f"\nAll reports are in {OUTPUT_DIR}")
    if "--open" in sys.argv:
        webbrowser.open(dash.as_uri())


if __name__ == "__main__":
    main()
