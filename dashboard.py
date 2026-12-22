"""
dashboard.py - writes docs/index.html from kalshi_wx.db (+ calibration.json).
Called automatically at the end of every scan/settle; GitHub Pages serves docs/.
Design: each city-day is a "ladder" of brackets. The filled bar is the model's
probability, the thin dark tick is the market's price. Rows we'd trade glow ochre.
"""
import html
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

FEE_RATE = 0.07


def _fee(p):
    return FEE_RATE * p * (1 - p)


def _pct(x):
    return f"{x * 100:.0f}%"


def _label(lo, hi):
    if lo <= -999:
        return f"≤ {hi}°"
    if hi >= 999:
        return f"≥ {lo}°"
    return f"{lo}–{hi}°"


def _et(ts):
    t = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return (t - timedelta(hours=5)).strftime("%a %b %-d, %-I:%M %p ET")


def _record(con, days=None):
    """First time each (market, side) was flagged = the trade we'd have taken."""
    where = ""
    if days:
        cut = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        where = f"AND s.run_ts >= '{cut}'"
    rows = con.execute(f"""
        SELECT s.side, s.price, s.lo, s.hi, o.high FROM signals s
        JOIN outcomes o ON s.event = o.event
        WHERE s.run_ts = (SELECT MIN(run_ts) FROM signals s2
                          WHERE s2.market = s.market AND s2.side = s.side) {where}""").fetchall()
    n = wins = 0
    pnl = staked = 0.0
    for side, price, lo, hi, high in rows:
        hit = lo <= round(high) <= hi
        win = hit if side == "YES" else not hit
        cost = price + _fee(price)
        pnl += (1.0 if win else 0.0) - cost
        staked += cost
        wins += win
        n += 1
    return n, wins, pnl, staked


