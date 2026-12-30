# Bitcoin Power Law Quantile Chart

Interactive visualization of Bitcoin's long-term power law trend using Giovanni Santostasi's empirical model, powered by proper quantile regression on daily price data.

## What This Is

- **Core model**: Quantile regression (`QuantReg`, Q50 central trend) fit on log-log daily Bitcoin closes (`log10(price) ~ log10(days_since_2009-01-03)`).
- **Data source**: `btc_daily.csv` (daily closes back to `2010-07-18`, kept fresh via script).
- **Bands**: Asymmetric residual bands around the central (Q50) fit for stability. Downside bands (Q1 floor, Q10, Q25) stay parallel to Q50; upside bands (Q75, Q90, Q99) follow a smooth asymptotic exponential decay `S_+(t) = S_min + (1 - S_min) * exp(-λ * (t - t0)/365.25)` fitted on uncensored rolling 4-year cycle-window Q90 residuals across both history and projections (no kink at today).
- **Features**: Verdict block with position rail, time-range buttons (1y / 3y / 5y / All), toggleable Q25–Q75 and Q10–Q90 bands with shaded corridors, **Q1 floor line** (undecayed 1st-percentile floor, with its own history card), line-end labels with projected values, main chart fullscreen + PNG download/copy, today marker with projection shading and price callout, hover crosshair, quantile rank in tooltips, dynamic log-scale Y-axis with readable price ticks, 10-year year-end projections table, days at or below today's level (all-time and since 2013), **At a glance** figures (ATH, YTD and 90-day returns, 200-day MA, RSI, halving cycle), Bitcoin CAGR table, rolling asset-class correlations, **Fit over time** card (expanding-window OLS β + R²), falsifiability checks, Monte Carlo futures.

The old single-file `index.html` (root) is the legacy prototype. The current production experience lives in `frontend/` + `backend/`.

## How the Q50 Power Law Trend and Year-End Projections Are Calculated

The central trend (the "Q50" or median line you see in the chart and the middle column of the year-end table) is a power law of the form:

    log10(price) = a + b * log10(days)

where `days` = integer days since the Bitcoin genesis block (2009-01-03). The constants `a` (intercept) and `b` (slope) are obtained by fitting a quantile regression (QuantReg) at q=0.5 on the full historical daily closes in `btc_daily.csv`. The same functional form is used for the other quantiles during fitting, but projections normally use the **parallel residual band** method (see below).

### Q50 at any day (including future year-ends)
For the central line the predicted price on any day `d` (past or future) is simply:

    P50(d) = 10 ** (a50 + b50 * log10(d))

There is **no time-based decay applied to Q50**. The line you see stretching into 2030–2035 (and the numbers in the "Central (Q50)" column of the year-end projections table) are the direct extrapolation of the fitted central power law.

### Asymmetric residual bands + smooth upside decay (what `parallel=true` does)
The UI and the year-end table request curves with `parallel=true` (the strongly recommended mode). In this mode:

1. The backend fits the central Q50 as above.
2. It computes the historical log-residuals of every data point around that central fit: `residual = log10(actual) - (a50 + b50*log10(days))`.
3. It fits an uncensored upside decay rate `λ` by regressing `ln(Q90)` of raw residuals inside rolling 4-year cycle windows against time, then defines the smooth asymptotic scale:
       S_+(d) = S_min + (1 - S_min) * exp(-λ * max(0, d - t0) / 365.25)   (S_min = 0.10)
4. Positive residuals are standardized as `z = residual / S_+(d)` while negative residuals stay unscaled (`z = residual`). For any requested quantile `q`, `base_offset[q] = quantile(z, q)`.
5. For any day `d` (past or future):
   - `central_log = a50 + b50 * log10(d)`
   - For `q == 0.5`, `q == 0.01` (Q1 floor), or `base_offset[q] <= 0`: `offset = base_offset[q]` (parallel, never decayed).
   - For `base_offset[q] > 0` (upside bands Q75 / Q90 / Q99): `offset = base_offset[q] * S_+(d)`.
   - `price = 10 ** (central_log + offset)`.

