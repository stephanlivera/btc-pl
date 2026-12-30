"""
Shared data update logic for Bitcoin and major asset-class CSV files.

BTC history target: daily closes back to 2010-07-18 (Habrador backfill for pre-2012
rows; CoinGecko appends recent days). Asset rows are rebuilt from Yahoo Finance ETFs
aligned to BTC dates (default lookback: DEFAULT_ASSET_DAYS).

Used by scripts/update_data.py, scripts/backfill_btc_history.py, and backend tests.
"""

from __future__ import annotations

import csv
import datetime as dt
import errno
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

import requests

from backend.asset_correlations import ASSET_DEFINITIONS

ROOT = Path(__file__).resolve().parent.parent
BTC_CSV_PATH = ROOT / "btc_daily.csv"
ASSETS_CSV_PATH = ROOT / "assets_daily.csv"

COINGECKO_URL = "https://api.coingecko.com/api/v3/coins/bitcoin/market_chart"
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
HABRADOR_BTC_URL = (
    "https://raw.githubusercontent.com/Habrador/Bitcoin-price-visualization/"
    "main/Bitcoin-price-USD.csv"
)

DEFAULT_BTC_DAYS = 180
# ~15 years of ETF history so assets align with BTC back to 2012 (and beyond).
DEFAULT_ASSET_DAYS = 5500
EARLIEST_BTC_BACKFILL_DATE = dt.date(2010, 7, 18)

# Waits before the 2nd and 3rd attempt. CoinGecko's public rate limit resets within a minute.
RETRY_DELAYS_SECONDS = (5, 30)

ASSET_SYMBOLS: Dict[str, str] = {
    asset_id: meta["symbol"] for asset_id, meta in ASSET_DEFINITIONS.items()
}


@dataclass
class BtcBackfillResult:
    rows_prepended: int


@dataclass
class BtcUpdateResult:
    rows_added: int
    duplicates_removed: int


@dataclass
class AssetsUpdateResult:
    rows_written: int
    start_date: str
    end_date: str


@dataclass
class DataUpdateSummary:
    backfill: BtcBackfillResult
    btc: Optional[BtcUpdateResult]  # None when the Bitcoin source failed
    assets: Optional[AssetsUpdateResult]  # None when the ETF source failed
    refit_date: Optional[str]
    correlations_reloaded: bool
    refit_attempted: bool = False
    errors: List[str] = field(default_factory=list)


def _get_with_retry(http, url: str, **kwargs) -> requests.Response:
    """GET with retries on network errors, HTTP 429 and 5xx. Other HTTP errors fail at once."""
    for delay in (*RETRY_DELAYS_SECONDS, None):
        try:
            resp = http.get(url, **kwargs)
            resp.raise_for_status()
            return resp
        except requests.RequestException as exc:
            status = getattr(exc.response, "status_code", None)
            if delay is None or (status is not None and status != 429 and status < 500):
                raise
            print(f"  Request to {url} failed ({exc.__class__.__name__}, HTTP {status}); retrying in {delay}s")
            time.sleep(delay)
    raise AssertionError("unreachable")


def _write_csv_atomic(csv_path: Path, rows: Sequence[Sequence[object]]) -> None:
    """Replace a CSV in one step, so a crash or a concurrent reader never sees half a file."""
    buffer = io.StringIO(newline="")
    csv.writer(buffer).writerows(rows)
    text = buffer.getvalue()

    target = csv_path.resolve()  # keep a symlink pointing at the data file intact
    tmp_name: Optional[str] = None
    try:
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
        with os.fdopen(fd, "w", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if target.exists():
            shutil.copymode(target, tmp_name)
            owner = target.stat()
            if (owner.st_uid, owner.st_gid) != (os.geteuid(), os.getegid()):
                try:
                    os.chown(tmp_name, owner.st_uid, owner.st_gid)
                except PermissionError:
                    pass  # only root can hand a file back to its previous owner
        else:
            os.chmod(tmp_name, 0o644)  # mkstemp creates 0600, which the backend user may not read
        os.replace(tmp_name, target)
    except OSError as exc:
        # A sandboxed service may be allowed to write the file but not its directory.
        if exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS, errno.EBUSY):
            raise
        with target.open("w", newline="") as f:
            f.write(text)
    finally:
        if tmp_name and os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _read_csv_rows(csv_path: Path) -> Tuple[Optional[List[str]], List[List[str]]]:
    """Header and data rows as raw strings, so rewriting never reformats existing values."""
    if not csv_path.exists():
        return None, []
    with csv_path.open(newline="") as f:
        reader = csv.reader(f)
        return next(reader, None), [row for row in reader if row]


