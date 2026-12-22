#!/usr/bin/env python3
"""
kalshi_wx.py - daily-high temperature model for Kalshi weather markets.

Same idea as Lesniak's hourly bot, adapted to the DAILY high markets:
  1. Build our own probability distribution for each city's official high.
  2. Read every bracket's bid/ask from Kalshi (public API, no key needed).
  3. Flag brackets where (model prob - price - fee) clears a threshold.
  4. Log everything, settle against Kalshi's official result, recalibrate.

Distribution = log-odds blend (the article's trick) of:
  - ENSEMBLE: ~150 members (GFS/ECMWF/ICON/GEM ensembles via Open-Meteo).
    Each member's max is taken over the exact NWS climate day
    (midnight-midnight LOCAL STANDARD TIME), so frontal "midnight highs"
    are captured automatically. Kernel-smoothed, so skew survives.
  - DETERMINISTIC: HRRR, NBM, NWS hourly, GFS, ECMWF, ICON -> weighted
    normal, sigma grows with lead time and model disagreement.
  - For TODAY's markets: observed max so far (NWS obs) is a hard floor,
    and only the remaining hours are forecast.

Commands:
  python kalshi_wx.py scan       # run model, print/save trade signals
  python kalshi_wx.py settle     # pull official results, score past calls
  python kalshi_wx.py calibrate  # refit per-city bias + spread from results
  python kalshi_wx.py dashboard  # rebuild docs/index.html from the log
  python backtest.py             # replay history, fit per-city settings (run first!)

Requires: pip install requests numpy
Not financial advice. Paper trade first.
"""
import argparse
import csv
import json
import math
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone, date

import numpy as np
import requests

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
KALSHI_BASES = [
    os.environ.get("KALSHI_API", "https://external-api.kalshi.com/trade-api/v2"),
    "https://api.elections.kalshi.com/trade-api/v2",
]
# NWS requires a User-Agent with contact info. Put your email here.
UA = {"User-Agent": os.environ.get("NWS_UA", "kalshi-wx-model (you@example.com)")}

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "kalshi_wx.db")
CALIB_PATH = os.path.join(HERE, "calibration.json")
OUT_DIR = os.path.join(HERE, "runs")
DASH_PATH = os.path.join(HERE, "docs", "index.html")