This produces stable, non-crossing bands with no kink at today: downside support stays parallel to Q50 while upside bubble corridors compress smoothly across history and future projections.

### How the year-end projections table is populated
- `getNextTenYearEnds(latestDays)` (frontend) calculates the exact day counts for the next 10 calendar Dec-31 dates (starting from the current data year, or the next year if it is late December).
- The table computes each price in the browser for the exact year-end day, from the coefficients and residual offsets in `/parameters` (`computeParallelPriceAtDay()` in `frontend/src/utils.ts`, the same formula as above).
- Only if a requested quantile is missing from `/parameters` does it fall back to `/curves?...&step=1&parallel=true` and pick the closest point.
- Which columns appear (Q10/Q25/Q50/Q75/Q90) is determined dynamically by the band toggles on the main chart, so the table always matches what you are looking at.

You can inspect the live fitted coefficients and decay settings at the `/parameters` endpoint (or via the health + curves responses). The sense checker (`backend/sense_check.py`) and the test suite enforce that Q50 stays between the bands and that decay is applied only to future non-central points.

### Q1 floor line
The **Q1 floor** is a power-law floor line: the Q50 trend shifted down by the 1st percentile of historical log-residuals (`FLOOR_QUANTILE = 0.01` in `backend/quantile_model.py`). It uses the same parallel-offset method as the other bands, with one deliberate difference:

- **It is never decayed.** Downside bands (Q1, Q10, Q25) keep a constant log-distance below Q50 across past and future, while upside bands (Q75, Q90, Q99) compress via `S_+(t)`. Applying decay to the floor would pull it up toward trend over time, which is a much stronger claim than "where lows have been".
- It is requested like any other curve (`/curves?...&quantiles=0.01&parallel=true`) and drawn on the main chart with a hatched zone beneath it (toggle: **Show Q1 floor**, on by default). It also appears as the first column of the year-end table.
- `GET /current` returns `floor_q1` and `floor_gap_pct` for today; `GET /floor` returns the floor card's statistics: closes below the floor (all history and since 2013), the deepest close under it, the closest approach in each era, and the price ÷ floor series.

**Caveat:** the floor is fitted in-sample, so about 1% of all closes sit below it by construction (`GET /floor` lists them by year in `all_history.closes_below_by_year`). It describes where lows have been; it is not a guarantee.

### Verdict block
The top of the page answers "where is Bitcoin today?" before any chart: a one-sentence verdict (quantile rank and share of days cheaper/richer), four figures (price, Q50 trend, Q1 floor, time this cheap) and a **position rail** that places today's close on a log-price scale from the floor to Q99. When the close is under the floor, the headline says how far below instead of naming a quantile. Values come from `GET /current`, and the rail levels are computed from `GET /parameters`; rendering lives in `frontend/src/verdict.ts`.

### Conditional Forward Returns by Quantile Regime
> **Note:** this card was removed from the dashboard in the 2026-11 design pass, along with the scenario explorer, the Mayer Multiple history chart and the gold market-cap card. The `GET /conditional-returns` endpoint described here is still served by the backend.

The **Conditional Forward Returns** card answers: "When BTC was historically in each power-law regime (cheap / fair / rich vs the Q50 trend), what did it typically return over the next 3m / 6m / 1y / 2y?"

1. For every trading day in history, compute its **empirical quantile rank** against the full historical distribution of log-residuals around the central Q50 fit (same CDF method as chart tooltips and `/current`).
2. Bucket days into quartile regimes: Q0–Q25, Q25–Q50, Q50–Q75, Q75–Q100.
3. For each bucket and horizon `H`, measure realized simple returns: `P(t+H) / P(t) - 1` (forward price lookup allows ±7 trading days).
4. Aggregate per cell: median return, P25–P75 range, hit rate (% positive), and episode count.