def fetch_habrador_btc_daily_closes(
    session: Optional[requests.Session] = None,
) -> List[Tuple[str, float]]:
    """Fetch pre-2012 Bitcoin daily closes from the Habrador open dataset."""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; simplepowerlaw/1.0)"}
    resp = _get_with_retry(session or requests, HABRADOR_BTC_URL, headers=headers, timeout=60)

    closes: List[Tuple[str, float]] = []
    for row in csv.reader(resp.text.splitlines()):
        if len(row) < 2 or row[0] in ("Date", "date"):
            continue
        try:
            date = dt.date.fromisoformat(row[0])
            price = float(row[1])
        except ValueError:
            continue
        if date < EARLIEST_BTC_BACKFILL_DATE:
            continue
        closes.append((date.isoformat(), round(price, 2)))
    closes.sort(key=lambda item: item[0])
    return closes


def backfill_btc_csv(
    btc_csv_path: Path = BTC_CSV_PATH,
    session: Optional[requests.Session] = None,
) -> int:
    """Prepend Habrador rows before the earliest date already in btc_daily.csv."""
    if not btc_csv_path.exists() or btc_csv_path.stat().st_size == 0:
        raise RuntimeError(f"{btc_csv_path} must exist before backfill")

    with btc_csv_path.open(newline="") as f:
        reader = csv.DictReader(f)
        existing_rows = [(row["Date"], float(row["Close"])) for row in reader if row.get("Date")]

    if not existing_rows:
        raise RuntimeError(f"{btc_csv_path} has no data rows")

    existing_rows.sort(key=lambda item: item[0])
    earliest_existing = existing_rows[0][0]
    existing_dates = {date for date, _ in existing_rows}

    candidate_rows = [
        row
        for row in fetch_habrador_btc_daily_closes(session=session)
        if row[0] < earliest_existing and row[0] not in existing_dates
    ]
    if not candidate_rows:
        return 0

    merged = candidate_rows + existing_rows
    _write_csv_atomic(btc_csv_path, [["Date", "Close"], *merged])
    return len(candidate_rows)


def read_btc_earliest_date(btc_csv_path: Path) -> Optional[dt.date]:
    """Return the earliest date in btc_daily.csv, or None if empty."""
    dates = read_btc_dates(btc_csv_path)
    if not dates:
        return None
    return dt.date.fromisoformat(dates[0])


def maybe_backfill_btc_csv(
    btc_csv_path: Path = BTC_CSV_PATH,
    session: Optional[requests.Session] = None,
) -> BtcBackfillResult:
    """Prepend Habrador rows when the CSV starts after EARLIEST_BTC_BACKFILL_DATE."""
    if not btc_csv_path.exists():
        return BtcBackfillResult(rows_prepended=0)

    earliest = read_btc_earliest_date(btc_csv_path)
    if earliest is None or earliest <= EARLIEST_BTC_BACKFILL_DATE:
        return BtcBackfillResult(rows_prepended=0)

    added = backfill_btc_csv(btc_csv_path=btc_csv_path, session=session)
    return BtcBackfillResult(rows_prepended=added)


