"""
dashboard.py - writes docs/index.html from kalshi_wx.db (+ calibration.json).
Picks-board layout: pick cards first (what to bet, how much), then an odds board
of every market, the model's form, and backtest results.

Signal groups:
  bet    city passed the backtest, nothing looks off
  check  something needs a look: huge edge / models disagree / today's temps
         missing / (with REQUIRE_BACKTEST=0) city not proven by the backtest
Signals from unproven cities are hidden unless REQUIRE_BACKTEST=0.
"""
import html
import json
import os
import sqlite3
import struct
import zlib
from datetime import datetime, timedelta, timezone

FEE_RATE = 0.07
HUGE_EDGE = 0.20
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

ICON = {
    "therm": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 14.8V5a2 2 0 1 0-4 0v9.8a4 4 0 1 0 4 0Z" fill="none" stroke="currentColor" stroke-width="2"/><circle cx="12" cy="17.5" r="1.8" fill="currentColor"/></svg>',
    "check": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12.5 4.5 4.5L19 7.5" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    "alert": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5 2.8 19.5h18.4L12 3.5Z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/><path d="M12 10v4.2" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/><circle cx="12" cy="16.9" r="1.2" fill="currentColor"/></svg>',
       "out": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    "refresh": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    "x": '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m7 7 10 10M17 7 7 17" stroke="currentColor" stroke-width="2.6" stroke-linecap="round"/></svg>',
}


# ---------------------------------------------------------------- helpers
def _fee(p):
    return FEE_RATE * p * (1 - p)


def _br(lo, hi):
    if lo <= -999:
        return f"≤{hi}°"
    if hi >= 999:
        return f"≥{lo}°"
    return f"{lo}–{hi}°"


def _br_words(lo, hi):
    if lo <= -999:
        return f"{hi}° or lower"
    if hi >= 999:
        return f"{lo}° or higher"
    return f"{lo} to {hi}°"


def _money(x):
    return f"${x:,.2f}"


def _et(t):
    return (t - timedelta(hours=5)).strftime("%-I:%M %p").replace(":00 ", " ")


def _next_scan(now):
    for d in range(2):
        for h, m in SCAN_TIMES_UTC:
            t = (now + timedelta(days=d)).replace(hour=h, minute=m, second=0, microsecond=0)
            if t > now:
                return t
    return None


def _day(lead, ev_date):
    if lead == 0:
        return "Today"
    if lead == 1:
        return "Tomorrow"
    return datetime.strptime(ev_date, "%Y-%m-%d").strftime("%a %b %-d")


def _temp_color(t):
    """Cold-to-hot ramp for the expected-high badge (all light enough for dark text)."""
    stops = [(10, (147, 197, 253)), (32, (125, 211, 252)), (50, (153, 246, 228)),
             (65, (253, 230, 138)), (80, (253, 186, 116)), (95, (252, 165, 165))]
    if t <= stops[0][0]:
        c = stops[0][1]
    elif t >= stops[-1][0]:
        c = stops[-1][1]
    else:
        for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
            if t0 <= t <= t1:
                f = (t - t0) / (t1 - t0)
                c = tuple(round(a + (b - a) * f) for a, b in zip(c0, c1))
                break
    return "#%02x%02x%02x" % c