Today's regime row is highlighted. This is **empirical behavior** (percent returns), not a structural price projection.

Backend: `QuantilePowerLawModel.get_conditional_forward_returns()` exposed at `GET /conditional-returns`.

### Time Spent Below Quantile
The **Time Spent Below Quantile** card answers: "How unusual is today's position versus the power-law model, and how often has Bitcoin been this cheap (or cheaper) relative to the trend?"

1. Take today's actual close and compute its **empirical quantile rank** against the full historical distribution of log-residuals around the central Q50 fit.
2. For every trading day since the start of the price history, compute that day's rank the same way.
3. Count the share of those days whose rank is **at or below** today's rank.

Example: if Bitcoin is currently at the 42nd percentile (Q42), and 38% of days were also at or below Q42, the card shows **Time Below: 38%**. The remaining 62% of days traded richer versus the model than today.

Position + time-below stats are returned by `GET /current` and rendered in the frontend with large readouts plus a plain-English explanation.

### Bitcoin Stats at a Glance
The **At a glance** card is a short snapshot of common BTC market metrics, all from daily closes:

| Figure | Notes |
|--------|-------|
| All-time high | Highest daily close, % below it, date |
| YTD | Simple return since the start of the year |
| 90-day | Simple return |
| 200-day MA | 200-day SMA and the price's distance from it |
| RSI (14) | Simple 14-period RSI on closes |
| Halving cycle | Days since the last halving; countdown to the estimated next |

Price-only metrics are computed client-side in `computeBitcoinGlancePriceStats()` (`frontend/src/utils.ts`) with Vitest coverage. The card fetches full history from ~2011 so ATH is accurate.

### The Strengthening Power Law
The **Strengthening Power Law** card (bottom of the dashboard) shows how the log-log power-law fit improves as more Bitcoin history accumulates — the same narrative many analysts present on social media.

1. At each refit, the backend precomputes an **expanding-window OLS series** on `log10(price) ~ log10(days_since_genesis)`: for every month from day 365 through the latest close, refit using *all data up to that date*.
2. Each sample stores `{x: days, date, beta, ols_r2, n}`.
3. The frontend renders two stacked charts:
   - **Top**: scale coefficient β (OLS slope), line segments colored by R² quality
   - **Bottom**: OLS R² over time
4. Headline stats show today's OLS β/R² (from the last expanding-window point), full-sample Pearson correlation, and data-point count.

**Important distinction**: the main chart's central trend uses **Q50 quantile regression** (robust median fit). This card uses **OLS** on the same log-log transform for comparability with common analyst charts and R² citations. The series is cached at fit/refit time (~90ms once per data update), not recomputed per page view.

Backend: `QuantilePowerLawModel._compute_expanding_window_series()` cached in `fit()`, exposed via `GET /stats` → `stability.expanding_window`. Frontend: `loadFitStrengthCard()` in `cards.ts`.

## Alignment with Giovanni Santostasi's Power Law Model

This project is explicitly built on the empirical power-law framework popularized by Giovanni Santostasi (log price vs. log time since the 2009 genesis block). The functional form used here is identical to the classic Santostasi-style regression:

    Price ≈ 10^a * days^b     (or equivalently log10(Price) = a + b * log10(days))

Early public presentations and implementations that trace directly to Santostasi commonly cite a slope `b` in the ~5.7–5.9 range and a large negative intercept on the order of -17 (i.e. a prefactor near 10^{-17}). The legacy single-file prototype in this repo used the explicit approximation `P ≈ 10^{-17} × days^{5.82}` and attributed it to Santostasi's empirical fit.

The current backend does not hard-code those numbers. On every refit it performs a fresh quantile regression on the live `btc_daily.csv`. As of data through mid-2026 the fitted central Q50 coefficients are approximately a ≈ -17.28, b ≈ 5.88 — extremely close to the historical 5.82 / 10^{-17} values used in the earlier demo. The Q50 year-end projections are therefore the data-driven continuation of the same power-law family Santostasi introduced.