def fetch_btc_daily_closes(
    days: int = DEFAULT_BTC_DAYS,
    api_key: Optional[str] = None,
    session: Optional[requests.Session] = None,
    today_utc: Optional[dt.date] = None,
) -> List[Tuple[str, float]]:
    """Fetch completed daily Bitcoin closes from CoinGecko.

    CoinGecko's /market_chart?interval=daily returns one point per UTC midnight.
    The point stamped 00:00 UTC on day D is the price at the start of D, i.e. the
    close of day D-1, so it is stored under D-1. The response also ends with an
    intraday snapshot taken at request time (not at midnight); that point is not a
    close and is dropped. A midnight point is only kept once its day has finished,
    i.e. when the close date is before today_utc.
    """
    if days < 1:
        raise ValueError("--btc-days must be at least 1")

    params = {
        "vs_currency": "usd",
        "days": str(days),
        "interval": "daily",
    }
    headers: Dict[str, str] = {}
    if api_key:
        headers["x-cg-demo-api-key"] = api_key

    resp = _get_with_retry(session or requests, COINGECKO_URL, params=params, headers=headers, timeout=30)
    data = resp.json()

    cutoff = today_utc if today_utc is not None else dt.datetime.now(dt.timezone.utc).date()
    closes: Dict[str, float] = {}
    for timestamp_ms, price in data.get("prices", []):
        stamp = dt.datetime.fromtimestamp(timestamp_ms / 1000, tz=dt.timezone.utc)
        if (stamp.hour, stamp.minute, stamp.second, stamp.microsecond) != (0, 0, 0, 0):
            continue  # intraday snapshot, not a daily close
        close_date = stamp.date() - dt.timedelta(days=1)
        if close_date >= cutoff:
            continue  # that UTC day has not finished yet
        closes[close_date.isoformat()] = round(float(price), 2)
    return sorted(closes.items())


def fetch_yahoo_daily_closes(
    symbol: str,
    days: int = DEFAULT_ASSET_DAYS,
    session: Optional[requests.Session] = None,
) -> Dict[str, float]:
    """Fetch daily ETF closes from Yahoo Finance."""
    if days < 1:
        raise ValueError("asset days must be at least 1")

    end = dt.datetime.now(dt.timezone.utc)
    start = end - dt.timedelta(days=days + 30)
    params = {
        "interval": "1d",
        "period1": int(start.timestamp()),
        "period2": int(end.timestamp()),
    }
    headers = {"User-Agent": "Mozilla/5.0 (compatible; simplepowerlaw/1.0)"}

    resp = _get_with_retry(
        session or requests,
        YAHOO_CHART_URL.format(symbol=symbol),
        params=params,
        headers=headers,
        timeout=30,
    )
    payload = resp.json()
    result = payload.get("chart", {}).get("result")
    if not result:
        raise RuntimeError(f"No chart data returned for {symbol}")

    chart = result[0]
    timestamps = chart.get("timestamp") or []
    indicators = chart.get("indicators", {})
    quote_closes = (indicators.get("quote") or [{}])[0].get("close") or []
    adj_closes = (indicators.get("adjclose") or [{}])[0].get("adjclose") or []

    out: Dict[str, float] = {}
    for i, ts in enumerate(timestamps):
        adj = adj_closes[i] if i < len(adj_closes) else None
        raw = quote_closes[i] if i < len(quote_closes) else None
        close = adj if adj is not None else raw
        if close is None or float(close) <= 0:
            continue
        date_str = dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d")
        out[date_str] = float(close)
    return out


def load_existing_dates(csv_path: Path) -> Set[str]:
    if not csv_path.exists():
        return set()
    with csv_path.open(newline="") as f:
        reader = csv.reader(f)
        next(reader, None)
        return {row[0] for row in reader if row}


def append_btc_rows(
    csv_path: Path,
    new_rows: Sequence[Tuple[str, float]],
    existing_dates: Optional[Set[str]] = None,
) -> int:
    """Add only new BTC dates, keeping the file in date order. Returns number of rows added."""
    existing = existing_dates if existing_dates is not None else load_existing_dates(csv_path)
    rows_to_add = [row for row in new_rows if row[0] not in existing]
    if not rows_to_add:
        return 0

    header, rows = _read_csv_rows(csv_path)
    merged = sorted([*rows, *rows_to_add], key=lambda row: row[0])
    _write_csv_atomic(csv_path, [header or ["Date", "Close"], *merged])
    return len(rows_to_add)


