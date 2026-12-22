"""
dashboard.py - writes docs/index.html from kalshi_wx.db (+ calibration.json).
Called at the end of every scan/settle. The page answers one question first:
what should I bet right now, and how much?

Every signal lands in one of three groups:
  bet    - city passed the backtest and nothing about the signal looks off
  check  - city passed, but something needs a human look (huge edge, models
           disagree, today's observed temps didn't load)
  paper  - city hasn't passed the backtest; tracked automatically, not bet
"""
import html
import json
import math
import os
import sqlite3
from datetime import datetime, timedelta, timezone

FEE_RATE = 0.07
HUGE_EDGE = 0.20          # edges above this usually mean the model is missing something
SCAN_TIMES_UTC = [(2, 0), (11, 30), (17, 0), (21, 0)]
SCHEMA = """
CREATE TABLE IF NOT EXISTS preds(run_ts TEXT, series TEXT, event TEXT, ev_date TEXT,
    lead INT, mu REAL, sd REAL, mu_ens REAL, mu_det REAL, bias REAL, spread REAL,
    obs_max REAL, grid TEXT, prob TEXT);
CREATE TABLE IF NOT EXISTS quotes(run_ts TEXT, event TEXT, market TEXT, label TEXT,
    lo INT, hi INT, yes_bid REAL, yes_ask REAL, p_model REAL);
CREATE TABLE IF NOT EXISTS signals(run_ts TEXT, event TEXT, market TEXT, label TEXT,
    side TEXT, price REAL, p_win REAL, edge REAL, contracts INT, lo INT, hi INT);
CREATE TABLE IF NOT EXISTS outcomes(event TEXT PRIMARY KEY, high REAL);
"""


# ---------------------------------------------------------------- helpers
def _fee(p):
    return FEE_RATE * p * (1 - p)


def _label(lo, hi):
    if lo <= -999:
        return f"{hi}° or lower"
    if hi >= 999:
        return f"{lo}° or higher"
    return f"{lo}–{hi}°"


def _short(lo, hi):
    if lo <= -999:
        return f"≤ {hi}°"
    if hi >= 999:
        return f"≥ {lo}°"
    return f"{lo}–{hi}°"


def _money(x):
    return f"${x:,.2f}"


def _to_et(t):
    return t - timedelta(hours=5)


def _fmt_et(t):
    return _to_et(t).strftime("%a %b %-d, %-I:%M %p ET").replace(":00 ", " ")


def _next_scan(now):
    for d in range(2):
        for h, m in SCAN_TIMES_UTC:
            t = (now + timedelta(days=d)).replace(hour=h, minute=m, second=0, microsecond=0)
            if t > now:
                return t
    return None


def _day_word(lead, ev_date):
    d = datetime.strptime(ev_date, "%Y-%m-%d").strftime("%a %b %-d")
    return ("Today", d) if lead == 0 else ("Tomorrow", d) if lead == 1 else (d, d)


def _record(con):
    """First time each (market, side) was flagged = the trade we'd have taken."""
    rows = con.execute("""
        SELECT s.side, s.price, s.lo, s.hi, o.high FROM signals s
        JOIN outcomes o ON s.event = o.event
        WHERE s.run_ts = (SELECT MIN(run_ts) FROM signals s2
                          WHERE s2.market = s.market AND s2.side = s.side)""").fetchall()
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
    q = con.execute("""SELECT q.p_model, q.yes_bid, q.yes_ask, q.lo, q.hi, o.high FROM quotes q
                       JOIN outcomes o ON q.event=o.event""").fetchall()
    bm = bk = 0.0
    for pm, yb, ya, lo, hi, high in q:
        y = 1.0 if lo <= round(high) <= hi else 0.0
        mid = (yb + ya) / 2 if 0 < ya < 1 else yb
        bm += (pm - y) ** 2
        bk += (mid - y) ** 2
    return dict(n=n, wins=wins, pnl=pnl, staked=staked, nq=len(q),
                brier_model=bm / len(q) if q else None, brier_mkt=bk / len(q) if q else None)


