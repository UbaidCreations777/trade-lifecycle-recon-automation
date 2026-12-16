"""Renders one self-contained HTML control dashboard (no internet, no libraries)
that pulls together Project 1 (trade recon), Project 2 (cash & positions) and
Project 3 (lifecycle & fails). Works offline - open it in any browser."""
import html
import json

from common.settings import AS_OF, OUTPUT_DIR

CSS = """
:root{--bg:#f6f7f9;--surface:#ffffff;--border:#e3e6ea;--text:#191919;--text2:#5f6368;--bar:#257de0;
--track:#eef1f4;--good:#0a7d1e;--good-bg:#e5f4e8;--crit:#c42b2c;--crit-bg:#fbe7e7;--warn:#8a5a00;--warn-bg:#fff3d6;}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#111214;--surface:#191919;--border:#2c2f33;
--text:#efefef;--text2:#9c9c9c;--bar:#338ced;--track:#26292d;--good:#3ecf57;--good-bg:#173a1e;--crit:#ff7b7c;
--crit-bg:#3d1c1c;--warn:#f5c04a;--warn-bg:#3a2e12;}}
:root[data-theme="dark"]{--bg:#111214;--surface:#191919;--border:#2c2f33;--text:#efefef;--text2:#9c9c9c;--bar:#338ced;
--track:#26292d;--good:#3ecf57;--good-bg:#173a1e;--crit:#ff7b7c;--crit-bg:#3d1c1c;--warn:#f5c04a;--warn-bg:#3a2e12;}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:1240px;margin:0 auto;padding:24px 16px 48px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:15px;margin:0 0 12px}.sub{color:var(--text2);margin:0 0 20px}
.section{font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:var(--text2);margin:28px 0 10px}
.grid{display:grid;gap:12px}.kpis{grid-template-columns:repeat(4,minmax(0,1fr))}
.two{grid-template-columns:repeat(2,minmax(0,1fr))}
@media (max-width:900px){.kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.two{grid-template-columns:1fr}}
.card{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:16px;min-width:0}
.kpi .label{color:var(--text2);font-size:12px}.kpi .value{font-size:26px;font-weight:600;margin:2px 0}
.kpi .note{color:var(--text2);font-size:12px}
.bar-row{display:grid;grid-template-columns:minmax(90px,48%) 1fr minmax(44px,auto);gap:10px;align-items:center;padding:4px 0;cursor:default}
.bar-row:focus{outline:2px solid var(--bar);outline-offset:2px;border-radius:4px}
.bar-label{font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bar-track{height:14px;background:var(--track);border-radius:4px;overflow:hidden}
.bar{display:block;height:100%;background:var(--bar);border-radius:0 4px 4px 0;min-width:2px}
.bar-row:hover .bar{filter:brightness(1.12)}.bar-val{font-size:13px;font-variant-numeric:tabular-nums;color:var(--text)}
details{margin-top:10px}summary{color:var(--text2);font-size:12px;cursor:pointer}
.tbl{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:12.5px}
th,td{padding:6px 8px;border-bottom:1px solid var(--border);text-align:left;white-space:nowrap}
th{color:var(--text2);font-weight:600}td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
td.wrap{white-space:normal;min-width:220px}
.badge{display:inline-block;padding:1px 8px;border-radius:999px;font-size:12px;font-weight:600}
.ok{background:var(--good-bg);color:var(--good)}.bad{background:var(--crit-bg);color:var(--crit)}
.mid{background:var(--warn-bg);color:var(--warn)}
#tip{position:fixed;pointer-events:none;background:var(--text);color:var(--surface);padding:6px 9px;border-radius:6px;
font-size:12px;opacity:0;transition:opacity .08s;z-index:9;max-width:280px}
footer{color:var(--text2);font-size:12px;margin-top:32px}
"""
JS = """
const tip=document.getElementById('tip');
function show(e,el){tip.textContent=el.dataset.tip;tip.style.opacity=1;const r=el.getBoundingClientRect();
const x=e&&e.clientX?e.clientX:r.left+r.width/2,y=e&&e.clientY?e.clientY:r.top;
tip.style.left=Math.min(x+12,innerWidth-tip.offsetWidth-8)+'px';tip.style.top=Math.max(y-36,8)+'px';}
document.querySelectorAll('[data-tip]').forEach(el=>{el.addEventListener('mousemove',e=>show(e,el));
el.addEventListener('focus',()=>show(null,el));['mouseleave','blur'].forEach(t=>el.addEventListener(t,()=>tip.style.opacity=0));});
"""


def esc(x):
    return html.escape(str(x))


def usd(v):
    v = float(v)
    if abs(v) >= 1e6:
        return f"${v / 1e6:,.1f}m"
    if abs(v) >= 1e3:
        return f"${v / 1e3:,.0f}k"
    return f"${v:,.0f}"


def badge(ok, yes="PASS", no="FAIL"):
    return f'<span class="badge {"ok" if ok else "bad"}">{"&#10003; " + yes if ok else "&#10005; " + no}</span>'


def kpi(label, value, note=""):
    return f'<div class="card kpi"><div class="label">{esc(label)}</div><div class="value">{value}</div><div class="note">{note}</div></div>'


