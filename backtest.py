#!/usr/bin/env python3
"""
backtest.py - replay past Kalshi daily-high markets against archived forecasts.

For every settled city-day in the lookback window it:
  1. Gets the official high (Kalshi's settlement value) and each bracket's result.
  2. Gets what HRRR / NBM / GFS / ECMWF / ICON forecast for that day, as the
     forecast stood ~1 day earlier (Open-Meteo Previous Runs archive).
  3. Gets each bracket's bid/ask at a fixed "decision time" the evening before
     (Kalshi hourly candlesticks).
Then per city it fits the warm/cold bias and forecast spread on the OLDER 70%
of days and scores the NEWEST 30% (out-of-sample) against the market:
accuracy (Brier) and simulated 1-contract trades at several edge thresholds.

Results go to calibration.json (the live model uses them automatically) and
backtest_report.csv. Everything downloaded is cached in bt_cache/, so reruns
are fast.

Usage:
  python backtest.py                  # all cities, 150 days
  python backtest.py --days 90 --cities "Chicago,Denver"
  python backtest.py --pd 2           # stricter: use 2-day-old forecasts

Limits (be honest with yourself about these):
  - The archive has deterministic models only, so this tests the deterministic
    half of the live model. The live ensemble usually helps, rarely hurts.
  - Fills assume you buy at the recorded ask with no slippage, 1 contract.
  - --pd 1 can leak a few hours of forecast info for late-evening hours. If
    a city's edge disappears with --pd 2, don't trust it.
"""
import argparse
import csv
import json
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone, date

import numpy as np
import requests

import kalshi_wx as K

PR_URL = "https://previous-runs-api.open-meteo.com/v1/forecast"
PR_MODELS = {"gfs_hrrr": 1.5, "ncep_nbm_conus": 1.5, "gfs_seamless": 1.0,
             "ecmwf_ifs025": 1.2, "icon_seamless": 0.8}
CACHE = os.path.join(K.HERE, "bt_cache")
THRESHOLDS = [0.05, 0.08, 0.12]
BIAS_GRID = np.arange(-3.0, 3.01, 0.25)
SIGMA_GRID = np.arange(0.8, 5.01, 0.1)


def cached(name, fn):
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, re.sub(r"[^A-Za-z0-9_.-]", "_", name) + ".json")
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    data = fn()
    with open(path, "w") as f:
        json.dump(data, f)
    return data


# --------------------------------------------------------------------------
# Kalshi history
# --------------------------------------------------------------------------
def settled_markets(series, since):
    out = {}
    for path, params in (("/markets", {"series_ticker": series, "status": "settled", "limit": 1000}),
                         ("/historical/markets", {"series_ticker": series, "limit": 1000})):
        cursor = ""
        for _ in range(60):
            p = dict(params)
            if cursor:
                p["cursor"] = cursor
            try:
                data = K.kalshi(path, p)
            except Exception as e:
                print(f"    [warn] {path}: {str(e)[:80]}")
                break
            ms = data.get("markets", [])
            for m in ms:
                out[m["ticker"]] = m
            cursor = data.get("cursor") or ""
            dates = [K.parse_event_date(m.get("event_ticker", "")) for m in ms]
            dates = [d for d in dates if d]
            if not cursor or not ms or (dates and max(dates) < since):
                break
            time.sleep(0.05)
    return list(out.values())


def snapshot_quote(series, ticker, snap_ts):
    """Last hourly yes_bid / yes_ask close at or before snap_ts."""
    params = {"start_ts": snap_ts - 6 * 3600, "end_ts": snap_ts, "period_interval": 60,
              "include_latest_before_start": "true"}

    def pull():
        for path in (f"/series/{series}/markets/{ticker}/candlesticks",
                     f"/historical/markets/{ticker}/candlesticks"):
            try:
                data = K.kalshi(path, params)
                if data.get("candlesticks"):
                    return data["candlesticks"]
            except Exception:
                pass
        return []

    candles = cached(f"c_{ticker}_{snap_ts}", pull)
    time.sleep(0.03)
    bid = ask = None
    for c in candles:
        b = K.fnum((c.get("yes_bid") or {}).get("close_dollars"))
        a = K.fnum((c.get("yes_ask") or {}).get("close_dollars"))
        if b is not None and a is not None:
            bid, ask = b, a
    return bid, ask