# Settlement stations. ALWAYS confirm against the market's rules text -
# the script prints a warning if the rules don't mention the station.
# utc_std = local STANDARD time offset (NWS climate day ignores DST).
CITIES = {
    "KXHIGHNY":    dict(city="New York",      st="KNYC", lat=40.7789, lon=-73.9692,  utc_std=-5, rule_kw="Central Park"),
    "KXHIGHCHI":   dict(city="Chicago",       st="KMDW", lat=41.7860, lon=-87.7524,  utc_std=-6, rule_kw="Midway"),
    "KXHIGHMIA":   dict(city="Miami",         st="KMIA", lat=25.7881, lon=-80.3169,  utc_std=-5, rule_kw="Miami"),
    "KXHIGHAUS":   dict(city="Austin",        st="KAUS", lat=30.1831, lon=-97.6799,  utc_std=-6, rule_kw="Bergstrom"),
    "KXHIGHDEN":   dict(city="Denver",        st="KDEN", lat=39.8466, lon=-104.6562, utc_std=-7, rule_kw="Denver"),
    "KXHIGHLAX":   dict(city="Los Angeles",   st="KLAX", lat=33.9382, lon=-118.3866, utc_std=-8, rule_kw="Los Angeles"),
    "KXHIGHPHIL":  dict(city="Philadelphia",  st="KPHL", lat=39.8733, lon=-75.2268,  utc_std=-5, rule_kw="Philadelphia"),
    "KXHIGHTDC":   dict(city="Washington DC", st="KDCA", lat=38.8483, lon=-77.0341,  utc_std=-5, rule_kw="Reagan"),
    "KXHIGHTATL":  dict(city="Atlanta",       st="KATL", lat=33.6301, lon=-84.4418,  utc_std=-5, rule_kw="Atlanta"),
    "KXHIGHTBOS":  dict(city="Boston",        st="KBOS", lat=42.3606, lon=-71.0097,  utc_std=-5, rule_kw="Boston"),
    "KXHIGHTNOLA": dict(city="New Orleans",   st="KMSY", lat=29.9934, lon=-90.2580,  utc_std=-6, rule_kw="New Orleans"),
    "KXHIGHTSEA":  dict(city="Seattle",       st="KSEA", lat=47.4447, lon=-122.3144, utc_std=-8, rule_kw="Seattle"),
    "KXHIGHTLV":   dict(city="Las Vegas",     st="KLAS", lat=36.0719, lon=-115.1634, utc_std=-8, rule_kw="Las Vegas"),
    "KXHIGHTSFO":  dict(city="San Francisco", st="KSFO", lat=37.6197, lon=-122.3647, utc_std=-8, rule_kw="San Francisco"),
    "KXHIGHTSATX": dict(city="San Antonio",   st="KSAT", lat=29.5443, lon=-98.4839,  utc_std=-6, rule_kw="San Antonio"),
    "KXHIGHTHOU":  dict(city="Houston",       st="KHOU", lat=29.6375, lon=-95.2825,  utc_std=-6, rule_kw="Hobby"),
    "KXHIGHTEWR":  dict(city="Newark",        st="KEWR", lat=40.6825, lon=-74.1694,  utc_std=-5, rule_kw="Newark"),
    "KXHIGHTPHX":  dict(city="Phoenix",       st="KPHX", lat=33.4278, lon=-112.0037, utc_std=-7, rule_kw="Phoenix"),
    "KXHIGHTOKC":  dict(city="Oklahoma City", st="KOKC", lat=35.3889, lon=-97.6006,  utc_std=-6, rule_kw="Oklahoma"),
    "KXHIGHTMIN":  dict(city="Minneapolis",   st="KMSP", lat=44.8831, lon=-93.2289,  utc_std=-6, rule_kw="Minneapolis"),
    "KXHIGHTDAL":  dict(city="Dallas",        st="KDFW", lat=32.8998, lon=-97.0403,  utc_std=-6, rule_kw="Dallas"),
}

ENS_MODELS = ["gfs025", "ecmwf_ifs025", "icon_seamless", "gem_global"]
# Deterministic models and their weights. Bad names are skipped with a warning.
DET_MODELS = {"gfs_hrrr": 1.5, "ncep_nbm_conus": 1.5, "gfs_seamless": 1.0,
              "ecmwf_ifs025": 1.2, "icon_seamless": 0.8}
NWS_WEIGHT = 1.3

DEFAULTS = dict(
    bias=0.6,         # hourly data misses the between-hour peak -> models run ~0.5-1F cold
    spread=1.25,      # raw ensembles are underdispersive at a single station
    w_ens=0.55,       # log-odds blend weights (article used ~0.75 / 0.23)
    w_det=0.45,
)
LEAD_SIGMA = {0: 1.6, 1: 2.2, 2: 2.9, 3: 3.5}   # deterministic sigma (F) by lead day
FEE_RATE = 0.07  # taker fee ~ 0.07 * P * (1-P) per contract. Check kalshi.com/fee-schedule.


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def phi(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def get_json(url, params=None, headers=None, timeout=25):
    r = requests.get(url, params=params, headers=headers or {}, timeout=timeout)
    r.raise_for_status()
    return r.json()


def kalshi(path, params=None):
    last = None
    for base in KALSHI_BASES:
        try:
            return get_json(base + path, params=params)
        except Exception as e:  # try the fallback host
            last = e
    raise last


def fnum(x, default=None):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def load_calib():
    if os.path.exists(CALIB_PATH):
        with open(CALIB_PATH) as f:
            return json.load(f)
    return {}


def city_params(calib, series):
    p = dict(DEFAULTS)
    p.update(calib.get(series, {}))
    return p


def fee_per_contract(price):
    return FEE_RATE * price * (1.0 - price)


def parse_event_date(event_ticker):
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})$", event_ticker)
    if not m:
        return None
    return datetime.strptime(f"20{m.group(1)}{m.group(2)}{m.group(3)}", "%Y%b%d").date()


def local_std_now(utc_std):
    return datetime.now(timezone.utc) + timedelta(hours=utc_std)