def bars(title, items, value_fmt=str, table_headers=("Item", "Value")):
    """items: list of (label, value, tooltip)."""
    peak = max([v for _, v, _ in items] + [1])
    rows = "".join(
        f'<div class="bar-row" tabindex="0" data-tip="{esc(t)}"><span class="bar-label" title="{esc(l)}">{esc(l)}</span>'
        f'<span class="bar-track"><span class="bar" style="width:{100 * v / peak:.1f}%"></span></span>'
        f'<span class="bar-val">{esc(value_fmt(v))}</span></div>' for l, v, t in items)
    table = "".join(f"<tr><td>{esc(l)}</td><td class='num'>{esc(value_fmt(v))}</td><td>{esc(t)}</td></tr>" for l, v, t in items)
    return (f'<div class="card"><h2>{esc(title)}</h2>{rows}<details><summary>Show as table</summary><div class="tbl"><table>'
            f'<tr><th>{table_headers[0]}</th><th class="num">{table_headers[1]}</th><th>Detail</th></tr>{table}</table></div></details></div>')


def table(title, headers, rows, num_cols=()):
    head = "".join(f'<th class="{"num" if i in num_cols else ""}">{esc(h)}</th>' for i, h in enumerate(headers))
    body = "".join("<tr>" + "".join(
        f'<td class="{"num" if i in num_cols else ("wrap" if i == len(r) - 1 else "")}">{c}</td>' for i, c in enumerate(r)) + "</tr>"
        for r in rows)
    return f'<div class="card"><h2>{esc(title)}</h2><div class="tbl"><table><tr>{head}</tr>{body}</table></div></div>'