# ---------------------------------------------------------------- build
def build(db_path, calib_path, out_path, cities):
    con = sqlite3.connect(db_path)
    con.executescript(SCHEMA)
    run = con.execute("SELECT MAX(run_ts) FROM quotes").fetchone()[0]
    calib = {}
    if os.path.exists(calib_path):
        with open(calib_path) as f:
            calib = json.load(f)
    max_bet = float(os.environ.get("MAX_BET") or 10)
    now = datetime.now(timezone.utc)

    events = {}
    sigs = []
    if run:
        for s, ev, d, lead, mu, sd, mu_e, mu_d, obs in con.execute(
                "SELECT series, event, ev_date, lead, mu, sd, mu_ens, mu_det, obs_max "
                "FROM preds WHERE run_ts=?", (run,)):
            events[ev] = dict(series=s, city=cities.get(s, {}).get("city", s), date=d, lead=lead,
                              mu=mu, sd=sd, mu_e=mu_e, mu_d=mu_d, obs=obs, rungs=[], hot=set())
        for ev, mk, lo, hi, yb, ya, pm in con.execute(
                "SELECT event, market, lo, hi, yes_bid, yes_ask, p_model FROM quotes WHERE run_ts=?",
                (run,)):
            if ev in events:
                mid = (yb + ya) / 2 if 0 < ya < 1 else yb
                events[ev]["rungs"].append(dict(mk=mk, lo=lo, hi=hi, pm=pm, mid=mid))
        for ev, mk, side, price, pw, edge, qty, lo, hi in con.execute(
                "SELECT event, market, side, price, p_win, edge, contracts, lo, hi FROM signals "
                "WHERE run_ts=? ORDER BY edge DESC", (run,)):
            if ev not in events:
                continue
            e = events[ev]
            e["hot"].add(mk)
            bt = calib.get(e["series"], {})
            reasons = []
            if edge > HUGE_EDGE:
                reasons.append(f"The edge is {edge * 100:.0f} points. Gaps this big usually mean the "
                               "model is missing something traders can see, like how warm it's already been.")
            if e["lead"] == 0 and e["obs"] is None:
                reasons.append("Today's observed temperatures didn't load, so the model doesn't know "
                               "how warm it has already been.")
            if e["mu_e"] is not None and e["mu_d"] is not None and abs(e["mu_e"] - e["mu_d"]) > 3:
                reasons.append(f"The forecast models disagree ({e['mu_e']:.0f}° vs {e['mu_d']:.0f}°).")
            if not bt.get("bt_edge"):
                group = "paper"
                why = ("Backtest found no edge in this city." if "bt_edge" in bt
                       else "This city hasn't been backtested yet.")
            elif reasons:
                group, why = "check", " ".join(reasons)
            else:
                group, why = "bet", ""
            cost_each = price + _fee(price)
            show_qty = max(1, min(int(qty), int(max_bet // cost_each)))
            sigs.append(dict(group=group, why=why, city=e["city"], ev=ev, lead=e["lead"], date=e["date"],
                             side=side, price=price, pw=pw, edge=edge, lo=lo, hi=hi,
                             qty=show_qty, capped=show_qty < qty, cost=show_qty * cost_each))

    bets = [x for x in sigs if x["group"] == "bet"]
    checks = [x for x in sigs if x["group"] == "check"]
    papers = [x for x in sigs if x["group"] == "paper"]

    # ---------------- hero
    last_t = datetime.strptime(run, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) if run else None
    nxt = _next_scan(now)
    if not run:
        hero = "Waiting for the first scan."
        sub = ("In the Actions tab, run the workflow with task scan. This page fills in a few "
               "minutes later.")
    elif bets:
        total = sum(x["cost"] for x in bets)
        hero = f"Place {len(bets)} bet{'s' if len(bets) != 1 else ''}."
        sub = (f"{_money(total)} total. Each bet is capped at {_money(max_bet)}; "
               "change that with the MAX_BET variable.")
    elif checks:
        hero = "No clear bets right now."
        sub = (f"{len(checks)} signal{'s' if len(checks) != 1 else ''} in proven cities "
               f"need{'s' if len(checks) == 1 else ''} a closer look first. See below.")
    elif papers:
        hero = "No bets right now."
        sub = (f"The model flagged {len(papers)} trade{'s' if len(papers) != 1 else ''}, but only in "
               "cities that haven't passed the backtest. They're tracked as paper trades.")
    else:
        hero = "No bets right now."
        sub = "Nothing clears the bar. That's the most common answer, and a fine one."
    stamp = (f"Updated {_fmt_et(last_t)}" if last_t else "Not updated yet")
    if nxt:
        stamp += f". Next update {_to_et(nxt).strftime('%-I:%M %p ET').replace(':00 ', ' ')}."
    # checked in the browser, against the time you open the page
    stale_html = ""
    if last_t:
        ms = int(last_t.timestamp() * 1000)
        stale_html = (f"<p class='alert' id='stale' hidden>This page hasn't updated in over 11 hours, so "
                      f"a scheduled run probably failed. Check the Actions tab before betting.</p>"
                      f"<script>if(Date.now()-{ms}>11*3600e3)document.getElementById('stale').hidden=false</script>")

    # ---------------- slips
    def slip(x, kind):
        day, d = _day_word(x["lead"], x["date"])
        br = _label(x["lo"], x["hi"])
        cond = f"the high is {br}" if x["side"] == "YES" else f"the high is anything but {br}"
        capped = " (capped by MAX_BET)" if x["capped"] else ""
        why = f"<p class='why'>{html.escape(x['why'])}</p>" if x["why"] else ""
        return f"""<article class="slip {kind}">
  <header><h3>{html.escape(x['city'])} <span>{br}</span></h3>
  <p class="when"><strong>{day}</strong>{'' if day == d else ', ' + d}</p></header>
  {why}
  <dl class="order">
    <div><dt>Side</dt><dd class="side-{x['side'].lower()}">{x['side']}</dd></div>
    <div><dt>Contracts</dt><dd>{x['qty']}</dd></div>
    <div><dt>Max price</dt><dd>{x['price'] * 100:.0f}¢</dd></div>
  </dl>
  <p class="money">Costs about <strong>{_money(x['cost'])}</strong>{capped}. Pays
  <strong>{_money(x['qty'])}</strong> if {cond}.</p>
  <p class="odds">Model {x['pw'] * 100:.0f}% vs market {x['price'] * 100:.0f}%.
  <a href="https://kalshi.com/events/{html.escape(x['ev'])}" target="_blank" rel="noopener">Open on Kalshi</a></p>
</article>"""

    sections = []
    if bets:
        sections.append(f"""<section class="group"><h2>Place these</h2>
<p class="lede">Use a limit order at the price shown or lower. If the price on Kalshi has moved
higher, skip it.</p><div class="slips">{''.join(slip(x, 'bet') for x in bets)}</div></section>""")
    if checks:
        sections.append(f"""<section class="group"><h2>Check before betting</h2>
<p class="lede">These are in proven cities, but something looks off. Read the note, check the
latest readings, and bet only if it still makes sense.</p>
<div class="slips">{''.join(slip(x, 'check') for x in checks)}</div></section>""")
    if papers:
        items = "".join(
            f"<li><strong>{html.escape(x['city'])} {_label(x['lo'], x['hi'])}</strong>, "
            f"{_day_word(x['lead'], x['date'])[0].lower()}: {x['side']} at {x['price'] * 100:.0f}¢, "
            f"model {x['pw'] * 100:.0f}%. <span class='muted'>{html.escape(x['why'])}</span></li>"
            for x in papers)
        sections.append(f"""<section class="group"><h2>Paper trades only</h2>
<p class="lede">Don't bet these. They're recorded automatically so the track record shows whether
the model would have been right.</p><ul class="paper">{items}</ul></section>""")

    # ---------------- track record
    r = _record(con)
    if r["n"]:
        sign = "+" if r["pnl"] >= 0 else "−"
        rec = (f"<p>{r['n']} flagged trades have settled. {r['wins'] / r['n']:.0%} won, for "
               f"<strong>{sign}{_money(abs(r['pnl']))}</strong> at one contract each "
               f"(ROI {r['pnl'] / r['staked']:+.0%}).</p>")
    else:
        rec = "<p>No flagged trades have settled yet. Results show up the morning after.</p>"
    if r["brier_model"] is not None:
        ahead = r["brier_model"] < r["brier_mkt"]
        rec += (f"<p>Accuracy (Brier score, lower is better): model {r['brier_model']:.3f}, market "
                f"{r['brier_mkt']:.3f}. "
                + ("<strong class='good'>The model is ahead.</strong>" if ahead else
                   "<strong class='warn'>The market is ahead, so stick to small bets or paper trades.</strong>")
                + "</p>")

    # ---------------- backtest
    tested = {s: v for s, v in calib.items() if "bt_n" in v}
    passed = [cities.get(s, {}).get("city", s) for s, v in tested.items() if v.get("bt_edge")]
    bt_html = ""
    if tested:
        rows = "".join(
            f"<tr><td>{'<strong class=good>Passed</strong>' if v.get('bt_edge') else '<span class=muted>No edge</span>'}</td>"
            f"<td>{html.escape(cities.get(s, {}).get('city', s))}</td><td class='n'>{v['bt_n']}</td>"
            f"<td class='n'>{(v.get('bt_brier_model') or 0):.3f}</td><td class='n'>{(v.get('bt_brier_mkt') or 0):.3f}</td>"
            f"<td class='n'>{v.get('bt_trades', 0)}</td><td class='n'>{(v.get('bt_roi') or 0):+.0%}</td></tr>"
            for s, v in sorted(tested.items(), key=lambda kv: (not kv[1].get("bt_edge"), -(kv[1].get("bt_roi") or -9))))
        summary = (f"Passed: {', '.join(passed)}." if passed else "No city has passed yet.")
        bt_html = f"""<details><summary>Backtest results <span class="muted">{html.escape(summary)}</span></summary>
<p class="lede">Settings were fit on older days and scored on the newest 30%, which the model never saw.
A city passes when the model beats the market on accuracy and makes money.</p>
<div class="scroll"><table><thead><tr><th>Result</th><th>City</th><th class="n">Days</th>
<th class="n">Model accuracy</th><th class="n">Market accuracy</th><th class="n">Trades</th>
<th class="n">ROI</th></tr></thead><tbody>{rows}</tbody></table></div></details>"""

    # ---------------- ladders
    cards = []
    for e in sorted(events.values(), key=lambda e: (not e["hot"], e["lead"], e["city"])):
        if not e["rungs"]:
            continue
        rungs = []
        for q in sorted(e["rungs"], key=lambda q: q["lo"]):
            hot = " hot" if q["mk"] in e["hot"] else ""
            rungs.append(
                f"<div class='rung{hot}'><span>{_short(q['lo'], q['hi'])}</span>"
                f"<span class='track' role='img' aria-label='model {q['pm'] * 100:.0f} percent, market {q['mid'] * 100:.0f} cents'>"
                f"<span class='bar' style='width:{min(q['pm'], 1) * 100:.1f}%'></span>"
                f"<span class='tick' style='left:{min(q['mid'], 1) * 100:.1f}%'></span></span>"
                f"<span class='n'>{q['pm'] * 100:.0f}% / {q['mid'] * 100:.0f}¢</span></div>")
        day, d = _day_word(e["lead"], e["date"])
        obs = f" Already hit {e['obs']:.0f}°." if e["obs"] is not None else ""
        cards.append(f"""<div class="ladder"><h4>{html.escape(e['city'])} <span>{day}</span></h4>
<p class="muted">Model expects {e['mu']:.0f}° (give or take {e['sd']:.0f}°).{obs}</p>{''.join(rungs)}</div>""")
    ladders = ""
    if cards:
        ladders = f"""<details><summary>Every city, bracket by bracket <span class="muted">{len(cards)} markets</span></summary>
<p class="key"><span><i class="k-bar"></i>Model's chance</span><span><i class="k-tick"></i>Market price</span>
<span><i class="k-hot"></i>Flagged bracket</span></p>
<div class="ladders">{''.join(cards)}</div></details>"""

    how = """<details><summary>How to place a bet on Kalshi</summary><ol class="steps">
<li>Tap Open on Kalshi, or search the city's highest-temperature market. Match the day.</li>
<li>Find the bracket and pick the side shown, Yes or No.</li>
<li>Switch the order type to Limit. Enter the max price as your limit, and the number of contracts.</li>
<li>Submit. If it doesn't fill, leave it or cancel it. Don't raise your price to chase it.</li>
</ol></details>"""

    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>Weather desk</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Barlow:wght@400;500;600&family=Barlow+Semi+Condensed:wght@600;700&display=swap" rel="stylesheet">
<style>
:root{{color-scheme:light;--paper:#E9EEF2;--panel:#F7F9FB;--ink:#14213D;--soft:#5A6A7E;--rule:#CCD5DE;
--bet:#2F7D4F;--bet-soft:#DCEFE3;--check:#B5731A;--check-soft:#F5E6CC;--model:#2A7F8F;--model-soft:#C3DEE3;
--yes:#2F7D4F;--no:#A3412F}}
@media (prefers-color-scheme:dark){{:root{{color-scheme:dark;--paper:#0F1A2A;--panel:#172338;--ink:#E1E8EF;
--soft:#98A8BC;--rule:#2B3B56;--bet:#5CC08A;--bet-soft:#173A2A;--check:#E3A447;--check-soft:#3E2F17;
--model:#4FB3C2;--model-soft:#1E4550;--yes:#5CC08A;--no:#E58471}}}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--paper);color:var(--ink);font:400 16px/1.5 Barlow,system-ui,sans-serif}}
main{{max-width:920px;margin:0 auto;padding:28px 18px 64px}}
h1,h2,h3,h4{{font-family:"Barlow Semi Condensed",Barlow,sans-serif;font-weight:700;line-height:1.1;margin:0}}
a{{color:inherit}} a:focus-visible,summary:focus-visible{{outline:2px solid var(--model);outline-offset:2px}}
.brand{{font-size:15px;font-weight:600;color:var(--soft);margin:0 0 6px}}
h1{{font-size:clamp(34px,6vw,52px);letter-spacing:-.01em}}
.sub{{font-size:18px;margin:8px 0 4px;max-width:60ch}}
.stamp{{color:var(--soft);font-size:14px;margin:0}}
.alert{{background:var(--check-soft);color:var(--ink);padding:10px 14px;margin:16px 0 0;border-left:4px solid var(--check)}}
.group{{margin-top:40px}}
h2{{font-size:24px}}
.lede{{color:var(--soft);margin:6px 0 14px;max-width:66ch}}
.slips{{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:14px}}
.slip{{background:var(--panel);padding:16px 16px 14px;border-left:5px solid var(--rule)}}
.slip.bet{{border-left-color:var(--bet)}} .slip.check{{border-left-color:var(--check)}}
.slip header{{margin-bottom:12px}}
.slip h3{{font-size:22px}} .slip h3 span{{font-weight:600;color:var(--soft)}}
.when{{margin:2px 0 0;font-size:14px;color:var(--soft)}} .when strong{{color:var(--ink);font-weight:600}}
.why{{background:var(--check-soft);margin:0 0 12px;padding:8px 10px;font-size:14px;line-height:1.4}}
.order{{display:grid;grid-template-columns:repeat(3,1fr);margin:0;border:1px solid var(--rule)}}
.order div{{padding:8px 10px;border-right:1px solid var(--rule)}} .order div:last-child{{border-right:0}}
.order dt{{font-size:13px;color:var(--soft)}}
.order dd{{margin:2px 0 0;font:700 28px/1 "Barlow Semi Condensed",Barlow,sans-serif;font-variant-numeric:tabular-nums}}
.money{{margin:12px 0 4px;font-size:15px}}
.odds{{margin:0;font-size:14px;color:var(--soft);display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap}}
.odds a{{color:var(--ink);font-weight:600}}
table{{border-collapse:collapse;width:100%;font-size:15px;font-variant-numeric:tabular-nums}}
th{{text-align:left;font-weight:500;color:var(--soft);border-bottom:1.5px solid var(--ink);padding:6px 12px 6px 0}}
td{{border-bottom:1px solid var(--rule);padding:8px 12px 8px 0;vertical-align:top}}
th,td{{white-space:nowrap}} td.muted{{white-space:normal;min-width:200px}}
.n{{text-align:right}} .scroll{{overflow-x:auto}}
.muted{{color:var(--soft);font-weight:400}} .good{{color:var(--bet)}} .warn{{color:var(--check)}}
.record{{margin-top:44px}} .record p{{max-width:66ch;margin:8px 0}}
details{{margin-top:18px;background:var(--panel);padding:0 16px}}
details[open]{{padding-bottom:16px}}
summary{{cursor:pointer;padding:14px 0;font-weight:600;font-size:17px;list-style-position:inside}}
summary .muted{{font-size:15px;margin-left:6px}}
.ladders{{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:22px 26px}}
.ladder h4{{font-size:18px}} .ladder h4 span{{font-weight:600;color:var(--soft)}}
.ladder p{{margin:2px 0 8px;font-size:14px}}
.rung{{display:grid;grid-template-columns:70px 1fr 78px;gap:8px;align-items:center;font-size:13.5px;padding:2px 0;font-variant-numeric:tabular-nums}}
.track{{position:relative;height:12px;background:linear-gradient(var(--rule),var(--rule)) 0 50%/100% 1px no-repeat}}
.bar{{position:absolute;left:0;top:2px;bottom:2px;background:var(--model-soft);border-right:2px solid var(--model)}}
.tick{{position:absolute;top:-2px;bottom:-2px;width:2px;margin-left:-1px;background:var(--ink)}}
.rung.hot span:first-child,.rung.hot .n{{color:var(--check);font-weight:600}}
.rung.hot .bar{{background:var(--check-soft);border-right-color:var(--check)}}
.key{{display:flex;flex-wrap:wrap;gap:16px;font-size:14px;color:var(--soft);margin:0 0 14px}}
.key i{{display:inline-block;vertical-align:middle;margin-right:6px}}
.k-bar{{width:20px;height:9px;background:var(--model-soft);border-right:2px solid var(--model)}}
.k-tick{{width:2px;height:14px;background:var(--ink)}}
.k-hot{{width:20px;height:9px;background:var(--check-soft);border-right:2px solid var(--check)}}
.steps{{margin:0;padding-left:22px}} .steps li{{margin:6px 0;max-width:64ch}}
ul.paper{{margin:0;padding:0;list-style:none;max-width:70ch}}
ul.paper li{{padding:10px 0;border-bottom:1px solid var(--rule)}}
footer{{margin-top:40px;color:var(--soft);font-size:13px;max-width:66ch}}
@media (max-width:480px){{.order dd{{font-size:24px}}.rung{{grid-template-columns:62px 1fr 70px}}}}
</style></head><body><main>
<p class="brand">Weather desk</p>
<h1>{hero}</h1>
<p class="sub">{sub}</p>
<p class="stamp">{stamp}</p>
{stale_html}
{''.join(sections)}
<section class="record"><h2>How the model is doing</h2>{rec}</section>
{bt_html}
{ladders}
{how}
<footer>Prices move between updates, so check the live price before you bet. Built from public
Kalshi, NWS and Open-Meteo data. Model output, not financial advice.</footer>
</main></body></html>"""
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w") as f:
        f.write(page)
    return out_path