def climate_window_utc(d, utc_std):
    """NWS climate day = 00:00-23:59 local STANDARD time, returned in UTC."""
    start = datetime(d.year, d.month, d.day, tzinfo=timezone.utc) - timedelta(hours=utc_std)
    return start, start + timedelta(hours=24)


def parse_bracket(m):
    """Return (lo, hi) inclusive integer bounds for the YES side."""
    sub = (m.get("yes_sub_title") or m.get("subtitle") or "").replace("\u00b0", "")
    r = re.search(r"(-?\d+)\s*(?:to|-)\s*(-?\d+)", sub)
    if r:
        return int(r.group(1)), int(r.group(2))
    r = re.search(r"(-?\d+)\s*or\s*(above|higher|more)", sub, re.I)
    if r:
        return int(r.group(1)), 999
    r = re.search(r"(-?\d+)\s*or\s*(below|lower|less)", sub, re.I)
    if r:
        return -999, int(r.group(1))
    st, fs, cs = m.get("strike_type"), fnum(m.get("floor_strike")), fnum(m.get("cap_strike"))
    if st == "between" and fs is not None and cs is not None:
        return math.ceil(fs), math.floor(cs)
    if st == "greater" and fs is not None:
        return math.floor(fs) + 1, 999
    if st == "greater_or_equal" and fs is not None:
        return math.ceil(fs), 999
    if st == "less" and cs is not None:
        return -999, math.ceil(cs) - 1
    if st == "less_or_equal" and cs is not None:
        return -999, math.floor(cs)
    return None


# --------------------------------------------------------------------------
# Data pulls
# --------------------------------------------------------------------------
def discover_series():
    """Find every KXHIGH* series Kalshi currently lists; warn on unmapped ones."""
    found = set()
    try:
        data = kalshi("/series", {"category": "Climate and Weather"})
        for s in data.get("series", []):
            t = s.get("ticker", "")
            if t.startswith("KXHIGH"):
                found.add(t)
    except Exception as e:
        print(f"[warn] series discovery failed ({e}); using built-in list")
    unmapped = sorted(found - set(CITIES))
    if unmapped:
        print(f"[info] Kalshi lists high-temp series not in CITIES (add them): {unmapped}")
    return [s for s in CITIES if not found or s in found]


def fetch_events(series):
    """Open markets for a series, grouped by event ticker."""
    data = kalshi("/markets", {"series_ticker": series, "status": "open", "limit": 200})
    events = {}
    for m in data.get("markets", []):
        events.setdefault(m["event_ticker"], []).append(m)
    return events


def fetch_ensemble(lat, lon):
    """Returns (times[datetime UTC], members[n_members x n_hours]) in F."""
    data = get_json("https://ensemble-api.open-meteo.com/v1/ensemble", {
        "latitude": lat, "longitude": lon, "hourly": "temperature_2m",
        "models": ",".join(ENS_MODELS), "temperature_unit": "fahrenheit",
        "timezone": "GMT", "forecast_days": 5, "past_days": 1,
    })
    h = data["hourly"]
    times = [datetime.fromisoformat(t).replace(tzinfo=timezone.utc) for t in h["time"]]
    rows = []
    for k, v in h.items():
        if k.startswith("temperature_2m"):
            arr = np.array([np.nan if x is None else x for x in v], dtype=float)
            if np.isfinite(arr).sum() > 24:
                rows.append(arr)
    return times, np.array(rows)


def fetch_det(lat, lon):
    """Deterministic model hourly series: {name: (times, temps)}."""
    out = {}
    for model in DET_MODELS:
        try:
            data = get_json("https://api.open-meteo.com/v1/forecast", {
                "latitude": lat, "longitude": lon, "hourly": "temperature_2m",
                "models": model, "temperature_unit": "fahrenheit",
                "timezone": "GMT", "forecast_days": 4, "past_days": 1,
            })
            h = data["hourly"]
            key = next(k for k in h if k.startswith("temperature_2m"))
            times = [datetime.fromisoformat(t).replace(tzinfo=timezone.utc) for t in h["time"]]
            out[model] = (times, np.array([np.nan if x is None else x for x in h[key]], float))
        except Exception as e:
            print(f"    [skip] {model}: {str(e)[:80]}")
    return out


