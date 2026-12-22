# Weather desk: Kalshi daily-high model

Files:
- `kalshi_wx.py` is the live model. Commands: `scan`, `settle`, `calibrate`, `dashboard`.
- `backtest.py` replays past markets and fits per-city settings.
- `dashboard.py` builds `docs/index.html`.
- `.github/workflows/weather.yml` runs everything in the cloud on a schedule.

## Cloud setup (one time, about 20 minutes)

1. **GitHub account.** Get the free Student Developer Pack (education.github.com/pack). It includes GitHub Pro, which lets you host the page from a private repo. Without Pro, the repo must be public.
2. **New repository.** github.com/new, name it `weather-desk`. Private if you have Pro, public otherwise. Leave "Add a README" unchecked.
3. **Upload the code.** In the repo, use Add file > Upload files. Drag in `kalshi_wx.py`, `backtest.py`, `dashboard.py` and `README.md`, then click Commit changes.
4. **Add the hidden files.** Add file > Create new file. Name it `.github/workflows/weather.yml`, paste the workflow file's contents, and commit. Repeat for `.gitignore`.
5. **Workflow permissions.** Settings > Actions > General > Workflow permissions. Pick "Read and write permissions" and save.
6. **Pages.** Settings > Pages > Build and deployment > Source: GitHub Actions.
7. **Variables.** Settings > Secrets and variables > Actions > Variables tab > New repository variable:
   - `NWS_UA` = `weather-desk (your@email.com)` (required)
   - `BANKROLL` = `500`
   - `BACKTEST_FLAGS` = `--days 60 --cities "Chicago,Denver,New York"` (for a quick first test)
8. **First backtest.** Actions tab > weather-model > Run workflow. Type `backtest` and run it. Watch the log. When it's green, your page is live at `https://YOUR-USERNAME.github.io/weather-desk/`.
9. **Full backtest.** Delete the `BACKTEST_FLAGS` variable (the default is all cities, 150 days) and run `backtest` again. Allow about 1–2 hours.
10. **First scan.** Run the workflow with `scan`. From then on it runs by itself.
11. **Phone.** Open the page in Safari, then Share > Add to Home Screen.

## What runs when (ET, winter)
| Time | Task |
|---|---|
| 6:30 AM, 12 PM, 4 PM, 9 PM | scan, then refresh the page |
| 9 AM | settle yesterday's results; recalibrate on Sundays |

## Trading rules
1. After the full backtest, set the variable `SCAN_FLAGS` = `--only-edge-cities`. Signals then only appear for cities that beat the market out-of-sample.
2. Paper trade those signals for 2–3 weeks. Watch the Track record section.
3. Go live, small, only when live Brier beats the market too. Recheck with `BACKTEST_FLAGS` = `--pd 2`; if a city's edge vanishes, drop it.
4. If a scan log shows `[CHECK STATION]`, read that market's rules before trading it.

## Running locally instead
```
pip install requests numpy
export NWS_UA="weather-desk (you@email.com)"
python backtest.py --days 150
python kalshi_wx.py scan --only-edge-cities
open docs/index.html
```