Differences from some classic corridor charts:
- We use quantile regression (median-focused, robust) rather than ordinary least squares.
- Bands use empirical standardized residual quantiles around Q50: downside bands (Q1/Q10/Q25) stay parallel while upside bands (Q75/Q90/Q99) follow a data-driven smooth asymptotic exponential compression `S_+(t)` fitted on rolling 4-year cycle-window Q90 residuals (no fixed-level truncation bias and no kink at today).
- Slope uncertainty is quantified with a 180-day heteroskedastic moving-block bootstrap (300 replicates) and propagated into the Monte Carlo futures engine by default, alongside a start-date sensitivity table and walk-forward out-of-sample falsifiability checks (`F6`/`F7`).

In short: the **central Q50 trend line and its year-end projections are a faithful, continuously re-fitted realization of the Santostasi power-law model**. The surrounding machinery (residual bands + decay) is a pragmatic, stable, and transparent engineering layer on top that makes long-term visualizations match how the community commonly presents maturing power-law corridors.

For the original spirit and derivations, see Santostasi's writings and the many public "Bitcoin Power Law" charts and TradingView scripts that cite his work (typical slopes 5.7–5.9, genesis-timed log-log regression). The sense checks and tests in this repo exist to keep the implementation honest to the core invariants of that model.

## Architecture

- **Backend** (`backend/`): FastAPI + statsmodels.QuantReg. Fits the model and serves its parameters, the price history and the statistics.
- **Frontend** (`frontend/`): Vite + TypeScript + Chart.js. Draws the page, and computes the curves, year-end prices, glance figures and Monte Carlo paths in the browser from the fitted parameters.
- **Data**: Single source of truth is `btc_daily.csv`. The update script merges in new daily closes from CoinGecko.

## Quick Start (Local Development)

### 1. Backend

From the project root (`simplepowerlaw/`):

```bash
# One-time setup (create venv and install deps)
python -m venv .venv
source .venv/bin/activate          # macOS/Linux
# .venv\Scripts\activate           # Windows

pip install -r backend/requirements.txt
```

Run the backend (recommended way):

```bash
python backend/run.py
```

This starts the API on **http://localhost:8000** with auto-reload.

**Alternative** (if you prefer uvicorn directly):

```bash
PYTHONPATH=. uvicorn backend.main:app --reload --port 8000
```

### 2. Frontend

In a **separate terminal**:

```bash
cd frontend
npm install          # first time only (or after package.json changes)
npm run dev
```

Open **http://localhost:5173**

The Vite dev server automatically proxies `/api/*` → `http://localhost:8000/*`, so the frontend can call the backend with clean relative URLs during development.

## Restarting the Backend

- **Normal restart**: Press `Ctrl+C` in the backend terminal, then run `python backend/run.py` again.
- **After code changes**: Usually unnecessary — the `--reload` flag in `run.py` picks up most Python file changes automatically.
- **After updating price data**: Run the unified updater (`update_data.py`). It refreshes Bitcoin + asset CSVs, reloads correlations, and runs the sense checker when new Bitcoin rows are appended. In most cases:

  ```bash
  python scripts/update_data.py
  ```

  Then refresh the frontend. To reload the CSV by hand, for example after editing it, trigger a refit:

  ```bash
  curl -X POST http://localhost:8000/refit
  ```

## Updating the Price Data

```bash
python scripts/update_data.py
```

The updater:
1. Fetches recent Bitcoin daily closes from CoinGecko (default: last 180 days) and merges only new dates into `btc_daily.csv`, in date order
2. Fetches ETF proxies for stocks/gold/bonds/property from Yahoo Finance and rebuilds `assets_daily.csv` aligned to BTC dates
3. Triggers backend `/refit` when new Bitcoin rows were added or the running backend serves an older close than the CSV, and always attempts `/correlations/reload` (unless disabled)
4. Runs the model **sense checker** after a successful refit (unless disabled)