def fetch_nws_hourly(lat, lon):
    try:
        pt = get_json(f"https://api.weather.gov/points/{lat:.4f},{lon:.4f}", headers=UA)
        fc = get_json(pt["properties"]["forecastHourly"], headers=UA)
        times, temps = [], []
        for p in fc["properties"]["periods"]:
            t = datetime.fromisoformat(p["startTime"]).astimezone(timezone.utc)
            v = p["temperature"]
            if p.get("temperatureUnit") == "C":
                v = v * 9 / 5 + 32
            times.append(t)
            temps.append(float(v))
        return times, np.array(temps)
    except Exception as e:
        print(f"    [skip] NWS hourly: {str(e)[:80]}")
        return None


def fetch_obs_max(station, start_utc):
    """Max observed temp (F) at the settlement station since start of climate day."""
    try:
        data = get_json(f"https://api.weather.gov/stations/{station}/observations",
                        {"start": start_utc.strftime("%Y-%m-%dT%H:%M:%SZ")}, headers=UA)
        vals = []
        for f in data.get("features", []):
            c = (f["properties"].get("temperature") or {}).get("value")
            if c is not None:
                vals.append(c * 9 / 5 + 32)
        return max(vals) if vals else None
    except Exception as e:
        print(f"    [skip] obs {station}: {str(e)[:80]}")
        return None


# --------------------------------------------------------------------------
# Model
# --------------------------------------------------------------------------
def window_max(times, temps, w0, w1):
    idx = [i for i, t in enumerate(times) if w0 <= t < w1]
    if not idx:
        return None
    seg = temps[..., idx]
    with np.errstate(all="ignore"):
        return np.nanmax(seg, axis=-1)


def build_distribution(series, ev_date, calib, cache):
    """Returns dict with integer grid, probabilities, and diagnostics."""
    c = CITIES[series]
    p = city_params(calib, series)
    utc = c["utc_std"]
    w0, w1 = climate_window_utc(ev_date, utc)
    now = datetime.now(timezone.utc)
    lead = (ev_date - local_std_now(utc).date()).days
    if lead < 0 or now >= w1:
        return None

    obs_max = None
    if lead == 0:  # today: floor at observed max, forecast only remaining hours
        obs_max = fetch_obs_max(c["st"], w0)
        w0 = max(w0, now.replace(minute=0, second=0, microsecond=0))
    frac_left = (w1 - w0).total_seconds() / 86400.0

    # ---- ensemble component
    times, members = cache["ens"]
    ens_max = window_max(times, members, w0, w1)
    ens_max = ens_max[np.isfinite(ens_max)] if ens_max is not None else np.array([])
    if ens_max.size:
        ens_max = ens_max + p["bias"]
        if obs_max is not None:
            ens_max = np.maximum(ens_max, obs_max)
        med = np.median(ens_max)
        ens_max = med + p["spread"] * (ens_max - med)

    # ---- deterministic component
    det_vals, det_w = [], []
    for name, (t, v) in cache["det"].items():
        if name == "gfs_hrrr" and lead > 1:
            continue
        mx = window_max(t, v, w0, w1)
        if mx is not None and np.isfinite(mx):
            det_vals.append(float(mx))
            det_w.append(DET_MODELS[name])
    if cache.get("nws"):
        mx = window_max(cache["nws"][0], cache["nws"][1], w0, w1)
        if mx is not None and np.isfinite(mx):
            det_vals.append(float(mx))
            det_w.append(NWS_WEIGHT)

    if not ens_max.size and not det_vals:
        return None

    lo = int(math.floor(min(list(ens_max) + det_vals) - 12))
    hi = int(math.ceil(max(list(ens_max) + det_vals) + 12))
    grid = np.arange(lo, hi + 1)

    logs, weights = [], []
    mu_ens = mu_det = None
    if ens_max.size:
        sd = float(np.std(ens_max))
        h = max(0.9, 1.06 * sd * ens_max.size ** -0.2)
        cdf_hi = np.array([[phi((k + 0.5 - x) / h) for x in ens_max] for k in grid])
        cdf_lo = np.array([[phi((k - 0.5 - x) / h) for x in ens_max] for k in grid])
        pe = (cdf_hi - cdf_lo).mean(axis=1)
        logs.append(np.log(np.clip(pe, 1e-6, 1)))
        weights.append(p["w_ens"])
        mu_ens = float(np.mean(ens_max))
    if det_vals:
        dv, dw = np.array(det_vals), np.array(det_w)
        mu_det = float(np.average(dv, weights=dw)) + p["bias"]
        if obs_max is not None:
            mu_det = max(mu_det, obs_max)
        base = LEAD_SIGMA.get(lead, 4.0) * (0.45 + 0.55 * frac_left if lead == 0 else 1.0)
        if p.get("sigma1"):  # backtest-fitted day-ahead sigma; scale other leads with it
            base *= p["sigma1"] / LEAD_SIGMA[1]
        var_models = float(np.average((dv - dv.mean()) ** 2, weights=dw)) if dv.size > 1 else 0.0
        sig = math.sqrt(base ** 2 + 0.5 * var_models) * p["spread"] / DEFAULTS["spread"]
        pd_ = np.array([phi((k + 0.5 - mu_det) / sig) - phi((k - 0.5 - mu_det) / sig) for k in grid])
        logs.append(np.log(np.clip(pd_, 1e-6, 1)))
        weights.append(p["w_det"])

    wsum = sum(weights)
    logp = sum(w / wsum * l for w, l in zip(weights, logs))
    prob = np.exp(logp - logp.max())
    if obs_max is not None:
        prob[grid < int(round(obs_max))] = 0.0
    prob /= prob.sum()
    prob = 0.985 * prob + 0.015 * (prob > 0) / max((prob > 0).sum(), 1)  # tail humility
    prob /= prob.sum()

    mu = float((grid * prob).sum())
    sd = float(math.sqrt(((grid - mu) ** 2 * prob).sum()))
    return dict(grid=grid, prob=prob, mu=mu, sd=sd, lead=lead, obs_max=obs_max,
                mu_ens=mu_ens, mu_det=mu_det, n_ens=int(ens_max.size), n_det=len(det_vals),
                bias=p["bias"], spread=p["spread"],
                agree=(mu_ens is None or mu_det is None or abs(mu_ens - mu_det) <= 3.0))