# --------------------------------------------------------------------------
# Archived forecasts
# --------------------------------------------------------------------------
def archived_forecasts(city, start, end, pd_):
    """{model: (times, temps)} as each model stood pd_ days before."""
    out = {}
    var = f"temperature_2m_previous_day{pd_}"
    for model in PR_MODELS:
        def pull():
            try:
                return K.get_json(PR_URL, {
                    "latitude": city["lat"], "longitude": city["lon"], "hourly": var,
                    "models": model, "temperature_unit": "fahrenheit", "timezone": "GMT",
                    "start_date": start.isoformat(), "end_date": end.isoformat()}, timeout=60)
            except Exception as e:
                return {"error": str(e)[:120]}
        data = cached(f"f_{city['st']}_{model}_{pd_}_{start}_{end}", pull)
        if "hourly" not in data:
            print(f"    [skip] {model}: {data.get('error', data.get('reason', 'no data'))[:80]}")
            continue
        h = data["hourly"]
        key = next((k for k in h if k.startswith("temperature_2m")), None)
        if not key:
            continue
        times = [datetime.fromisoformat(t).replace(tzinfo=timezone.utc) for t in h["time"]]
        out[model] = (times, np.array([np.nan if v is None else v for v in h[key]], float))
    return out


# --------------------------------------------------------------------------
# Model pieces (mirror the live deterministic component)
# --------------------------------------------------------------------------
def norm_cdf(x):
    return 0.5 * (1.0 + np.vectorize(math.erf)(x / math.sqrt(2.0)))


def interval_prob(mu, sig, lo, hi):
    lo_ = np.where(lo <= -999, -1e9, lo - 0.5)
    hi_ = np.where(hi >= 999, 1e9, hi + 0.5)
    p = norm_cdf((hi_ - mu) / sig) - norm_cdf((lo_ - mu) / sig)
    return np.clip(0.985 * p + 0.015 * 0.04, 1e-6, 1 - 1e-6)  # same tail humility as live


def fit(rows):
    """Grid-search bias and base sigma by max likelihood of the realized interval."""
    mu0 = np.array([r["mu0"] for r in rows])
    var = np.array([r["var"] for r in rows])
    lo = np.array([r["rlo"] for r in rows], float)
    hi = np.array([r["rhi"] for r in rows], float)
    best = (None, None, 1e18)
    for b in BIAS_GRID:
        for s in SIGMA_GRID:
            sig = np.sqrt(s ** 2 + 0.5 * var)
            nll = -np.log(interval_prob(mu0 + b, sig, lo, hi)).sum()
            if nll < best[2]:
                best = (float(b), float(s), float(nll))
    return best[0], best[1]