Network errors, rate limits and server errors are retried. Bitcoin and the ETFs are updated independently: an ETF failure is reported as a warning, and only a Bitcoin failure makes the script exit with code 1.

If the backend requires an admin key, set the same `ADMIN_API_KEY` for this script; it sends it as `X-API-Key`.

Optional flags:
- Use a free CoinGecko API key for more reliability:
  ```bash
  COINGECKO_API_KEY=your_demo_key python scripts/update_data.py
  ```
- Override lookback windows:
  ```bash
  python scripts/update_data.py --btc-days 90 --asset-days 3650
  ```
- Skip automatic backend refresh:
  ```bash
  python scripts/update_data.py --no-refit
  ```
- Skip the automatic model sense checker:
  ```bash
  python scripts/update_data.py --no-sense-check
  ```
- Point to a non-default backend (a remote one also needs `ADMIN_API_KEY`):
  ```bash
  BACKEND_URL=http://your-server:8000 python scripts/update_data.py
  ```

This is the recommended and safest way to update data.

Example success output:

```
Data update complete. Model refitted with data through 2026-06-02.

Running model sense checker for safety...
✅ All sense checks PASSED

The frontend will automatically pick up the new latest date on the next page load.
```

## Production Deployment

Production is the `frontend/` build plus the `backend/` API, with `/api/*` forwarded to the backend without the `/api` prefix:

- **Server with Caddy**: Caddy serves `frontend/dist` and proxies `/api/*` to uvicorn on localhost. The server runs `scripts/update_data.py` daily with `BACKEND_URL` pointing at localhost, so it keeps its own copies of the two CSV files.
- **Vercel + Render**: Vercel builds `frontend/` and rewrites `/api/*` (`frontend/vercel.json`); Render runs the backend (`render.yaml`).

Build the frontend with:

```bash
cd frontend
npm ci
npm run build     # writes frontend/dist
```

**Admin endpoints** (`POST /refit`, `POST /correlations/reload`): without `ADMIN_API_KEY`, they only accept direct local calls; requests that came through a proxy get 403. With `ADMIN_API_KEY` set, every caller must send it, so set it for the backend and the updater together. This relies on the proxy adding `X-Forwarded-*` headers, as Caddy does by default. See [backend/README.md](backend/README.md) for all settings.

The root `index.html`, `assets/` and `favicon.svg` are an older static build kept for reference. They are not the production site. The legacy single-file version is archived in `archive/old-single-file/`.

## Key API Endpoints (Backend)

- `GET /curves?start_days=...&end_days=...&parallel=true` — Main endpoint. Returns requested quantile curves (typically Q50; Q25/Q75 and Q10/Q90 when band toggles are on).
- `GET /historical?start_days=...&end_days=...` — Actual daily close prices (for the blue line).
- `POST /refit` — Reload CSV and refit all quantile models (use after data updates).
- `GET /parameters` — Fitted coefficients + current residual quantiles + decay settings.
- `GET /conditional-returns` — Empirical forward returns grouped by power-law quantile regime bucket (+3m / +6m / +1y / +2y by default).
- `GET /current` — Latest actual price + empirical quantile rank (0-1) vs historical residuals around Q50, plus `time_below_quantile` for the Time Spent Below Quantile card. Pass `include_analogs=true` for optional k-nearest historical multipliers (not used by the UI).
- `GET /stats` — Fit diagnostics: OLS R², Pearson correlation, β with 95% CI, windowed/rolling β stability, and cached `stability.expanding_window` series for the Strengthening Power Law card.
- `GET /correlations` — Rolling log-return correlations between Bitcoin and major asset classes (SPY, GLD, AGG, VNQ).
- `GET /health` — Simple health check + `data_end_date`. Used by the frontend to keep time ranges and freshness display up to date automatically.

Full interactive docs: http://localhost:8000/docs (when backend is running).