def bracket_prob(dist, lo, hi):
    g, pr = dist["grid"], dist["prob"]
    return float(pr[(g >= lo) & (g <= hi)].sum())


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------
def db():
    con = sqlite3.connect(DB_PATH)
    con.executescript("""
    CREATE TABLE IF NOT EXISTS preds(run_ts TEXT, series TEXT, event TEXT, ev_date TEXT,
        lead INT, mu REAL, sd REAL, mu_ens REAL, mu_det REAL, bias REAL, spread REAL,
        obs_max REAL, grid TEXT, prob TEXT);
    CREATE TABLE IF NOT EXISTS quotes(run_ts TEXT, event TEXT, market TEXT, label TEXT,
        lo INT, hi INT, yes_bid REAL, yes_ask REAL, p_model REAL);
    CREATE TABLE IF NOT EXISTS signals(run_ts TEXT, event TEXT, market TEXT, label TEXT,
        side TEXT, price REAL, p_win REAL, edge REAL, contracts INT, lo INT, hi INT);
    CREATE TABLE IF NOT EXISTS outcomes(event TEXT PRIMARY KEY, high REAL);
    """)
    return con


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------
def write_dashboard():
    try:
        import dashboard
        path = dashboard.build(DB_PATH, CALIB_PATH, DASH_PATH, CITIES)
        print(f"Dashboard: {path}")
    except Exception as e:
        print(f"[warn] dashboard not written: {e}")


def cmd_dashboard(a):
    write_dashboard()