def deduplicate_csv(csv_path: Path) -> int:
    """Remove duplicate dates (keeping the last value) and restore date order. Returns rows removed."""
    header, rows = _read_csv_rows(csv_path)

    seen: Dict[str, List[str]] = {}
    for row in rows:
        if row and row[0]:
            seen[row[0]] = row

    cleaned = sorted(seen.values(), key=lambda row: row[0])
    if cleaned != rows:
        _write_csv_atomic(csv_path, [*([header] if header else []), *cleaned])
    return len(rows) - len(cleaned)


def read_btc_dates(btc_csv_path: Path) -> List[str]:
    if not btc_csv_path.exists():
        return []
    dates: List[str] = []
    with btc_csv_path.open(newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            dates.append(row["Date"])
    return dates


def build_aligned_asset_rows(
    by_asset: Dict[str, Dict[str, float]],
    btc_dates: Optional[Sequence[str]] = None,
) -> List[Dict[str, str]]:
    """Build rows with complete prices for every asset on overlapping dates."""
    all_dates: Set[str] = set()
    for prices in by_asset.values():
        all_dates.update(prices.keys())

    if btc_dates:
        all_dates &= set(btc_dates)

    rows: List[Dict[str, str]] = []
    for date in sorted(all_dates):
        row: Dict[str, str] = {"Date": date}
        complete = True
        for asset_id in ASSET_SYMBOLS:
            price = by_asset.get(asset_id, {}).get(date)
            if price is None:
                complete = False
                break
            row[asset_id] = f"{price:.4f}"
        if complete:
            rows.append(row)
    return rows


def write_assets_csv(csv_path: Path, rows: Sequence[Dict[str, str]]) -> None:
    fieldnames = ["Date", *ASSET_SYMBOLS.keys()]
    _write_csv_atomic(csv_path, [fieldnames, *([row[name] for name in fieldnames] for row in rows)])


def update_btc_csv(
    btc_csv_path: Path = BTC_CSV_PATH,
    days: int = DEFAULT_BTC_DAYS,
    api_key: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> BtcUpdateResult:
    closes = fetch_btc_daily_closes(days=days, api_key=api_key, session=session)
    existing = load_existing_dates(btc_csv_path)
    added = append_btc_rows(btc_csv_path, closes, existing_dates=existing)
    removed = deduplicate_csv(btc_csv_path)
    return BtcUpdateResult(rows_added=added, duplicates_removed=removed)


def update_assets_csv(
    assets_csv_path: Path = ASSETS_CSV_PATH,
    btc_csv_path: Path = BTC_CSV_PATH,
    asset_days: int = DEFAULT_ASSET_DAYS,
    session: Optional[requests.Session] = None,
) -> AssetsUpdateResult:
    by_asset: Dict[str, Dict[str, float]] = {}
    for asset_id, symbol in ASSET_SYMBOLS.items():
        by_asset[asset_id] = fetch_yahoo_daily_closes(symbol, days=asset_days, session=session)

    rows = build_aligned_asset_rows(by_asset, btc_dates=read_btc_dates(btc_csv_path))
    if not rows:
        raise RuntimeError("No overlapping BTC/asset rows to write")

    write_assets_csv(assets_csv_path, rows)
    return AssetsUpdateResult(
        rows_written=len(rows),
        start_date=rows[0]["Date"],
        end_date=rows[-1]["Date"],
    )


def _admin_headers() -> Dict[str, str]:
    """X-API-Key for the backend's admin routes, when ADMIN_API_KEY is set for this process."""
    key = (os.getenv("ADMIN_API_KEY") or "").strip()
    return {"X-API-Key": key} if key else {}


def backend_is_behind_csv(
    backend_base_url: str,
    btc_csv_path: Path,
    session: Optional[requests.Session] = None,
) -> bool:
    """True when a running backend serves an older last close than the CSV (an earlier refit was missed)."""
    dates = read_btc_dates(btc_csv_path)
    if not dates:
        return False
    try:
        resp = (session or requests).get(f"{backend_base_url.rstrip('/')}/health", timeout=10)
        resp.raise_for_status()
        served = resp.json().get("data_end_date")
    except Exception:
        return False
    return served is None or served < max(dates)


def trigger_refit(backend_base_url: str, session: Optional[requests.Session] = None) -> Optional[str]:
    url = f"{backend_base_url.rstrip('/')}/refit"
    http = session or requests
    resp = http.post(url, headers=_admin_headers(), timeout=60)
    resp.raise_for_status()
    return resp.json().get("data_end_date")


def trigger_correlations_reload(
    backend_base_url: str,
    session: Optional[requests.Session] = None,
) -> bool:
    url = f"{backend_base_url.rstrip('/')}/correlations/reload"
    http = session or requests
    resp = http.post(url, headers=_admin_headers(), timeout=60)
    resp.raise_for_status()
    return resp.json().get("status") == "success"


def run_sense_check(project_root: Path = ROOT) -> int:
    result = subprocess.run(
        [sys.executable, "-m", "backend.sense_check"],
        cwd=project_root,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.stdout:
        print(result.stdout)
    if result.stderr:
        print(result.stderr)
    return result.returncode


def run_update(
    *,
    btc_days: int = DEFAULT_BTC_DAYS,
    asset_days: int = DEFAULT_ASSET_DAYS,
    btc_csv_path: Path = BTC_CSV_PATH,
    assets_csv_path: Path = ASSETS_CSV_PATH,
    backend_url: str = "http://localhost:8000",
    api_key: Optional[str] = None,
    backfill_btc: bool = True,
    skip_refit: bool = False,
    skip_correlations_reload: bool = False,
    skip_sense_check: bool = False,
    session: Optional[requests.Session] = None,
) -> DataUpdateSummary:
    """Update BTC + asset CSVs, then refresh backend state.

    Each source is independent: one that fails is recorded in ``errors`` and leaves its
    CSV as it was, while the other still updates and the backend still refits.
    """
    errors: List[str] = []
    backfill_result = BtcBackfillResult(rows_prepended=0)
    btc_result: Optional[BtcUpdateResult] = None
    assets_result: Optional[AssetsUpdateResult] = None

    if backfill_btc:
        try:
            backfill_result = maybe_backfill_btc_csv(btc_csv_path=btc_csv_path, session=session)
        except Exception as exc:
            errors.append(f"Bitcoin backfill failed: {exc}")
    try:
        btc_result = update_btc_csv(
            btc_csv_path=btc_csv_path,
            days=btc_days,
            api_key=api_key,
            session=session,
        )
    except Exception as exc:
        errors.append(f"Bitcoin update failed: {exc}")
    try:
        assets_result = update_assets_csv(
            assets_csv_path=assets_csv_path,
            btc_csv_path=btc_csv_path,
            asset_days=asset_days,
            session=session,
        )
    except Exception as exc:
        errors.append(f"Asset update failed: {exc}")

    refit_date: Optional[str] = None
    refit_attempted = False
    correlations_reloaded = False
    btc_changed = backfill_result.rows_prepended > 0 or (
        btc_result is not None and (btc_result.rows_added > 0 or btc_result.duplicates_removed > 0)
    )

    if not skip_refit:
        if btc_changed or backend_is_behind_csv(backend_url, btc_csv_path, session=session):
            refit_attempted = True
            try:
                refit_date = trigger_refit(backend_url, session=session)
            except Exception as exc:
                errors.append(f"Backend refit failed: {exc}")

        if not skip_correlations_reload:
            try:
                correlations_reloaded = trigger_correlations_reload(backend_url, session=session)
            except Exception as exc:
                errors.append(f"Correlation reload failed: {exc}")

    return DataUpdateSummary(
        backfill=backfill_result,
        btc=btc_result,
        assets=assets_result,
        refit_date=refit_date,
        correlations_reloaded=correlations_reloaded,
        refit_attempted=refit_attempted,
        errors=errors,
    )