## Running Tests & Sense Checks

This project has a strong emphasis on safety around the statistical model and data pipeline.

### Recommended Workflow After Updating Data

Just run the updater:

```bash
python scripts/update_data.py
```

It will automatically:
1. Append new Bitcoin price data and refresh asset-class ETF data
2. Trigger a backend model refit (when the backend is behind the CSV) and correlation reload
3. Run the **sense checker** (after a successful refit)

This is the safest and simplest way to keep everything healthy.

### Sense Checker (`backend/sense_check.py`)

The most important safety tool in the project.

```bash
python -m backend.sense_check
```

It validates critical model invariants:
- No quantile crossing (Q10 < Q25 < Q50 < Q75 < Q90)
- Central line sits correctly between bands
- Time-based decay is only applied to future projections
- Prices remain positive and within reasonable bounds

It exits with code `0` on success and `1` on failure (useful for CI or scripting).

### Running All Tests

**Easiest way** (from project root):

```bash
./run-tests.sh
```

Useful options:
- `./run-tests.sh --backend-only`
- `./run-tests.sh --frontend-only`

### Backend Tests (pytest)

```bash
cd backend
pip install -r requirements-dev.txt
pytest tests/ -q
```

Includes:
- Core model tests (`test_quantile_model.py`)
- API smoke/contract tests (`test_api_smoke.py`)

### Frontend Tests (Vitest)

```bash
cd frontend
npm install
npm run test:run      # Run once
npm test              # Watch mode
```

Tests pure utility functions (tick generation, price formatting, chart Y-axis limits, point quantile rank, nearest-point lookup, CAGR calculation, historical price lookup for periods, Mayer Multiple helpers, time-below-quantile explanation text, conditional-return formatters, bitcoin glance stats — ATH, RSI, realized vol, halving cycle, YTD/lookback returns, fit-strength R² bucket/segment helpers, etc.) that were extracted into `src/utils.ts` for testability.

### API Smoke Tests (standalone)

If you want to run just the API tests against a running backend:

```bash
cd backend
pip install -r requirements-dev.txt
python run.py          # in one terminal

# in another terminal
pytest tests/test_api_smoke.py -q
```

## Project Structure

```
simplepowerlaw/
├── btc_daily.csv                 # Source of truth (daily closes)
├── backend/
│   ├── main.py                   # FastAPI app
│   ├── quantile_model.py         # Core model (fitting, curves, decay)
│   ├── sense_check.py            # Model safety/invariant checker
│   ├── tests/                    # Pytest model + API smoke tests
│   ├── run.py                    # Recommended backend launcher
│   └── requirements.txt
├── frontend/
│   ├── src/
│   │   ├── main.ts               # App entry (init, controls)
│   │   ├── state.ts              # Shared mutable UI state
│   │   ├── api.ts                # Backend fetch helpers
│   │   ├── ui.ts                 # Loading overlays, toggles
│   │   ├── mainChart.ts          # Main power-law chart
│   │   ├── cards.ts              # Analysis cards (floor, year-end table, stats, CAGR, correlations, fit, falsifiability)
│   │   ├── utils.ts              # Pure functions (extracted for testing) — CAGR, glance stats, etc.
│   │   └── __tests__/            # Vitest tests (CAGR, glance stats, quantile rank, …)

│   ├── package.json
│   └── vite.config.ts
├── scripts/
│   ├── update_data.py            # Unified data updater (BTC + assets + refit + sense check)
│   └── data_updater.py           # Shared update logic (imported by tests)
├── run-tests.sh                  # Root convenience script for all tests
├── archive/
│   └── old-single-file/          # Legacy single-file version (for reference)
├── index.html, assets/           # Older static build (not production)
└── README.md
```

## Recent Major Changes