def cmd_scan(a):
    calib = load_calib()
    con = db()
    run_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    os.makedirs(OUT_DIR, exist_ok=True)
    series_list = discover_series()
    if a.cities:
        want = [x.strip().lower() for x in a.cities.split(",")]
        series_list = [s for s in series_list
                       if CITIES[s]["city"].lower() in want or s.lower() in want]
    if a.only_edge_cities:
        proven = [s for s in series_list if calib.get(s, {}).get("bt_edge")]
        print(f"[info] trading only backtest-proven cities: "
              f"{[CITIES[s]['city'] for s in proven] or 'none (run backtest.py first)'}")

    board, signals = [], []
    for s in series_list:
        c = CITIES[s]
        try:
            events = fetch_events(s)
        except Exception as e:
            print(f"[{c['city']}] Kalshi fetch failed: {e}")
            continue
        if not events:
            continue
        print(f"[{c['city']}] {len(events)} open event(s); pulling forecasts...")
        cache = {"det": fetch_det(c["lat"], c["lon"]), "nws": fetch_nws_hourly(c["lat"], c["lon"])}
        try:
            cache["ens"] = fetch_ensemble(c["lat"], c["lon"])
        except Exception as e:
            print(f"    [skip] ensemble: {e}")
            cache["ens"] = ([], np.zeros((0, 0)))

        for ev, mkts in sorted(events.items()):
            d = parse_event_date(ev)
            if d is None:
                continue
            rules = " ".join((m.get("rules_primary", "") + " " + m.get("rules_secondary", "")) for m in mkts[:1])
            if c["rule_kw"].lower() not in rules.lower():
                print(f"    [CHECK STATION] {ev}: rules don't mention '{c['rule_kw']}'. Rules: {rules[:200]}")
            dist = build_distribution(s, d, calib, cache)
            if dist is None or dist["lead"] > a.max_lead:
                continue
            con.execute("INSERT INTO preds VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (run_ts, s, ev, d.isoformat(), dist["lead"], dist["mu"], dist["sd"],
                         dist["mu_ens"], dist["mu_det"], dist["bias"], dist["spread"],
                         dist["obs_max"], json.dumps(dist["grid"].tolist()),
                         json.dumps([round(x, 5) for x in dist["prob"]])))
            ev_signals = []
            for m in mkts:
                br = parse_bracket(m)
                if not br:
                    continue
                lo, hi = br
                pm = bracket_prob(dist, lo, hi)
                yb = fnum(m.get("yes_bid_dollars"), 0.0)
                ya = fnum(m.get("yes_ask_dollars"), 1.0)
                na = fnum(m.get("no_ask_dollars"), 1.0 - yb if yb else 1.0)
                ya_sz = fnum(m.get("yes_ask_size_fp"), 0.0)
                na_sz = fnum(m.get("yes_bid_size_fp"), 0.0)
                label = m.get("yes_sub_title", f"{lo}-{hi}")
                con.execute("INSERT INTO quotes VALUES (?,?,?,?,?,?,?,?,?)",
                            (run_ts, ev, m["ticker"], label, lo, hi, yb, ya, pm))
                row = dict(city=c["city"], date=d.isoformat(), lead=dist["lead"], bracket=label,
                           p_model=pm, yes_bid=yb, yes_ask=ya, mu=dist["mu"], sd=dist["sd"],
                           agree=dist["agree"], market=m["ticker"], event=ev, lo=lo, hi=hi)
                board.append(row)
                tradable = (not a.only_edge_cities) or calib.get(s, {}).get("bt_edge")
                for side, price, pwin, size in (("YES", ya, pm, ya_sz), ("NO", na, 1 - pm, na_sz)):
                    if not tradable:
                        continue
                    if not (a.min_price <= price <= a.max_price):
                        continue
                    edge = pwin - price - fee_per_contract(price)
                    if edge < a.min_edge:
                        continue
                    cost = price + fee_per_contract(price)
                    kelly = max(0.0, (pwin - cost) / (1 - cost))
                    stake = min(a.bankroll * a.kelly * kelly, a.bankroll * a.max_trade)
                    if not dist["agree"]:
                        stake *= 0.5  # ensemble and deterministic disagree -> half size
                    n = int(stake // cost)
                    if size:
                        n = min(n, int(size))
                    if n < 1:
                        continue
                    ev_signals.append(dict(row, side=side, price=price, p_win=pwin, edge=edge,
                                           contracts=n, cost=n * cost))
            # cap total risk per event (brackets in one event are correlated)
            tot = sum(x["cost"] for x in ev_signals)
            cap = a.bankroll * a.max_event
            if tot > cap:
                for x in ev_signals:
                    x["contracts"] = int(x["contracts"] * cap / tot)
                    x["cost"] = x["contracts"] * (x["price"] + fee_per_contract(x["price"]))
                ev_signals = [x for x in ev_signals if x["contracts"] >= 1]
            for x in ev_signals:
                con.execute("INSERT INTO signals VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (run_ts, x["event"], x["market"], x["bracket"], x["side"], x["price"],
                             x["p_win"], x["edge"], x["contracts"], x["lo"], x["hi"]))
            signals += ev_signals
            obs = f" obs_max={dist['obs_max']:.1f}" if dist["obs_max"] is not None else ""
            flag = "" if dist["agree"] else "  [MODELS DISAGREE]"
            print(f"    {ev}: mu={dist['mu']:.1f}F sd={dist['sd']:.1f} "
                  f"(ens {dist['mu_ens'] if dist['mu_ens'] is None else round(dist['mu_ens'],1)}, "
                  f"det {dist['mu_det'] if dist['mu_det'] is None else round(dist['mu_det'],1)}){obs}{flag}")
    con.commit()

    stamp = run_ts.replace(":", "").replace("-", "")[:13]
    with open(os.path.join(OUT_DIR, f"board_{stamp}.csv"), "w", newline="") as f:
        if board:
            w = csv.DictWriter(f, fieldnames=list(board[0].keys()))
            w.writeheader()
            w.writerows(board)
    signals.sort(key=lambda x: -x["edge"])
    with open(os.path.join(OUT_DIR, f"signals_{stamp}.csv"), "w", newline="") as f:
        if signals:
            w = csv.DictWriter(f, fieldnames=list(signals[0].keys()))
            w.writeheader()
            w.writerows(signals)

    print("\n" + "=" * 96)
    print(f"SIGNALS  (min edge {a.min_edge:.0%} after fees, bankroll ${a.bankroll:,.0f}, "
          f"{a.kelly:.2f} Kelly)")
    print("=" * 96)
    if not signals:
        print("No trades clear the bar. That's a normal, fine outcome.")
    print(f"{'City':<14}{'Date':<11}{'Bracket':<16}{'Side':<5}{'Price':>6}{'Model':>7}"
          f"{'Edge':>7}{'Qty':>6}{'Cost':>9}  Note")
    for x in signals[:40]:
        note = "" if x["agree"] else "models disagree"
        print(f"{x['city']:<14}{x['date']:<11}{x['bracket'][:15]:<16}{x['side']:<5}"
              f"{x['price']:>6.2f}{x['p_win']:>7.2f}{x['edge']:>+7.2f}{x['contracts']:>6}"
              f"{x['cost']:>9.2f}  {note}")
    print(f"\nSaved board + signals to {OUT_DIR}/  |  log: {DB_PATH}")
    write_dashboard()