def score(rows, bias, s):
    """Brier vs market and simulated trades on rows that have quotes."""
    bm = bk = 0.0
    nq = 0
    trades = {t: [0, 0, 0.0, 0.0] for t in THRESHOLDS}  # n, wins, pnl, staked
    for r in rows:
        sig = math.sqrt(s ** 2 + 0.5 * r["var"])
        for q in r["quotes"]:
            p = float(interval_prob(np.array(r["mu0"] + bias), np.array(sig),
                                    np.array(q["lo"], float), np.array(q["hi"], float)))
            y = q["y"]
            mid = (q["bid"] + q["ask"]) / 2 if 0 < q["ask"] < 1 else q["bid"]
            bm += (p - y) ** 2
            bk += (mid - y) ** 2
            nq += 1
            for t in THRESHOLDS:
                for side, price, pw, win in (("YES", q["ask"], p, y == 1),
                                             ("NO", 1 - q["bid"], 1 - p, y == 0)):
                    if not (0.04 <= price <= 0.92):
                        continue
                    if pw - price - K.fee_per_contract(price) >= t:
                        cost = price + K.fee_per_contract(price)
                        tr = trades[t]
                        tr[0] += 1
                        tr[1] += win
                        tr[2] += (1.0 if win else 0.0) - cost
                        tr[3] += cost
    return dict(nq=nq, brier_model=bm / nq if nq else None, brier_mkt=bk / nq if nq else None,
                trades=trades)


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=150)
    ap.add_argument("--cities", default="")
    ap.add_argument("--pd", type=int, default=1, choices=[1, 2, 3], help="forecast age in days")
    ap.add_argument("--snap-hour-utc", type=int, default=2,
                    help="decision time on the event date in UTC (2 = 9 PM ET the night before)")
    ap.add_argument("--no-write", action="store_true", help="don't update calibration.json")
    a = ap.parse_args()

    today = datetime.now(timezone.utc).date()
    since = today - timedelta(days=a.days)
    series_list = list(K.CITIES)
    if a.cities:
        want = [x.strip().lower() for x in a.cities.split(",")]
        series_list = [s for s in series_list if K.CITIES[s]["city"].lower() in want or s.lower() in want]

    calib = K.load_calib()
    report = []
    for s in series_list:
        c = K.CITIES[s]
        print(f"[{c['city']}] pulling settled markets...")
        mkts = cached(f"m_{s}_{since}_{today}", lambda: settled_markets(s, since))
        events = {}
        for m in mkts:
            d = K.parse_event_date(m.get("event_ticker", ""))
            if d and since <= d < today and m.get("result") in ("yes", "no"):
                events.setdefault(m["event_ticker"], []).append(m)
        if len(events) < 15:
            print(f"    only {len(events)} settled days; skipping")
            continue
        fc = archived_forecasts(c, since - timedelta(days=1), today, a.pd)
        if not fc:
            print("    no archived forecasts; skipping")
            continue

        rows = []
        for ev, ms in sorted(events.items()):
            d = K.parse_event_date(ev)
            w0, w1 = K.climate_window_utc(d, c["utc_std"])
            vals, wts = [], []
            for model, (t, v) in fc.items():
                mx = K.window_max(t, v, w0, w1)
                if mx is not None and np.isfinite(mx):
                    vals.append(float(mx))
                    wts.append(PR_MODELS[model])
            if len(vals) < 2:
                continue
            vals, wts = np.array(vals), np.array(wts)
            mu0 = float(np.average(vals, weights=wts))
            var = float(np.average((vals - vals.mean()) ** 2, weights=wts))

            # realized high as an interval (exact if Kalshi reports the value)
            rlo = rhi = None
            for m in ms:
                v = K.fnum(m.get("expiration_value"))
                if v is not None and -60 < v < 140:
                    rlo = rhi = int(round(v))
                    break
            if rlo is None:
                for m in ms:
                    if m.get("result") == "yes":
                        br = K.parse_bracket(m)
                        if br:
                            rlo, rhi = br
            if rlo is None:
                continue

            snap = int((datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
                        + timedelta(hours=a.snap_hour_utc)).timestamp())
            quotes = []
            for m in ms:
                br = K.parse_bracket(m)
                if not br:
                    continue
                bid, ask = snapshot_quote(s, m["ticker"], snap)
                if bid is None or ask is None or ask <= 0:
                    continue
                quotes.append(dict(lo=br[0], hi=br[1], bid=bid, ask=ask,
                                   y=1 if m.get("result") == "yes" else 0))
            rows.append(dict(date=d, mu0=mu0, var=var, rlo=rlo, rhi=rhi, quotes=quotes))

        if len(rows) < 15:
            print(f"    only {len(rows)} usable days; skipping")
            continue
        rows.sort(key=lambda r: r["date"])
        cut = int(len(rows) * 0.7)
        train, test = rows[:cut], rows[cut:]
        b_tr, s_tr = fit(train)
        oos = score(test, b_tr, s_tr)
        b_all, s_all = fit(rows)  # final settings use all days

        t8 = oos["trades"][0.08]
        roi8 = t8[2] / t8[3] if t8[3] else None
        mae = float(np.mean([abs((r["rlo"] + r["rhi"]) / 2 - (r["mu0"] + b_tr))
                             for r in test if r["rlo"] == r["rhi"]] or [float("nan")]))
        edge = bool(oos["brier_model"] is not None and oos["brier_model"] < oos["brier_mkt"]
                    and roi8 is not None and roi8 > 0 and t8[0] >= 10)
        line = dict(city=c["city"], series=s, days=len(rows), test_days=len(test),
                    bias=round(b_all, 2), sigma1=round(s_all, 2), oos_mae=round(mae, 2),
                    brier_model=oos["brier_model"], brier_mkt=oos["brier_mkt"], edge=edge)
        for t in THRESHOLDS:
            n, w, pnl, st = oos["trades"][t]
            line[f"trades_{int(t * 100)}"] = n
            line[f"win_{int(t * 100)}"] = round(w / n, 3) if n else None
            line[f"roi_{int(t * 100)}"] = round(pnl / st, 3) if st else None
        report.append(line)
        bm = f"{oos['brier_model']:.4f}" if oos["brier_model"] is not None else "n/a"
        bk = f"{oos['brier_mkt']:.4f}" if oos["brier_mkt"] is not None else "n/a"
        print(f"    {len(rows)} days | bias {b_all:+.2f}F sigma {s_all:.1f}F | OOS MAE {mae:.2f}F | "
              f"Brier model {bm} vs market {bk} | @8pts: {t8[0]} trades, "
              f"ROI {roi8:+.1%}" if roi8 is not None else f"    {len(rows)} days | no OOS trades")

        entry = calib.get(s, {})
        entry.update(bias=round(b_all, 3), bt_bias=round(b_all, 3), sigma1=round(s_all, 3),
                     bt_n=len(rows), bt_brier_model=oos["brier_model"], bt_brier_mkt=oos["brier_mkt"],
                     bt_trades=t8[0], bt_roi=roi8, bt_edge=edge, bt_pd=a.pd,
                     bt_run=today.isoformat())
        calib[s] = entry

    if not report:
        print("No city had enough data. Try a longer --days, or check your connection.")
        return
    path = os.path.join(K.HERE, "backtest_report.csv")
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(report[0].keys()))
        w.writeheader()
        w.writerows(report)

    print("\n" + "=" * 92)
    print(f"OUT-OF-SAMPLE RESULTS (newest 30% of days, forecasts {a.pd} day old, "
          f"decision at {a.snap_hour_utc:02d}:00 UTC)")
    print("=" * 92)
    print(f"{'City':<15}{'Days':>5}{'Bias':>7}{'Sigma':>7}{'Brier mdl':>11}{'Brier mkt':>11}"
          f"{'Trades@8':>10}{'Win':>6}{'ROI':>8}  Edge?")
    tot = [0, 0, 0.0, 0.0]
    for r in sorted(report, key=lambda r: -(r["roi_8"] if r["roi_8"] is not None else -9)):
        bm = f"{r['brier_model']:.4f}" if r["brier_model"] is not None else "n/a"
        bk = f"{r['brier_mkt']:.4f}" if r["brier_mkt"] is not None else "n/a"
        print(f"{r['city']:<15}{r['days']:>5}{r['bias']:>+7.1f}{r['sigma1']:>7.1f}{bm:>11}{bk:>11}"
              f"{r['trades_8']:>10}{(r['win_8'] or 0):>6.0%}"
              f"{(r['roi_8'] if r['roi_8'] is not None else 0):>+8.1%}  {'YES' if r['edge'] else 'no'}")
    edge_cities = [r["city"] for r in report if r["edge"]]
    print(f"\nCities with an out-of-sample edge: {', '.join(edge_cities) or 'none'}")
    print(f"Saved {path}")
    if not a.no_write:
        with open(K.CALIB_PATH, "w") as f:
            json.dump(calib, f, indent=2)
        print(f"Updated {K.CALIB_PATH} (live scans now use these settings)")


if __name__ == "__main__":
    main()