def _strength(edge):
    """1-5 signal strength from edge points (8 pts is the entry bar)."""
    return max(1, min(5, int((edge * 100 - 8) // 3) + 1))


def _record(con):
    rows = con.execute("""
        SELECT s.side, s.price, s.lo, s.hi, o.high, s.run_ts FROM signals s
        JOIN outcomes o ON s.event = o.event
        WHERE s.run_ts = (SELECT MIN(run_ts) FROM signals s2
                          WHERE s2.market = s.market AND s2.side = s.side)
        ORDER BY s.run_ts""").fetchall()
    form, pnl, staked = [], 0.0, 0.0
    for side, price, lo, hi, high, _ in rows:
        hit = lo <= round(high) <= hi
        win = hit if side == "YES" else not hit
        cost = price + _fee(price)
        pnl += (1.0 if win else 0.0) - cost
        staked += cost
        form.append(win)
    q = con.execute("""SELECT q.p_model, q.yes_bid, q.yes_ask, q.lo, q.hi, o.high FROM quotes q
                       JOIN outcomes o ON q.event=o.event""").fetchall()
    bm = bk = 0.0
    for pm, yb, ya, lo, hi, high in q:
        y = 1.0 if lo <= round(high) <= hi else 0.0
        mid = (yb + ya) / 2 if 0 < ya < 1 else yb
        bm += (pm - y) ** 2
        bk += (mid - y) ** 2
    return dict(form=form, pnl=pnl, staked=staked,
                bm=bm / len(q) if q else None, bk=bk / len(q) if q else None)


# ---------------------------------------------------------------- app icon
def _icon_png(size):
    """App icon: sky-blue thermometer on navy, drawn with numpy, written as PNG."""
    import numpy as np
    ss = 4
    n = size * ss
    y, x = np.mgrid[0:n, 0:n] / n          # 0..1 coordinates
    cx = 0.5
    stem = (np.abs(x - cx) <= 0.085) & (y >= 0.20) & (y <= 0.66)
    top = (x - cx) ** 2 + (y - 0.20) ** 2 <= 0.085 ** 2
    bulb = (x - cx) ** 2 + (y - 0.72) ** 2 <= 0.155 ** 2
    outer = stem | top | bulb
    inner_stem = (np.abs(x - cx) <= 0.035) & (y >= 0.40) & (y <= 0.70)
    inner_bulb = (x - cx) ** 2 + (y - 0.72) ** 2 <= 0.105 ** 2
    inner = inner_stem | inner_bulb
    ticks = np.zeros_like(outer)
    for ty in (0.30, 0.40, 0.50):
        ticks |= (x >= cx + 0.12) & (x <= cx + 0.22) & (np.abs(y - ty) <= 0.018)
    img = np.zeros((n, n, 3))
    img[:] = (14, 26, 43)                   # navy
    img[outer] = (238, 243, 248)            # white glass
    img[inner] = (52, 211, 153)             # green mercury
    img[ticks] = (96, 165, 250)             # blue ticks
    img = img.reshape(size, ss, size, ss, 3).mean(axis=(1, 3)).round().astype("uint8")
    raw = b"".join(b"\x00" + row.tobytes() for row in img)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _write_app_files(folder):
    for name, size in (("icon-192.png", 192), ("icon-512.png", 512), ("apple-touch-icon.png", 180)):
        path = os.path.join(folder, name)
        if not os.path.exists(path):
            with open(path, "wb") as f:
                f.write(_icon_png(size))
    manifest = {"name": "Weather desk", "short_name": "Weather desk", "start_url": "./", "scope": "./",
                "display": "standalone", "background_color": "#0E1A2B", "theme_color": "#0E1A2B",
                "icons": [{"src": "icon-192.png", "sizes": "192x192", "type": "image/png"},
                          {"src": "icon-512.png", "sizes": "512x512", "type": "image/png"}]}
    with open(os.path.join(folder, "manifest.webmanifest"), "w") as f:
        json.dump(manifest, f)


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
    require_bt = (os.environ.get("REQUIRE_BACKTEST") or "1").strip().lower() not in ("0", "false", "no", "off")
    now = datetime.now(timezone.utc)

    events, picks = {}, []
    hidden = 0
    if run:
        for s, ev, d, lead, mu, sd, mu_e, mu_d, obs in con.execute(
                "SELECT series, event, ev_date, lead, mu, sd, mu_ens, mu_det, obs_max "
                "FROM preds WHERE run_ts=?", (run,)):
            events[ev] = dict(series=s, city=cities.get(s, {}).get("city", s), date=d, lead=lead,
                              mu=mu, sd=sd, mu_e=mu_e, mu_d=mu_d, obs=obs, rungs=[], hot={})
        for ev, mk, lo, hi, yb, ya, pm in con.execute(
                "SELECT event, market, lo, hi, yes_bid, yes_ask, p_model FROM quotes WHERE run_ts=?", (run,)):
            if ev in events:
                mid = (yb + ya) / 2 if 0 < ya < 1 else yb
                events[ev]["rungs"].append(dict(mk=mk, lo=lo, hi=hi, pm=pm, mid=mid))
        for ev, mk, side, price, pw, edge, qty, lo, hi in con.execute(
                "SELECT event, market, side, price, p_win, edge, contracts, lo, hi FROM signals "
                "WHERE run_ts=? ORDER BY edge DESC", (run,)):
            if ev not in events:
                continue
            e = events[ev]
            bt = calib.get(e["series"], {})
            flags = []
            if edge > HUGE_EDGE:
                flags.append("Unusually large edge")
            if e["lead"] == 0 and e["obs"] is None:
                flags.append("Today's temps missing")
            if e["mu_e"] is not None and e["mu_d"] is not None and abs(e["mu_e"] - e["mu_d"]) > 3:
                flags.append("Models disagree")
            if not bt.get("bt_edge"):
                if require_bt:
                    hidden += 1
                    continue
                flags.insert(0, "No backtest edge" if "bt_edge" in bt else "Not backtested")
            group = "check" if flags else "bet"
            e["hot"][mk] = side
            cost_each = price + _fee(price)
            n = max(1, min(int(qty), int(max_bet // cost_each)))
            picks.append(dict(group=group, flags=flags, e=e, ev=ev, side=side, price=price, pw=pw,
                              edge=edge, lo=lo, hi=hi, qty=n, cost=n * cost_each))

    order = {"bet": 0, "check": 1}
    picks.sort(key=lambda p: (order[p["group"]], -p["edge"]))
    n_bet = sum(p["group"] == "bet" for p in picks)
    n_chk = sum(p["group"] == "check" for p in picks)
    stake = sum(p["cost"] for p in picks if p["group"] == "bet")

    # ---------------- header + hero
    last_t = datetime.strptime(run, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) if run else None
    nxt = _next_scan(now)
    upd = (f"Updated {_et(last_t)} ET" if last_t else "Not updated yet")
    nxt_txt = f"Next {_et(nxt)}" if nxt else ""
    stale = ""
    if last_t:
        ms = int(last_t.timestamp() * 1000)
        stale = (f'<div class="banner" id="stale" role="alert" hidden>{ICON["alert"]}<span>Not updated in 11+ hours. '
                 f'Check the Actions tab before betting.</span></div>'
                 f'<script>if(Date.now()-{ms}>11*3600e3)document.getElementById("stale").hidden=false</script>')

    if not run:
        hero = '<h1>Waiting for the first scan</h1><p class="hero-sub">Run the workflow with <b>scan</b> in the Actions tab.</p>'
    elif n_bet:
        hero = (f'<h1><span class="hero-n">{n_bet}</span> pick{"s" if n_bet != 1 else ""} ready</h1>'
                f'<p class="hero-sub"><span class="pill pill-bet">{ICON["check"]}{_money(stake)} to stake</span>'
                f'<span class="muted">Max {_money(max_bet)} per pick</span></p>')
    else:
        why = ("Signals need a closer look" if n_chk else
               "No city has passed the backtest yet" if hidden else "Nothing clears the bar")
        hero = f'<h1>No picks right now</h1><p class="hero-sub"><span class="muted">{why}</span></p>'

    # ---------------- filter chips
    def chip(key, label, n, active=False):
        return (f'<button type="button" class="filter f-{key}" data-f="{key}" aria-pressed="{str(active).lower()}">'
                f'{label}<span class="count">{n}</span></button>')
    filters = ""
    if picks:
        filters = ('<div class="filters" role="group" aria-label="Filter picks">'
                   + chip("all", "All", len(picks), True) + chip("bet", "Bet", n_bet)
                   + chip("check", "Check", n_chk) + "</div>")

    # ---------------- pick cards
    status = {"bet": ("Bet", "check"), "check": ("Check first", "alert")}
    cards = []
    for p in picks:
        e = p["e"]
        lab, ic = status[p["group"]]
        strength = _strength(p["edge"]) if p["group"] == "bet" else 0
        bars = "".join(f'<i class="{"on" if i < strength else ""}"></i>' for i in range(5))
        meter = (f'<span class="strength" role="img" aria-label="Signal strength {strength} of 5">{bars}</span>'
                 if strength else "")
        flags = "".join(f'<span class="flag">{html.escape(f)}</span>' for f in p["flags"])
        pays = _money(p["qty"])
        tc = _temp_color(e["mu"])
        cards.append(f"""<article class="card g-{p['group']}" data-g="{p['group']}">
  <div class="ribbon">{ICON[ic]}<span>{lab}</span>{meter}</div>
  <div class="top">
    <div class="temp" style="--t:{tc}" title="Expected high"><span class="sr">Expected high</span>{e['mu']:.0f}°</div>
    <div class="who"><h3>{html.escape(e['city'])}</h3><span class="day">{_day(e['lead'], e['date'])}</span></div>
    <div class="edge"><b>+{p['edge'] * 100:.0f}</b><span>edge</span></div>
  </div>
  <div class="line"><span class="bracket">{_br(p['lo'], p['hi'])}</span><span class="side s-{p['side'].lower()}">{p['side']}</span></div>
  <div class="prob" role="img" aria-label="Model {p['pw'] * 100:.0f} percent chance, market price {p['price'] * 100:.0f} cents">
    <div class="track"><span class="fill" style="width:{p['pw'] * 100:.0f}%"></span><span class="mark" style="left:{p['price'] * 100:.0f}%"></span></div>
    <div class="legend"><span>Model <b>{p['pw'] * 100:.0f}%</b></span><span>Market <b>{p['price'] * 100:.0f}¢</b></span></div>
  </div>
  {f'<div class="flags">{flags}</div>' if flags else ''}
  <div class="slip">
    <div><span>Contracts</span><b>{p['qty']}</b></div>
    <div><span>Max price</span><b>{p['price'] * 100:.0f}¢</b></div>
    <div><span>Cost</span><b>{_money(p['cost'])}</b></div>
    <div class="win"><span>Pays</span><b>{pays}</b></div>
  </div>
  <a class="go" href="https://kalshi.com/events/{html.escape(p['ev'])}" target="_blank" rel="noopener">
    Open on Kalshi {ICON['out']}<span class="sr"> (opens in a new tab)</span></a>
</article>""")
    picks_html = ""
    if cards:
        picks_html = f'<section aria-labelledby="h-picks"><h2 id="h-picks">Picks</h2>{filters}<div class="cards">{"".join(cards)}</div></section>'
    elif run:
        msg = ("Signals this scan were only in cities that haven't passed the backtest."
               if hidden else "No signals this scan. Check back after the next update.")
        picks_html = ('<section class="empty"><div class="empty-icon">' + ICON["therm"] +
                      f'</div><p>{msg}</p></section>')

    # ---------------- odds board
    rows = []
    for e in sorted(events.values(), key=lambda e: (not e["hot"], e["lead"], e["city"])):
        if not e["rungs"]:
            continue
        chips = []
        for q in sorted(e["rungs"], key=lambda q: q["lo"]):
            gap = q["pm"] - q["mid"]
            tone = "yes" if gap > 0.05 else "no" if gap < -0.05 else "even"
            alpha = min(abs(gap) / 0.25, 1) if tone != "even" else 0
            side = e["hot"].get(q["mk"])
            tag = f'<em class="tag s-{side.lower()}">{side}</em>' if side else ""
            chips.append(
                f'<li class="odd t-{tone}{" hot" if side else ""}" style="--a:{alpha:.2f}">'
                f'<span class="ob">{_br(q["lo"], q["hi"])}</span>'
                f'<span class="om"><span class="sr">Model </span>{q["pm"] * 100:.0f}%</span>'
                f'<span class="op"><span class="sr">Market </span>{q["mid"] * 100:.0f}¢</span>{tag}</li>')
        obs = f'<span class="obs">Hit {e["obs"]:.0f}° so far</span>' if e["obs"] is not None else ""
        rows.append(f"""<div class="board-row">
  <div class="board-city"><span class="dot" style="--t:{_temp_color(e['mu'])}" aria-hidden="true"></span>
  <b>{html.escape(e['city'])}</b><span class="day">{_day(e['lead'], e['date'])}</span>{obs}</div>
  <ul class="odds" aria-label="{html.escape(e['city'])} brackets">{''.join(chips)}</ul></div>""")
    board = ""
    if rows:
        board = f"""<section aria-labelledby="h-board"><h2 id="h-board">All markets</h2>
<p class="key"><span class="k k-yes"></span>Model above price <span class="k k-no"></span>Model below price
<span class="k k-hot"></span>Pick</p>
<div class="board">{''.join(rows)}</div></section>"""

    # ---------------- form
    r = _record(con)
    form = r["form"][-20:]
    if form:
        dots = "".join(f'<li class="{"w" if w else "l"}">{ICON["check"] if w else ICON["x"]}'
                       f'<span class="sr">{"Win" if w else "Loss"}</span></li>' for w in form)
        wins = sum(r["form"])
        sign = "+" if r["pnl"] >= 0 else "−"
        form_html = (f'<div class="stat"><span>Record</span><b>{wins}–{len(r["form"]) - wins}</b></div>'
                     f'<div class="stat"><span>Profit (1 contract each)</span><b class="{"pos" if r["pnl"] >= 0 else "neg"}">'
                     f'{sign}{_money(abs(r["pnl"]))}</b></div>'
                     f'<div class="formline"><span>Last {len(form)}</span><ol class="form">{dots}</ol></div>')
    else:
        form_html = '<p class="muted">No settled picks yet.</p>'
    acc = ""
    if r["bm"] is not None:
        top = max(r["bm"], r["bk"]) or 1
        lead_txt = "Model ahead" if r["bm"] < r["bk"] else "Market ahead"
        acc = f"""<div class="acc" role="img" aria-label="Prediction error, lower is better: model {r['bm']:.3f}, market {r['bk']:.3f}. {lead_txt}.">
  <span class="acc-h">Prediction error (shorter is better)</span>
  <div class="acc-row"><span>Model</span><div class="abar"><i class="am" style="width:{r['bm'] / top * 100:.0f}%"></i></div><b>{r['bm']:.3f}</b></div>
  <div class="acc-row"><span>Market</span><div class="abar"><i class="ak" style="width:{r['bk'] / top * 100:.0f}%"></i></div><b>{r['bk']:.3f}</b></div>
  <p class="{'pos' if r['bm'] < r['bk'] else 'neg'}">{lead_txt}</p></div>"""
    form_sec = f'<section aria-labelledby="h-form"><h2 id="h-form">Form</h2><div class="formbox">{form_html}{acc}</div></section>'

    # ---------------- backtest chips
    tested = {s: v for s, v in calib.items() if "bt_n" in v}
    bt_sec = ""
    if tested:
        items = "".join(
            f'<li class="{"pass" if v.get("bt_edge") else "fail"}">{ICON["check"] if v.get("bt_edge") else ICON["x"]}'
            f'<b>{html.escape(cities.get(s, {}).get("city", s))}</b>'
            f'<span>{(v.get("bt_roi") or 0):+.0%}</span><span class="sr">{"passed" if v.get("bt_edge") else "no edge"}</span></li>'
            for s, v in sorted(tested.items(), key=lambda kv: (not kv[1].get("bt_edge"), -(kv[1].get("bt_roi") or -9))))
        n_pass = sum(1 for v in tested.values() if v.get("bt_edge"))
        bt_sec = f"""<section aria-labelledby="h-bt"><h2 id="h-bt">Cities <span class="h-note">{n_pass} of {len(tested)} passed the backtest</span></h2>
<ul class="cities">{items}</ul></section>"""

    how = f"""<details class="how"><summary>How to place a pick</summary><ol>
<li>Tap <b>Open on Kalshi</b> and find the bracket.</li>
<li>Choose the side shown, <b>Yes</b> or <b>No</b>.</li>
<li>Pick <b>Limit</b>, enter the max price and contracts.</li>
<li>Submit. If it doesn't fill, don't chase the price.</li></ol></details>"""

    css = """
:root{color-scheme:dark;--bg:#0E1A2B;--card:#152540;--card2:#1B2E4D;--line:#29406A;--ink:#EEF3F8;--soft:#A5B4C8;
--bet:#34D399;--bet-ink:#062B1E;--check:#FBBF24;--check-ink:#2E2002;--paper:#94A3B8;--paper-ink:#141C28;
--yes:#60A5FA;--no:#C084FC;--pos:#34D399;--neg:#FB7185;--focus:#FDE68A}
@media (prefers-color-scheme:light){:root{color-scheme:light;--bg:#EEF2F7;--card:#FFFFFF;--card2:#F3F6FA;--line:#D3DCE7;
--ink:#0F1B2D;--soft:#4F5F75;--bet:#0B7552;--bet-ink:#FFFFFF;--check:#94600F;--check-ink:#FFFFFF;--paper:#64748B;
--paper-ink:#FFFFFF;--yes:#1D64D8;--no:#7E3AC8;--pos:#0B7552;--neg:#C0263F;--focus:#1D64D8}}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--ink);font:400 16px/1.45 Barlow,system-ui,sans-serif}
.wrap{max-width:1080px;margin:0 auto;padding:env(safe-area-inset-top) max(16px,env(safe-area-inset-right)) 56px max(16px,env(safe-area-inset-left))}
h1,h2,h3,b,.bracket,.temp,.edge b{font-family:"Barlow Semi Condensed",Barlow,system-ui,sans-serif}
a{color:inherit}
:focus-visible{outline:3px solid var(--focus);outline-offset:2px;border-radius:6px}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
svg{width:1.1em;height:1.1em;flex:none}
.muted{color:var(--soft)}
.bar-top{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:16px 0;border-bottom:1px solid var(--line)}
.logo{white-space:nowrap;display:flex;align-items:center;gap:8px;font:700 19px "Barlow Semi Condensed",Barlow,sans-serif}
.logo svg{width:26px;height:26px;color:var(--yes)}
.times{display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end;align-items:center}
.refresh{display:grid;place-items:center;width:44px;height:44px;border-radius:999px;border:1px solid var(--line);
background:var(--card);color:var(--ink);cursor:pointer}
.refresh svg{width:20px;height:20px}
.tchip{background:var(--card);border:1px solid var(--line);border-radius:999px;padding:4px 12px;font-size:14px;color:var(--soft)}
.banner{display:flex;gap:10px;align-items:center;margin-top:14px;padding:12px 14px;border-radius:10px;background:var(--check);color:var(--check-ink);font-weight:600}
.hero{padding:28px 0 6px}
h1{margin:0;font-size:clamp(34px,7vw,54px);font-weight:700;line-height:1.05}
.hero-n{color:var(--bet)}
.hero-sub{display:flex;flex-wrap:wrap;align-items:center;gap:10px 14px;margin:12px 0 0;font-size:16px}
.pill{display:inline-flex;align-items:center;gap:6px;border-radius:999px;padding:6px 14px;font-weight:700;font-size:16px}
.pill-bet{background:var(--bet);color:var(--bet-ink)}
section{margin-top:34px}
h2{font-size:24px;margin:0 0 12px;font-weight:700}
.h-note{font:500 15px Barlow,sans-serif;color:var(--soft);margin-left:8px}
.filters{display:flex;gap:8px;overflow-x:auto;padding-bottom:4px;margin-bottom:14px}
.filter{display:inline-flex;align-items:center;gap:8px;min-height:44px;padding:0 16px;border-radius:999px;border:1.5px solid var(--line);
background:var(--card);color:var(--ink);font:600 15px Barlow,sans-serif;cursor:pointer;white-space:nowrap}
.filter .count{background:var(--card2);border-radius:999px;padding:1px 8px;font-size:13px}
.filter[aria-pressed=true]{background:var(--ink);color:var(--bg);border-color:var(--ink)}
.filter[aria-pressed=true] .count{background:var(--bg);color:var(--ink)}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;overflow:hidden;display:flex;flex-direction:column}
.ribbon{display:flex;align-items:center;gap:8px;padding:8px 14px;font-weight:700;font-size:15px}
.g-bet .ribbon{background:var(--bet);color:var(--bet-ink)}
.g-check .ribbon{background:var(--check);color:var(--check-ink)}
.strength{margin-left:auto;display:inline-flex;gap:3px;align-items:flex-end}
.strength i{width:5px;border-radius:2px;background:currentColor;opacity:.28}
.strength i:nth-child(1){height:6px}.strength i:nth-child(2){height:9px}.strength i:nth-child(3){height:12px}
.strength i:nth-child(4){height:15px}.strength i:nth-child(5){height:18px}
.strength i.on{opacity:1}
.top{display:flex;align-items:center;gap:12px;padding:14px 14px 4px}
.temp{width:52px;height:52px;border-radius:50%;background:var(--t);color:#0F1B2D;display:grid;place-items:center;font-weight:700;font-size:19px;flex:none}
.who{min-width:0}
.who h3{margin:0;font-size:21px;font-weight:700;line-height:1.1}
.day{font-size:14px;color:var(--soft)}
.edge{margin-left:auto;text-align:center;line-height:1}
.edge b{display:block;font-size:26px;color:var(--pos)}
.g-check .edge b{color:var(--check)}
.edge span{font-size:13px;color:var(--soft)}
.line{display:flex;align-items:center;gap:10px;padding:8px 14px 0}
.bracket{font-size:34px;font-weight:700;line-height:1}
.side{border-radius:8px;padding:4px 12px;font-weight:800;font-size:17px;color:#fff}
.s-yes{background:var(--yes)} .s-no{background:var(--no)}
@media (prefers-color-scheme:dark){.side,.tag{color:#0E1A2B}}
.prob{padding:12px 14px 0}
.track{position:relative;height:12px;border-radius:999px;background:var(--card2);border:1px solid var(--line)}
.fill{position:absolute;inset:0 auto 0 0;border-radius:999px;background:var(--pos)}
.g-check .fill{background:var(--check)}
.mark{position:absolute;top:-5px;bottom:-5px;width:3px;margin-left:-1.5px;background:var(--ink);border-radius:2px}
.legend{display:flex;justify-content:space-between;font-size:14px;color:var(--soft);margin-top:6px}
.legend b{color:var(--ink);font-size:16px}
.flags{display:flex;flex-wrap:wrap;gap:6px;padding:10px 14px 0}
.flag{font-size:13px;font-weight:600;border-radius:999px;padding:3px 10px;border:1.5px solid var(--check);color:var(--ink)}
.slip{display:grid;grid-template-columns:repeat(4,1fr);margin:14px 14px 0;border-radius:10px;background:var(--card2);border:1px solid var(--line)}
.slip div{padding:8px 6px;text-align:center;border-right:1px solid var(--line)} .slip div:last-child{border-right:0}
.slip span{display:block;font-size:12.5px;color:var(--soft)}
.slip b{font-size:20px}
.slip .win b{color:var(--pos)}
.go{display:flex;justify-content:center;align-items:center;gap:8px;min-height:48px;margin:14px;border-radius:10px;
background:var(--ink);color:var(--bg);font-weight:700;text-decoration:none}
.empty{display:flex;gap:14px;align-items:center;background:var(--card);border:1px solid var(--line);border-radius:16px;padding:18px}
.empty-icon svg{width:36px;height:36px;color:var(--soft)} .empty p{margin:0}
.key{display:flex;flex-wrap:wrap;align-items:center;gap:6px 14px;font-size:14px;color:var(--soft);margin:-4px 0 12px}
.k{display:inline-block;width:14px;height:14px;border-radius:4px;vertical-align:-2px;margin-right:-8px}
.k-yes{background:var(--yes)} .k-no{background:var(--no)} .k-hot{border:2px solid var(--ink)}
.board{background:var(--card);border:1px solid var(--line);border-radius:16px}
.board-row{display:grid;grid-template-columns:200px 1fr;gap:12px;align-items:center;padding:12px 14px;border-bottom:1px solid var(--line)}
.board-row:last-child{border-bottom:0}
.board-city{display:flex;flex-wrap:wrap;align-items:center;gap:2px 8px}
.board-city b{font-size:18px}
.dot{width:12px;height:12px;border-radius:50%;background:var(--t)}
.obs{font-size:13px;color:var(--soft);width:100%;padding-left:20px}
.odds{display:flex;gap:6px;overflow-x:auto;list-style:none;margin:0;padding:2px 2px 6px}
.odd{position:relative;flex:none;min-width:76px;padding:6px 8px;border-radius:10px;border:1px solid var(--line);background:var(--card2);
text-align:center;line-height:1.2}
.odd.t-yes{background:color-mix(in srgb,var(--yes) calc(var(--a)*48%),var(--card2))}
.odd.t-no{background:color-mix(in srgb,var(--no) calc(var(--a)*48%),var(--card2))}
.odd.hot{border:2px solid var(--ink)}
.ob{display:block;font:700 15px "Barlow Semi Condensed",Barlow,sans-serif}
.om{display:block;font-weight:600;font-size:14px}
.op{display:block;font-size:12.5px;color:var(--soft)}
.tag{position:absolute;top:-8px;right:-4px;font-style:normal;font-size:11px;font-weight:800;border-radius:6px;padding:1px 5px;color:#fff}
.formbox{display:flex;flex-wrap:wrap;gap:14px 28px;align-items:center;background:var(--card);border:1px solid var(--line);border-radius:16px;padding:16px}
.stat span{display:block;font-size:13.5px;color:var(--soft)} .stat b{font-size:28px}
.pos{color:var(--pos)} .neg{color:var(--neg)}
.formline span{display:block;font-size:13.5px;color:var(--soft);margin-bottom:4px}
.form{display:flex;flex-wrap:wrap;gap:4px;list-style:none;margin:0;padding:0}
.form li{width:24px;height:24px;border-radius:6px;display:grid;place-items:center}
.form li svg{width:15px;height:15px}
.form .w{background:var(--pos);color:var(--bet-ink)} .form .l{background:var(--neg);color:#fff}
.acc{flex:1 1 260px;min-width:240px}
.acc-h{display:block;font-size:13.5px;color:var(--soft);margin-bottom:2px}
.acc-row{display:grid;grid-template-columns:60px 1fr 50px;gap:8px;align-items:center;font-size:14px;margin:4px 0}
.abar{height:10px;border-radius:999px;background:var(--card2);border:1px solid var(--line);overflow:hidden}
.abar i{display:block;height:100%} .am{background:var(--yes)} .ak{background:var(--paper)}
.acc p{margin:6px 0 0;font-weight:700}
.cities{display:flex;flex-wrap:wrap;gap:8px;list-style:none;margin:0;padding:0}
.cities li{display:inline-flex;align-items:center;gap:6px;min-height:40px;padding:0 14px;border-radius:999px;font-size:15px;border:1.5px solid var(--line);background:var(--card)}
.cities li span{color:var(--soft);font-size:14px}
.cities .pass{border-color:var(--bet)} .cities .pass svg{color:var(--pos)} .cities .fail svg{color:var(--soft)}
.how{margin-top:34px;background:var(--card);border:1px solid var(--line);border-radius:16px;padding:0 16px}
.how summary{cursor:pointer;min-height:52px;display:flex;align-items:center;font-weight:700;font-size:17px}
.how ol{margin:0 0 16px;padding-left:22px} .how li{margin:6px 0}
footer{margin-top:30px;font-size:13px;color:var(--soft)}
@media (max-width:640px){.board-row{grid-template-columns:1fr}.slip b{font-size:18px}.bracket{font-size:30px}}
@media (prefers-reduced-motion:reduce){*{scroll-behavior:auto!important}}
"""
    js = """<script>
document.querySelectorAll('.filter').forEach(b=>b.addEventListener('click',()=>{
 const f=b.dataset.f;document.querySelectorAll('.filter').forEach(x=>x.setAttribute('aria-pressed',x===b));
 document.querySelectorAll('.card').forEach(c=>c.hidden=!(f==='all'||c.dataset.g===f));}));
</script>"""

    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex, nofollow"><title>Weather desk</title>
<link rel="manifest" href="manifest.webmanifest">
<link rel="apple-touch-icon" href="apple-touch-icon.png">
<link rel="icon" type="image/png" href="icon-192.png">
<meta name="theme-color" content="#0E1A2B">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Weather desk">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Barlow:wght@400;500;600;700&family=Barlow+Semi+Condensed:wght@600;700;800&display=swap" rel="stylesheet">
<style>{css}</style></head><body><div class="wrap">
<header class="bar-top"><div class="logo">{ICON['therm']}Weather desk</div>
<div class="times"><span class="tchip">{upd}</span>{f'<span class="tchip">{nxt_txt}</span>' if nxt_txt else ''}
<button type="button" class="refresh" onclick="location.reload()" aria-label="Refresh">{ICON['refresh']}</button></div></header>
{stale}
<main><div class="hero">{hero}</div>
{picks_html}
{board}
{form_sec}
{bt_sec}
{how}</main>
<footer>Prices move between updates. Model output from public data, not financial advice.</footer>
</div>{js}</body></html>"""
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w") as f:
        f.write(page)
    _write_app_files(os.path.dirname(out_path))
    return out_path