def cmd_settle(a):
    con = db()
    pending = [r[0] for r in con.execute(
        "SELECT DISTINCT event FROM preds WHERE event NOT IN (SELECT event FROM outcomes)")]
    for ev in pending:
        try:
            mkts = kalshi("/markets", {"event_ticker": ev}).get("markets", [])
        except Exception as e:
            print(f"{ev}: fetch failed {e}")
            continue
        high = None
        for m in mkts:
            v = fnum(m.get("expiration_value"))
            if v is not None:
                high = v
                break
        if high is None:
            for m in mkts:
                if m.get("result") == "yes":
                    br = parse_bracket(m)
                    if br:
                        lo, hi = br
                        high = float(hi if lo == -999 else lo if hi == 999 else (lo + hi) / 2)
        if high is not None:
            con.execute("INSERT OR REPLACE INTO outcomes VALUES (?,?)", (ev, high))
            print(f"{ev}: official high {high:g}F")
    con.commit()

    # each (market, side) counted once, at the price when it was first flagged
    rows = con.execute("""SELECT s.side, s.price, s.contracts, s.lo, s.hi, o.high, s.edge
                          FROM signals s JOIN outcomes o ON s.event=o.event
                          WHERE s.run_ts = (SELECT MIN(run_ts) FROM signals s2
                                            WHERE s2.market=s.market AND s2.side=s.side)""").fetchall()
    if rows:
        pnl = n = wins = staked = 0.0
        for side, price, qty, lo, hi, high, edge in rows:
            hit = lo <= round(high) <= hi
            win = hit if side == "YES" else not hit
            cost = price + fee_per_contract(price)
            pnl += qty * ((1.0 if win else 0.0) - cost)
            staked += qty * cost
            wins += win
            n += 1
        print(f"\nSIGNAL RECORD: {int(n)} signals, win rate {wins / n:.0%}, "
              f"P&L ${pnl:,.2f} on ${staked:,.2f} staked (ROI {pnl / staked:+.1%})")

    # Brier: model vs market mid, every logged bracket with an outcome
    q = con.execute("""SELECT q.p_model, q.yes_bid, q.yes_ask, q.lo, q.hi, o.high
                       FROM quotes q JOIN outcomes o ON q.event=o.event""").fetchall()
    if q:
        bm = bk = 0.0
        for pm, yb, ya, lo, hi, high in q:
            y = 1.0 if lo <= round(high) <= hi else 0.0
            mid = (yb + ya) / 2 if 0 < ya < 1 else yb
            bm += (pm - y) ** 2
            bk += (mid - y) ** 2
        print(f"BRIER over {len(q)} bracket quotes: model {bm / len(q):.4f} vs market {bk / len(q):.4f} "
              f"(lower is better; you want model < market before risking real money)")
    write_dashboard()