- **The Strengthening Power Law** card (2026): expanding-window OLS β + R² charts at the bottom of the dashboard, colored by fit quality. Backend caches ~184 monthly samples at refit in `stability.expanding_window`; frontend loads via `GET /stats`. Vitest coverage for `fitStrengthR2Bucket()` and `buildFitStrengthColoredSegments()` in `utils.ts`.
- **Bitcoin Stats at a Glance** expanded (2026): twelve-row snapshot — power-law quantile + Q50 deviation (from `/current`), ATH distance, YTD/30d/90d returns, 200 DMA/WMA, Mayer Multiple, RSI (14), 30d annualized realized vol, and halving-cycle day count. Logic in `computeBitcoinGlancePriceStats()` with Vitest tests.
- **Conditional Forward Returns card** (2026): new `GET /conditional-returns` endpoint and dashboard table showing median historical forward returns (with P25–P75 and hit rate) for each power-law quantile regime bucket. Replaces the removed Quantile Price Grid and Current Quantile Position outlook panels.
- Removed UI panels: **Quantile Price Grid** (model-implied prices by analyst quantile) and **Current Power Law Quantile Position & Short-Term Outlook** (analog-scaled price outlook + Q25/Q50/Q75 rows). Chart tooltips, Time Spent Below Quantile, and conditional returns now cover quantile-rank context.
- **Main chart UX** (2026): fullscreen mode, PNG download + clipboard copy, shaded quantile corridors, today marker with projection shading and price callout, hover crosshair, quantile rank in tooltips, dynamic Y-axis limits with `$k`/`$M` ticks, responsive chart height (`min(70vh, 720px)`).
- New **Time Spent Below Quantile** card: shows today's power-law quantile rank and the percentage of trading days since 2012 at or below that same rank. Backend logic lives in `QuantilePowerLawModel.get_time_below_quantile()` and is exposed via `/current`; frontend copy is built by testable helpers in `src/utils.ts`.
- Removed the old **Statistical Summary — Power Law Fit (Q50)** table panel. `GET /stats` now powers the new **Strengthening Power Law** chart card instead.
- New **Bitcoin CAGR card/table** in the UI: historical compound annual growth rates for 1y/3y/5y/10y, computed client-side from `/historical` data using pure `calculateCAGR` + `findPriceAtYearsAgo` utils (with Vitest coverage).
- **Testing & Safety Infrastructure** (v3.4):
  - New model **sense checker** (`backend/sense_check.py`) that validates key invariants (no quantile crossing, correct decay behavior, etc.).
  - The updater (`scripts/update_data.py`) now **automatically runs the sense checker** after data updates + refit.
  - Full test suites: pytest model + API tests, Vitest frontend tests.
  - New root convenience script: `./run-tests.sh`.
- X-axis tick improvements on 3y/5y views (strict one-tick-per-year enforcement on log scale via `afterBuildTicks`).
- Year-end projections table now dynamically matches the active chart band toggles.
- Tooltip improvements: prioritizes real historical prices when near data points, always shows Q50, conditionally shows other quantiles, and auto-sorts them low-to-high.
- Major improvements to `scripts/update_data.py`: safer 180-day default, `COINGECKO_API_KEY` support, `--btc-days` / `--asset-days` flags, automatic deduplication, better error handling, and automatic sense checking after refit.
- Frontend now dynamically fetches the real latest data date from `/health` (no more stale hardcoded `LATEST_DAYS`).

Older major changes:
- Full cutover to backend-driven quantile regression.
- Residual-based parallel bands + time-based decay for long-term projections.

## License & Attribution

Empirical power law parameters and philosophy are based on the work of Giovanni Santostasi. This project implements and extends that foundation with modern quantile regression and practical UI controls.

---

A `.gitignore` has been added that ignores Python caches, node_modules, and frontend build artifacts (including `frontend/dist`).

**Need help?** See the "Quick Start" section above. For ongoing development use the Vite dev server (`cd frontend && npm run dev`) + the backend.

**Rollback instructions**: See [ROLLBACK.md](ROLLBACK.md) for how to quickly revert to a previous version using git tags.