def build(db_path, calib_path, out_path, cities):
    con = sqlite3.connect(db_path)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"preds", "quotes", "signals", "outcomes"} <= tables:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS preds(run_ts TEXT, series TEXT, event TEXT, ev_date TEXT,
            lead INT, mu REAL, sd REAL, mu_ens REAL, mu_det REAL, bias REAL, spread REAL,
            obs_max REAL, grid TEXT, prob TEXT);
        CREATE TABLE IF NOT EXISTS quotes(run_ts TEXT, event TEXT, market TEXT, label TEXT,
            lo INT, hi INT, yes_bid REAL, yes_ask REAL, p_model REAL);
        CREATE TABLE IF NOT EXISTS signals(run_ts TEXT, event TEXT, market TEXT, label TEXT,
            side TEXT, price REAL, p_win REAL, edge REAL, contracts INT, lo INT, hi INT);
        CREATE TABLE IF NOT EXISTS outcomes(event TEXT PRIMARY KEY, high REAL);""")
    run = con.execute("SELECT MAX(run_ts) FROM quotes").fetchone()[0]
    calib = {}
    if os.path.exists(calib_path):
        with open(calib_path) as f:
            calib = json.load(f)

    events, sigs = {}, []
    if run:
        for s, ev, d, lead, mu, sd, mu_e, mu_d, obs in con.execute(
                "SELECT series, event, ev_date, lead, mu, sd, mu_ens, mu_det, obs_max "
                "FROM preds WHERE run_ts=?", (run,)):
            events[ev] = dict(series=s, city=cities.get(s, {}).get("city", s), date=d, lead=lead,
                              mu=mu, sd=sd, mu_e=mu_e, mu_d=mu_d, obs=obs, rungs=[], hot=set())
        for ev, mk, lab, lo, hi, yb, ya, pm in con.execute(
                "SELECT event, market, label, lo, hi, yes_bid, yes_ask, p_model FROM quotes "
                "WHERE run_ts=?", (run,)):
            if ev in events:
                mid = (yb + ya) / 2 if 0 < ya < 1 else yb
                events[ev]["rungs"].append(dict(mk=mk, lo=lo, hi=hi, yb=yb, ya=ya, pm=pm, mid=mid))
        for ev, mk, lab, side, price, pw, edge, qty, lo, hi in con.execute(
                "SELECT event, market, label, side, price, p_win, edge, contracts, lo, hi "
                "FROM signals WHERE run_ts=? ORDER BY edge DESC", (run,)):
            if ev in events:
                events[ev]["hot"].add(mk)
                sigs.append(dict(city=events[ev]["city"], date=events[ev]["date"], lo=lo, hi=hi,
                                 side=side, price=price, pw=pw, edge=edge, qty=qty))

    # ---------------- summary sentence (the hero)
    if not run:
        hero = "No scan has run yet. Run <code>python kalshi_wx.py scan</code> to fill this page."
    elif not sigs:
        hero = (f"Nothing clears the bar right now across {len(events)} city-days. "
                "That's the most common answer, and a fine one.")
    else:
        t = sigs[0]
        hero = (f"{len(sigs)} trade{'s' if len(sigs) != 1 else ''} clear the bar. "
                f"Strongest: {t['side']} on {html.escape(t['city'])} {_label(t['lo'], t['hi'])} "
                f"at {t['price'] * 100:.0f}¢, where the model says {_pct(t['pw'])}.")

    # ---------------- signals table
    sig_rows = "".join(
        f"<tr><td>{html.escape(x['city'])}</td>"
        f"<td>{_label(x['lo'], x['hi'])}</td><td class='side'>{x['side']}</td>"
        f"<td class='n'>{x['price'] * 100:.0f}¢</td><td class='n edge'>+{x['edge'] * 100:.0f}</td>"
        f"<td class='n'>{_pct(x['pw'])}</td><td class='n'>{x['qty']}</td>"
        f"<td class='n'>{datetime.strptime(x['date'], '%Y-%m-%d').strftime('%b %-d')}</td></tr>"
        for x in sigs)
    sig_html = (f"""<div class="scroll"><table class="sig"><thead><tr><th>City</th><th>Bracket</th>
        <th>Buy</th><th class='n'>Price</th><th class='n'>Edge</th><th class='n'>Model</th>
        <th class='n'>Qty</th><th class='n'>Day</th></tr></thead><tbody>{sig_rows}</tbody></table></div>""" if sigs else "")

    # ---------------- ladders
    order = sorted(events.values(), key=lambda e: (not e["hot"], e["date"], e["city"]))
    cards = []
    for e in order:
        if not e["rungs"]:
            continue
        rows = []
        for r in sorted(e["rungs"], key=lambda r: r["lo"]):
            edge_y = r["pm"] - r["ya"] - _fee(r["ya"]) if 0 < r["ya"] < 1 else -1
            edge_n = (1 - r["pm"]) - (1 - r["yb"]) - _fee(1 - r["yb"]) if r["yb"] > 0 else -1
            hot = " hot" if r["mk"] in e["hot"] else ""
            rows.append(
                f"<div class='rung{hot}'><span class='lab'>{_label(r['lo'], r['hi'])}</span>"
                f"<span class='track' role='img' aria-label='model {_pct(r['pm'])}, market {_pct(r['mid'])}'>"
                f"<span class='model' style='width:{min(r['pm'], 1) * 100:.1f}%'></span>"
                f"<span class='mkt' style='left:{min(r['mid'], 1) * 100:.1f}%'></span></span>"
                f"<span class='num'>{_pct(r['pm'])} <span class='vs'>vs</span> {r['mid'] * 100:.0f}¢</span></div>")
        d = datetime.strptime(e["date"], "%Y-%m-%d").strftime("%a %b %-d")
        notes = []
        if e["obs"] is not None:
            notes.append(f"already hit {e['obs']:.0f}°")
        if e["mu_e"] is not None and e["mu_d"] is not None and abs(e["mu_e"] - e["mu_d"]) > 3:
            notes.append(f"models split: ensemble {e['mu_e']:.0f}°, others {e['mu_d']:.0f}°")
        note = f"<p class='note'>{'; '.join(notes)}</p>" if notes else ""
        bt = calib.get(e["series"], {})
        badge = ""
        if "bt_edge" in bt:
            badge = ("<span class='badge good'>backtest edge</span>" if bt["bt_edge"]
                     else "<span class='badge'>no backtest edge</span>")
        cards.append(f"""<section class="city{' has-hot' if e['hot'] else ''}">
          <header><h3>{html.escape(e['city'])} <span class='d'>{d}</span></h3>{badge}
          <p class='fc'>Model high {e['mu']:.1f}° ± {e['sd']:.1f}</p></header>{note}
          <div class='ladder'>{''.join(rows)}</div></section>""")

    # ---------------- track record
    n, w, pnl, st = _record(con)
    n14, w14, pnl14, st14 = _record(con, 14)
    q = con.execute("""SELECT q.p_model, q.yes_bid, q.yes_ask, q.lo, q.hi, o.high FROM quotes q
                       JOIN outcomes o ON q.event=o.event""").fetchall()
    bm = bk = 0.0
    for pm, yb, ya, lo, hi, high in q:
        y = 1.0 if lo <= round(high) <= hi else 0.0
        mid = (yb + ya) / 2 if 0 < ya < 1 else yb
        bm += (pm - y) ** 2
        bk += (mid - y) ** 2
    if n:
        rec = (f"<p>Since you started: <strong>{n}</strong> flagged trades, {w / n:.0%} won, "
               f"<strong>{'+' if pnl >= 0 else '−'}${abs(pnl):.2f}</strong> at one contract per trade "
               f"(ROI {pnl / st:+.1%}). Last 14 days: {n14} trades, "
               f"{'+' if pnl14 >= 0 else '−'}${abs(pnl14):.2f}.</p>")
    else:
        rec = "<p>No settled trades yet. Results appear the morning after your first flagged trade settles.</p>"
    if q:
        better = bm < bk
        rec += (f"<p>Accuracy across {len(q):,} bracket prices (Brier, lower is better): model "
                f"<strong>{bm / len(q):.4f}</strong>, market <strong>{bk / len(q):.4f}</strong>. "
                + ("The model is ahead." if better else
                   "The market is ahead, so treat signals as paper trades for now.") + "</p>")

    bt_rows = []
    for s, v in sorted(calib.items(), key=lambda kv: -(kv[1].get("bt_roi") or -9)):
        if "bt_n" not in v:
            continue
        bt_rows.append(
            f"<tr class='{'good' if v.get('bt_edge') else ''}'><td>{html.escape(cities.get(s, {}).get('city', s))}</td>"
            f"<td class='n'>{v['bt_n']}</td><td class='n'>{v.get('bias', 0):+.1f}°</td>"
            f"<td class='n'>{v.get('sigma1', 0):.1f}°</td>"
            f"<td class='n'>{v.get('bt_brier_model', 0):.3f}</td><td class='n'>{v.get('bt_brier_mkt', 0):.3f}</td>"
            f"<td class='n'>{v.get('bt_trades', 0)}</td><td class='n'>{(v.get('bt_roi') or 0):+.0%}</td></tr>")
    bt_html = ""
    if bt_rows:
        bt_html = f"""<h2>Backtest, by city</h2>
        <p class='sub'>Out-of-sample: settings fit on the older 70% of days, scored on the newest 30%.
        Green rows beat the market on accuracy and made money at an 8-point edge threshold.</p>
        <div class='scroll'><table class='bt'><thead><tr><th>City</th><th class='n'>Days</th><th class='n'>Bias</th>
        <th class='n'>Spread</th><th class='n'>Brier model</th><th class='n'>Brier market</th>
        <th class='n'>Trades</th><th class='n'>ROI</th></tr></thead><tbody>{''.join(bt_rows)}</tbody></table></div>"""

    updated = _et(run) if run else "never"
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Weather desk</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Barlow:wght@400;500;600&family=Barlow+Semi+Condensed:wght@500;600;700&display=swap" rel="stylesheet">
<style>
:root{{color-scheme:light;--paper:#E9EEF2;--panel:#F6F8FA;--ink:#14213D;--soft:#55657A;--rule:#C9D3DC;
--model:#2A7F8F;--model-soft:#BFDCE1;--tick:#14213D;--hot:#C8811A;--hot-soft:#F3E1C2;--good:#2F7D4F}}
@media (prefers-color-scheme:dark){{:root{{color-scheme:dark;--paper:#0F1A2A;--panel:#16233A;--ink:#DCE4EC;
--soft:#93A3B8;--rule:#2A3A55;--model:#4FB3C2;--model-soft:#1F4550;--tick:#F2F5F8;--hot:#E3A447;--hot-soft:#4A3718;--good:#5CC08A}}}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--paper);color:var(--ink);font:400 16px/1.55 Barlow,system-ui,sans-serif}}
main{{max-width:1040px;margin:0 auto;padding:28px 20px 60px}}
h1,h2,h3{{font-family:"Barlow Semi Condensed",Barlow,sans-serif;font-weight:600;line-height:1.15;margin:0}}
h1{{font-size:15px;font-weight:600;color:var(--soft);letter-spacing:.01em}}
.hero{{font-family:"Barlow Semi Condensed",Barlow,sans-serif;font-size:clamp(26px,4.2vw,40px);font-weight:600;
max-width:30ch;margin:6px 0 6px;line-height:1.12}}
.stamp{{color:var(--soft);font-size:14px;margin:0 0 26px}}
h2{{font-size:22px;margin:44px 0 10px}}
.sub{{color:var(--soft);max-width:70ch;margin:0 0 14px;font-size:15px}}
.scroll{{overflow-x:auto}}
table{{border-collapse:collapse;width:100%;font-size:15px;font-variant-numeric:tabular-nums}}
th{{text-align:left;font-weight:500;color:var(--soft);border-bottom:1.5px solid var(--ink);padding:6px 10px 6px 0}}
td{{border-bottom:1px solid var(--rule);padding:7px 10px 7px 0}}
th,td{{white-space:nowrap}}
.n{{text-align:right}}
.sig td.side{{font-weight:600}} .sig td.edge{{color:var(--hot);font-weight:600}}
.bt tr.good td:first-child{{color:var(--good);font-weight:600}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(310px,1fr));gap:18px;margin-top:14px}}
.city{{background:var(--panel);padding:16px 16px 12px;border-top:3px solid var(--rule)}}
.city.has-hot{{border-top-color:var(--hot)}}
.city header{{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 10px;margin-bottom:10px}}
.city h3{{font-size:20px}} .city .d{{color:var(--soft);font-weight:500}}
.fc{{margin:0;width:100%;color:var(--soft);font-size:14px}}
.note{{margin:-4px 0 8px;font-size:13.5px;color:var(--hot)}}
.badge{{font-size:12.5px;color:var(--soft);border:1px solid var(--rule);padding:0 6px;border-radius:3px}}
.badge.good{{color:var(--good);border-color:var(--good)}}
.rung{{display:grid;grid-template-columns:92px 1fr 92px;align-items:center;gap:10px;padding:3px 0;font-size:14px}}
.lab{{font-variant-numeric:tabular-nums}}
.track{{position:relative;height:14px;background:linear-gradient(var(--rule),var(--rule)) 0 50%/100% 1px no-repeat}}
.model{{position:absolute;left:0;top:2px;bottom:2px;background:var(--model-soft);border-right:2px solid var(--model)}}
.mkt{{position:absolute;top:-2px;bottom:-2px;width:2px;margin-left:-1px;background:var(--tick)}}
.num{{text-align:right;font-variant-numeric:tabular-nums;color:var(--soft)}} .vs{{opacity:.7}}
.rung.hot .lab,.rung.hot .num{{color:var(--hot);font-weight:600}}
.rung.hot .model{{background:var(--hot-soft);border-right-color:var(--hot)}}
.key{{display:flex;gap:18px;flex-wrap:wrap;font-size:14px;color:var(--soft);margin-top:6px}}
.key i{{display:inline-block;vertical-align:middle;margin-right:6px}}
.k1{{width:22px;height:10px;background:var(--model-soft);border-right:2px solid var(--model)}}
.k2{{width:2px;height:16px;background:var(--tick)}} .k3{{width:22px;height:10px;background:var(--hot-soft);border-right:2px solid var(--hot)}}
footer{{margin-top:48px;color:var(--soft);font-size:13px;max-width:70ch}}
code{{font-size:.92em}}
@media (max-width:520px){{.rung{{grid-template-columns:78px 1fr 80px;gap:8px;font-size:13px}}}}
</style></head><body><main>
<h1>Weather desk, Kalshi daily highs</h1>
<p class="hero">{hero}</p>
<p class="stamp">Last scan {updated}. Prices move; check the live ask before you buy.</p>
{sig_html}
<h2>Every city, bracket by bracket</h2>
<div class="key"><span><i class="k1"></i>Model probability</span><span><i class="k2"></i>Market price</span>
<span><i class="k3"></i>Bracket we'd trade</span></div>
<div class="grid">{''.join(cards) or '<p>No open markets in the last scan.</p>'}</div>
<h2>Track record</h2>{rec}
{bt_html}
<footer>Built from public Kalshi, NWS and Open-Meteo data. Model output, not financial advice.
Edges are after Kalshi's estimated taker fee.</footer>
</main></body></html>"""
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w") as f:
        f.write(page)
    return out_path