def cmd_calibrate(a):
    con = db()
    rows = con.execute("""SELECT p.series, p.mu, p.sd, p.bias, p.spread, o.high, p.lead
                          FROM preds p JOIN outcomes o ON p.event=o.event""").fetchall()
    calib = load_calib()
    by = {}
    for s, mu, sd, bias, spread, high, lead in rows:
        by.setdefault(s, []).append((mu, sd, bias, spread, high))
    for s, xs in sorted(by.items()):
        n = len(xs)
        err = np.array([h - mu for mu, sd, b, sp, h in xs])
        z = np.array([(h - mu) / max(sd, 0.5) for mu, sd, b, sp, h in xs])
        used_bias = np.mean([b for _, _, b, _, _ in xs])
        used_spread = np.mean([sp for _, _, _, sp, _ in xs])
        shrink = n / (n + 15.0)  # don't overreact to a handful of days
        entry = calib.get(s, {})
        prior_bias = entry.get("bt_bias", DEFAULTS["bias"])  # backtest result is the prior
        new_bias = prior_bias + shrink * (used_bias + err.mean() - prior_bias)
        zs = float(np.clip(np.std(z), 0.6, 1.8)) if n > 3 else 1.0
        new_spread = DEFAULTS["spread"] + shrink * (used_spread * zs - DEFAULTS["spread"])
        entry.update(bias=round(float(new_bias), 3), spread=round(float(new_spread), 3), n=n)
        calib[s] = entry
        print(f"{CITIES.get(s, {}).get('city', s):<14} n={n:<4} mean err {err.mean():+.2f}F  "
              f"z-std {np.std(z):.2f}  -> bias {new_bias:+.2f}, spread {new_spread:.2f}")
    with open(CALIB_PATH, "w") as f:
        json.dump(calib, f, indent=2)
    print(f"Wrote {CALIB_PATH}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sc = sub.add_parser("scan")
    sc.add_argument("--cities", default="", help="comma list, e.g. 'Chicago,Denver,New York'")
    sc.add_argument("--bankroll", type=float, default=float(os.environ.get("BANKROLL") or 500))
    sc.add_argument("--kelly", type=float, default=0.25, help="Kelly fraction")
    sc.add_argument("--min-edge", type=float, default=0.08, help="prob points after fees")
    sc.add_argument("--max-trade", type=float, default=0.03, help="max fraction of bankroll per trade")
    sc.add_argument("--max-event", type=float, default=0.06, help="max fraction per city-day")
    sc.add_argument("--min-price", type=float, default=0.04)
    sc.add_argument("--max-price", type=float, default=0.92)
    sc.add_argument("--max-lead", type=int, default=1, help="0=today only, 1=today+tomorrow")
    sc.add_argument("--only-edge-cities", action="store_true",
                    help="only signal cities where backtest.py found an out-of-sample edge")
    sub.add_parser("settle")
    sub.add_parser("calibrate")
    sub.add_parser("dashboard")
    a = ap.parse_args()
    {"scan": cmd_scan, "settle": cmd_settle, "calibrate": cmd_calibrate,
     "dashboard": cmd_dashboard}[a.cmd](a)


if __name__ == "__main__":
    main()
