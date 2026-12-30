# Bitcoin Power Law Quantile Backend

> **Note**: For the best instructions on running the backend + frontend together, restarting, and updating data, see the project root [README.md](../README.md).

This is the **Option 2 (Full Curve Generation Backend)** implementation (FastAPI + statsmodels quantile regression).

## Goals
- Replace the old single-file multiplicative approximation with proper quantile regression.
- Serve the fitted parameters, price history, statistics and price curves (arrays of `{x: days, y: price}`).
- Use `btc_daily.csv` as the source of truth.

## Quick Start (Development)

**You must run everything from the project root** (`simplepowerlaw/` folder).

### 1. First-time setup (do this once)

```bash
# From the project root
python -m venv .venv
source .venv/bin/activate          # On Linux/macOS
# .venv\Scripts\activate           # On Windows

pip install -r backend/requirements.txt
```

### 2. Run the server

```bash
# Recommended (easiest)
python backend/run.py
```

The script will automatically check that numpy, pandas, and statsmodels are installed and give you the exact commands if they are missing.

Alternative using uvicorn directly:

```bash
PYTHONPATH=. uvicorn backend.main:app --reload --port 8000
```
```

Then open:
- http://localhost:8000/docs ← Interactive docs (recommended)
- http://localhost:8000/curves?start_days=6200&end_days=6600
- http://localhost:8000/conditional-returns
- http://localhost:8000/health

### Common Errors & Fixes

**Error:** `ModuleNotFoundError: No module named 'numpy'` (or pandas, statsmodels, etc.)

**Cause:** You are not running inside the virtual environment where the packages were installed.

**Fix:** Make sure you have created and activated the venv, then installed the requirements:

```bash
# From the project root (simplepowerlaw/)
python -m venv .venv
source .venv/bin/activate
pip install -r backend/requirements.txt

# Then run the server
python backend/run.py
```

---

**Error:** `ModuleNotFoundError: No module named 'backend'`

**Cause:** Python can't find the `backend` package.

**Fixes (run from the project root):**

```bash
python backend/run.py
```

Or if using uvicorn directly:

```bash
PYTHONPATH=. uvicorn backend.main:app --reload --port 8000
```

---

**Error:** `ImportError: attempted relative import with no known parent package`

**Cause:** Running `python main.py` or `uvicorn main:app` from *inside* the `backend/` folder.

**Fix:** Always run commands from the project root using the commands shown above.

## Updating the Data

From the project root:

```bash
python scripts/update_data.py
```

This merges the latest daily closes from CoinGecko into `btc_daily.csv` and asks the running backend to refit.

To refit by hand **without restarting** the server:

```bash
curl -X POST http://localhost:8000/refit
```

## Environment Variables

- `BTC_DAILY_CSV_PATH`, `ASSETS_DAILY_CSV_PATH` — Override the location of the data files (default: the repo root)
- `ADMIN_API_KEY` — Required key for `POST /refit` and `POST /correlations/reload`, sent as `X-API-Key` or `Authorization: Bearer`. Set the same value for `scripts/update_data.py`. If unset, only direct local calls are accepted: proxied requests get 403, and on Render and Vercel both endpoints are off.
- `DISABLE_API_DOCS` — Set to `1` to turn off `/docs`, `/redoc` and `/openapi.json` (default: on)
- `LIVE_PRICE_TTL_SECONDS` — How long a live quote is reused before asking the provider again (default: 300)

Example:

```bash
BTC_DAILY_CSV_PATH=/path/to/my/btc_daily.csv uvicorn backend.main:app --reload
```

## Architecture Notes

- All heavy lifting (quantile regression) happens at startup or on explicit refresh.
- A refit builds a new model and swaps it in when it is ready, so requests keep using the old one until then. A failed refit changes nothing.
- The frontend computes curves from `/parameters`; `/curves` serves the same values for other clients.

## Current Status

The big-bang cutover is complete. The live experience is the split backend + Vite frontend.

See the root [README.md](../README.md) for the recommended quick-start instructions (running, restarting, data updates, etc.).