def build_dashboard(k, funnel, fo, fails):
    p1 = json.loads((OUTPUT_DIR / "p1_summary.json").read_text())
    p2 = json.loads((OUTPUT_DIR / "p2_summary.json").read_text())
    open_f = fails[fails.status == "FAILED"]
    leg = {l["leg"]: l for l in p1["legs"]}

    kpis = "".join([
        kpi("Trades captured", f"{k['trades']}", f"{k['due']} due, {k['pending']} pending"),
        kpi("STP rate", f"{k['stp_rate']}%", "no manual touch end to end"),
        kpi("Settlement efficiency", f"{k['settle_eff_value']}%", f"by value ({k['settle_eff_count']}% by count)"),
        kpi("Open fails", f"{k['open_fails']}", f"{usd(k['open_fails_usd'])} &middot; oldest {k['oldest_fail']} bd"),
        kpi("Fail root cause", f"{k['our_fault']} / {k['cpty_fault']}", "our side / counterparty"),
        kpi("CSDR penalties (est.)", usd(k['csdr_pay']), f"to pay &middot; {usd(k['csdr_receive'])} to receive"),
        kpi("Open trade breaks", f"{p1['open_breaks']}", f"{p1['high']} high priority &middot; {usd(p1['usd_exposure'])}"),
        kpi("Recon self-test", f"{p1['self_test']['recall_pct']:.0f}%",
            f"recall &middot; {p1['self_test']['precision_pct']:.0f}% precision &middot; SQL {p1['sql_crosscheck']}"),
    ])

    captured = funnel[0][1]
    funnel_chart = bars("Lifecycle funnel - trades due to settle", [
        (name, n, f"{name}: {n} of {captured} ({100 * n / captured:.1f}%)") for name, n in funnel],
        table_headers=("Stage", "Trades"))

    reasons = open_f.groupby(["reason_code", "reason_text"]).agg(n=("trade_ref", "count"), v=("usd_value", "sum")).reset_index()
    reasons = reasons.sort_values("n", ascending=False)
    reason_chart = bars("Open fails by reason code", [
        (f"{r.reason_code} - {r.reason_text.replace('Unmatched - ', '')}", int(r.n), f"{r.n} fails, {usd(r.v)}")
        for r in reasons.itertuples()], table_headers=("Reason", "Fails"))

    buckets = [("1 business day", 1, 1), ("2-3 days", 2, 3), ("4-5 days", 4, 5), ("6+ days", 6, 999)]
    aging_chart = bars("Open fails by age", [
        (lbl, int(((open_f.fail_days >= lo) & (open_f.fail_days <= hi)).sum()),
         f"{usd(open_f.loc[(open_f.fail_days >= lo) & (open_f.fail_days <= hi), 'usd_value'].sum())} failing")
        for lbl, lo, hi in buckets], table_headers=("Age", "Fails"))

    cp = open_f.groupby("counterparty").agg(n=("trade_ref", "count"), v=("usd_value", "sum")).reset_index().sort_values("v", ascending=False)
    cpty_chart = bars("Open fail value by counterparty", [
        (r.counterparty, float(r.v), f"{r.n} fails, {usd(r.v)}") for r in cp.itertuples()], value_fmt=usd,
        table_headers=("Counterparty", "USD value"))

    by_type = sorted(p1["by_type"].items(), key=lambda x: -x[1])
    names = {"MISSING_IN_BO": "Missing in BO", "MISSING_IN_FO": "Missing in FO", "ISIN_MISMATCH": "ISIN mismatch",
             "CPTY_MISMATCH": "Counterparty mismatch", "QTY_MISMATCH": "Quantity mismatch"}
    break_chart = bars("Trade recon breaks by type (Project 1)", [
        (names.get(t, t.replace("_", " ").capitalize()), n, f"{n} open") for t, n in by_type],
        table_headers=("Break type", "Breaks"))

    legs_tbl = table("Trade reconciliation legs (Project 1)",
                     ["Leg", "Left records", "Right records", "Exact ref", "Composite key", "With breaks", "Missing", "Clean match"],
                     [[esc(l["leg"].replace("_", " vs ")), l["left_records"], l["right_records"], l["matched_exact_ref"],
                       l["matched_composite_key"], l["matched_with_breaks"], l["missing_on_right"] + l["missing_on_left"],
                       f'{l["clean_match_rate_pct"]}%'] for l in p1["legs"]], num_cols=(1, 2, 3, 4, 5, 6, 7))

    proof_tbl = table("Nostro cash proof from MT950 (Project 2)",
                      ["Ccy", "Bank closing", "Ledger closing", "Difference", "Unexplained", "Open breaks", "Proof"],
                      [[c["ccy"], f'{c["bank_closing"]:,.2f}', f'{c["ledger_closing"]:,.2f}', f'{c["difference"]:,.2f}',
                        f'{c["unexplained"]:,.2f}', c["open_breaks"], badge(c["check"] == "PASS")] for c in p2["proof"]],
                      num_cols=(1, 2, 3, 4, 5))

    cash_tbl = table("Cash exceptions needing action (Project 2)", ["Ccy", "Type", "Ref", "Difference", "USD", "Commentary"],
                     [[c["ccy"], f'<span class="badge {"mid" if c["status"].startswith("EXPLAINED") else "bad"}">'
                                 f'{esc(c["status"].replace("_", " ").title())}</span>', esc(c["refs"]),
                       f'{c["difference"]:,.2f}', usd(c["usd_value"]), esc(c["commentary"])] for c in p2["cash_breaks"]],
                     num_cols=(3, 4))

    pos = [p for p in p2["positions"] if p["status"] != "MATCHED"]
    pos.sort(key=lambda p: (p["status"] != "BREAK", -p["residual_value_usd"]))
    pos_tbl = table("Custody position recon from MT535 (Project 2)",
                    ["Security", "Books", "Custodian", "Difference", "Residual", "Status", "Commentary"],
                    [[esc(p["security"]), f'{p["contractual_settled_position"]:,.0f}', f'{p["custodian_position"]:,.0f}',
                      f'{p["difference"]:,.0f}', f'{p["residual_break"]:,.0f}',
                      f'<span class="badge {"bad" if p["status"] == "BREAK" else "mid"}">'
                      f'{"&#10005; Break" if p["status"] == "BREAK" else "&#9679; Timing"}</span>', esc(p["commentary"])]
                     for p in pos], num_cols=(1, 2, 3, 4))

    queue = open_f.head(15)
    queue_tbl = table("Priority work queue - top 15 open fails",
                      ["#", "Trade", "Counterparty", "Security", "USD", "Age", "Reason", "Root cause", "Escalation", "CSDR est.", "Next action"],
                      [[i + 1, esc(r.trade_ref), esc(r.counterparty), esc(r.security), usd(r.usd_value), f"{r.fail_days} bd",
                        esc(r.reason_code), f'<span class="badge {"bad" if r.fault == "OURS" else "mid"}">{esc(r.root_cause)}</span>',
                        esc(r.escalation_level), (f"{usd(r.csdr_penalty_usd)} {r.csdr_direction.lower()}" if r.csdr_penalty_usd else "-"),
                        esc(r.next_action)] for i, r in enumerate(queue.itertuples())], num_cols=(0, 4, 5))

    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Trade lifecycle control dashboard</title>
<style>{CSS}</style></head><body><main>
<h1>Trade lifecycle control dashboard</h1>
<p class="sub">Business date {AS_OF:%d %b %Y} &middot; trade recon, nostro &amp; custody recon, settlement fails &middot; synthetic data</p>
<div class="grid kpis">{kpis}</div>
<div class="section">Lifecycle &amp; settlement</div>
<div class="grid two">{funnel_chart}{reason_chart}{aging_chart}{cpty_chart}</div>
<div class="section">Action list</div>
{queue_tbl}
<div class="section">Reconciliations</div>
<div class="grid">{legs_tbl}{break_chart}{proof_tbl}{cash_tbl}{pos_tbl}</div>
<footer>Generated by p3_settlement_dashboard &middot; STP = booked clean, SSI valid, confirmed and settled on the intended date.
CSDR rates are illustrative model inputs. All trades, counterparties and accounts are fictional.</footer>
</main><div id="tip" role="tooltip"></div><script>{JS}</script></body></html>"""
    path = OUTPUT_DIR / f"P3_Control_Dashboard_{AS_OF:%Y%m%d}.html"
    path.write_text(page, encoding="utf-8")
    return path
