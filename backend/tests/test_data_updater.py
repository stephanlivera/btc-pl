"""Tests for the unified scripts/data_updater module."""

from __future__ import annotations

import csv
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).parent.parent.parent
SCRIPTS_DIR = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import data_updater  # noqa: E402
import requests  # noqa: E402
import update_data  # noqa: E402


def test_module_imports_expected_symbols():
    assert data_updater.ASSET_SYMBOLS == {
        "stocks": "SPY",
        "gold": "GLD",
        "bonds": "AGG",
        "property": "VNQ",
    }
    assert data_updater.DEFAULT_BTC_DAYS == 180
    assert data_updater.DEFAULT_ASSET_DAYS == 5500
    assert data_updater.EARLIEST_BTC_BACKFILL_DATE.isoformat() == "2010-07-18"
    assert callable(data_updater.run_update)
    assert callable(data_updater.maybe_backfill_btc_csv)


def test_backfill_btc_csv_prepends_only_older_rows(tmp_path: Path):
    btc_csv = tmp_path / "btc_daily.csv"
    btc_csv.write_text("Date,Close\n2012-01-01,5.0\n2012-01-02,5.1\n")

    session = MagicMock()
    session.get.return_value.text = "\n".join(
        [
            "Date,Price",
            "2010-07-18,0.09",
            "2010-07-19,0.08",
            "2012-01-01,9.99",
        ]
    )
    session.get.return_value.raise_for_status = MagicMock()

    added = data_updater.backfill_btc_csv(btc_csv_path=btc_csv, session=session)
    assert added == 2

    with btc_csv.open(newline="") as f:
        rows = list(csv.reader(f))
    assert rows[1] == ["2010-07-18", "0.09"]
    assert rows[2] == ["2010-07-19", "0.08"]
    assert rows[3] == ["2012-01-01", "5.0"]


def test_fetch_habrador_btc_daily_closes_parses_csv():
    session = MagicMock()
    session.get.return_value.text = "\n".join(
        [
            "Date,Price",
            "2010-07-17,0.01",
            "2010-07-18,0.09",
            "2010-07-19,0.08",
        ]
    )
    session.get.return_value.raise_for_status = MagicMock()

    rows = data_updater.fetch_habrador_btc_daily_closes(session=session)
    assert rows == [("2010-07-18", 0.09), ("2010-07-19", 0.08)]


def test_maybe_backfill_btc_csv_skips_when_history_already_extended(tmp_path: Path):
    btc_csv = tmp_path / "btc_daily.csv"
    btc_csv.write_text("Date,Close\n2010-07-18,0.09\n2012-01-01,5.0\n")

    with patch.object(data_updater, "backfill_btc_csv") as mock_backfill:
        result = data_updater.maybe_backfill_btc_csv(btc_csv_path=btc_csv)
        mock_backfill.assert_not_called()
    assert result.rows_prepended == 0


def test_maybe_backfill_btc_csv_runs_when_csv_starts_after_2010(tmp_path: Path):
    btc_csv = tmp_path / "btc_daily.csv"
    btc_csv.write_text("Date,Close\n2012-01-01,5.0\n")

    with patch.object(data_updater, "backfill_btc_csv", return_value=532) as mock_backfill:
        result = data_updater.maybe_backfill_btc_csv(btc_csv_path=btc_csv)
        mock_backfill.assert_called_once_with(btc_csv_path=btc_csv, session=None)
    assert result.rows_prepended == 532


def test_read_btc_earliest_date(tmp_path: Path):
    btc_csv = tmp_path / "btc_daily.csv"
    btc_csv.write_text("Date,Close\n2010-07-18,0.09\n2012-01-01,5.0\n")
    assert data_updater.read_btc_earliest_date(btc_csv).isoformat() == "2010-07-18"


def test_fetch_btc_daily_closes_parses_coingecko_payload():
    import datetime as dt

    session = MagicMock()
    session.get.return_value.json.return_value = {
        "prices": [
            [1_704_067_200_000, 42000.12],  # 2024-01-01 00:00 UTC = close of 2023-12-31
            [1_704_153_600_000, 43000.34],  # 2024-01-02 00:00 UTC = close of 2024-01-01
            [1_704_240_000_000, 43100.00],  # 2024-01-03 00:00 UTC = close of 2024-01-02
            [1_704_268_800_000, 43500.55],  # 2024-01-03 08:00 UTC intraday snapshot (dropped)
        ]
    }
    session.get.return_value.raise_for_status = MagicMock()

    rows = data_updater.fetch_btc_daily_closes(
        days=30, session=session, today_utc=dt.date(2024, 1, 3)
    )
    assert rows == [
        ("2023-12-31", 42000.12),
        ("2024-01-01", 43000.34),
        ("2024-01-02", 43100.00),
    ]


def _ms(iso: str) -> int:
    import datetime as dt

    return int(dt.datetime.fromisoformat(iso).timestamp() * 1000)


def test_fetch_btc_daily_closes_dates_midnight_points_as_previous_day():
    """Real CoinGecko shape on 2026-12-30: midnight points plus a trailing intraday snapshot."""
    import datetime as dt

    session = MagicMock()
    session.get.return_value.json.return_value = {
        "prices": [
            [_ms("2026-12-28T00:00:00+00:00"), 49237.52],  # close of 2026-12-27
            [_ms("2026-12-29T00:00:00+00:00"), 48988.81],  # close of 2026-12-28
            [_ms("2026-12-30T00:00:00+00:00"), 48039.53],  # close of 2026-12-29
            [_ms("2026-12-30T11:05:10+00:00"), 48758.61],  # intraday, dropped
        ]
    }
    session.get.return_value.raise_for_status = MagicMock()

    rows = data_updater.fetch_btc_daily_closes(
        days=30, session=session, today_utc=dt.date(2026, 12, 30)
    )
    assert rows == [
        ("2026-12-27", 49237.52),
        ("2026-12-28", 48988.81),
        ("2026-12-29", 48039.53),
    ]


def test_fetch_btc_daily_closes_never_stores_an_unfinished_day():
    """Before the next midnight point exists, today's partial day is never written."""
    import datetime as dt

    session = MagicMock()
    session.get.return_value.json.return_value = {
        "prices": [
            [_ms("2026-12-29T00:00:00+00:00"), 48988.81],  # close of 2026-12-28
            [_ms("2026-12-29T15:00:00+00:00"), 48500.00],  # intraday on 2026-12-29
        ]
    }
    session.get.return_value.raise_for_status = MagicMock()

    rows = data_updater.fetch_btc_daily_closes(
        days=30, session=session, today_utc=dt.date(2026, 12, 29)
    )
    assert rows == [("2026-12-28", 48988.81)]


def test_fetch_yahoo_daily_closes_parses_chart_payload():
    session = MagicMock()
    session.get.return_value.json.return_value = {
        "chart": {
            "result": [
                {
                    "timestamp": [1_704_067_200, 1_704_153_600],
                    "indicators": {"quote": [{"close": [450.1, 451.2]}]},
                }
            ]
        }
    }
    session.get.return_value.raise_for_status = MagicMock()

    prices = data_updater.fetch_yahoo_daily_closes("SPY", days=90, session=session)
    assert prices["2024-01-01"] == pytest.approx(450.1)
    assert prices["2024-01-02"] == pytest.approx(451.2)


def test_fetch_yahoo_daily_closes_prefers_adjclose_with_fallback():
    session = MagicMock()
    session.get.return_value.json.return_value = {
        "chart": {
            "result": [
                {
                    "timestamp": [1_704_067_200, 1_704_153_600],
                    "indicators": {
                        "quote": [{"close": [450.1, 451.2]}],
                        "adjclose": [{"adjclose": [440.0, None]}],
                    },
                }
            ]
        }
    }
    session.get.return_value.raise_for_status = MagicMock()

    prices = data_updater.fetch_yahoo_daily_closes("SPY", days=90, session=session)
    assert prices["2024-01-01"] == pytest.approx(440.0)
    assert prices["2024-01-02"] == pytest.approx(451.2)


def test_append_btc_rows_only_adds_new_dates(tmp_path: Path):
    btc_csv = tmp_path / "btc_daily.csv"
    btc_csv.write_text("Date,Close\n2024-01-01,100.0\n")

    added = data_updater.append_btc_rows(
        btc_csv,
        [("2024-01-01", 101.0), ("2024-01-02", 102.0)],
    )
    assert added == 1

    with btc_csv.open(newline="") as f:
        rows = list(csv.reader(f))
    assert rows == [
        ["Date", "Close"],
        ["2024-01-01", "100.0"],
        ["2024-01-02", "102.0"],
    ]


def test_deduplicate_csv_keeps_latest_value(tmp_path: Path):
    btc_csv = tmp_path / "btc_daily.csv"
    btc_csv.write_text("Date,Close\n2024-01-01,100.0\n2024-01-01,101.0\n2024-01-02,102.0\n")

    removed = data_updater.deduplicate_csv(btc_csv)
    assert removed == 1

    with btc_csv.open(newline="") as f:
        rows = list(csv.reader(f))
    assert rows == [
        ["Date", "Close"],
        ["2024-01-01", "101.0"],
        ["2024-01-02", "102.0"],
    ]


def test_build_aligned_asset_rows_intersects_with_btc_dates():
    by_asset = {
        "stocks": {"2024-01-01": 100.0, "2024-01-02": 101.0},
        "gold": {"2024-01-01": 200.0, "2024-01-03": 201.0},
        "bonds": {"2024-01-01": 80.0, "2024-01-02": 81.0},
        "property": {"2024-01-01": 90.0, "2024-01-02": 91.0},
    }
    rows = data_updater.build_aligned_asset_rows(by_asset, btc_dates=["2024-01-01", "2024-01-02"])
    assert len(rows) == 1
    assert rows[0]["Date"] == "2024-01-01"
    assert rows[0]["stocks"] == "100.0000"


def test_write_assets_csv_has_expected_header(tmp_path: Path):
    assets_csv = tmp_path / "assets_daily.csv"
    rows = [
        {
            "Date": "2024-01-01",
            "stocks": "100.0000",
            "gold": "200.0000",
            "bonds": "80.0000",
            "property": "90.0000",
        }
    ]
    data_updater.write_assets_csv(assets_csv, rows)

    with assets_csv.open(newline="") as f:
        reader = csv.reader(f)
        header = next(reader)
        data = next(reader)

    assert header == ["Date", "stocks", "gold", "bonds", "property"]
    assert data[0] == "2024-01-01"


@patch.object(data_updater, "trigger_correlations_reload", return_value=True)
@patch.object(data_updater, "trigger_refit", return_value="2024-01-02")
@patch.object(data_updater, "update_assets_csv")
@patch.object(data_updater, "update_btc_csv")
@patch.object(data_updater, "maybe_backfill_btc_csv")
def test_run_update_triggers_backend_refresh(
    mock_backfill,
    mock_btc,
    mock_assets,
    mock_refit,
    mock_corr_reload,
    tmp_path: Path,
):
    btc_csv = tmp_path / "btc_daily.csv"
    assets_csv = tmp_path / "assets_daily.csv"
    btc_csv.write_text("Date,Close\n2024-01-01,100.0\n")

    mock_backfill.return_value = data_updater.BtcBackfillResult(rows_prepended=0)
    mock_btc.return_value = data_updater.BtcUpdateResult(rows_added=1, duplicates_removed=0)
    mock_assets.return_value = data_updater.AssetsUpdateResult(
        rows_written=2,
        start_date="2024-01-01",
        end_date="2024-01-02",
    )

    summary = data_updater.run_update(
        btc_csv_path=btc_csv,
        assets_csv_path=assets_csv,
        skip_sense_check=True,
    )

    mock_backfill.assert_called_once()
    mock_btc.assert_called_once()
    mock_assets.assert_called_once()
    mock_refit.assert_called_once()
    mock_corr_reload.assert_called_once()
    assert summary.refit_date == "2024-01-02"
    assert summary.correlations_reloaded is True


@patch.object(data_updater, "trigger_correlations_reload", return_value=True)
@patch.object(data_updater, "trigger_refit", return_value="2012-01-02")
@patch.object(data_updater, "update_assets_csv")
@patch.object(data_updater, "update_btc_csv")
@patch.object(data_updater, "maybe_backfill_btc_csv")
def test_run_update_triggers_refit_after_backfill(
    mock_backfill,
    mock_btc,
    mock_assets,
    mock_refit,
    mock_corr_reload,
    tmp_path: Path,
):
    mock_backfill.return_value = data_updater.BtcBackfillResult(rows_prepended=532)
    mock_btc.return_value = data_updater.BtcUpdateResult(rows_added=0, duplicates_removed=0)
    mock_assets.return_value = data_updater.AssetsUpdateResult(
        rows_written=3806,
        start_date="2011-05-13",
        end_date="2026-07-02",
    )

    summary = data_updater.run_update(
        btc_csv_path=tmp_path / "btc_daily.csv",
        assets_csv_path=tmp_path / "assets_daily.csv",
        skip_sense_check=True,
    )

    mock_refit.assert_called_once()
    assert summary.refit_date == "2012-01-02"
    assert summary.backfill.rows_prepended == 532


@patch.object(data_updater, "trigger_correlations_reload")
@patch.object(data_updater, "trigger_refit")
@patch.object(data_updater, "update_assets_csv")
@patch.object(data_updater, "update_btc_csv")
@patch.object(data_updater, "maybe_backfill_btc_csv")
def test_run_update_skips_refit_when_no_btc_changes(
    mock_backfill,
    mock_btc,
    mock_assets,
    mock_refit,
    mock_corr_reload,
    tmp_path: Path,
):
    mock_backfill.return_value = data_updater.BtcBackfillResult(rows_prepended=0)
    mock_btc.return_value = data_updater.BtcUpdateResult(rows_added=0, duplicates_removed=0)
    mock_assets.return_value = data_updater.AssetsUpdateResult(
        rows_written=10,
        start_date="2024-01-01",
        end_date="2024-01-10",
    )
    mock_corr_reload.return_value = True

    summary = data_updater.run_update(
        btc_csv_path=tmp_path / "btc_daily.csv",
        assets_csv_path=tmp_path / "assets_daily.csv",
        skip_sense_check=True,
    )

    mock_refit.assert_not_called()
    mock_corr_reload.assert_called_once()
    assert summary.refit_date is None


@patch.object(data_updater, "trigger_correlations_reload", return_value=True)
@patch.object(data_updater, "trigger_refit")
@patch.object(data_updater, "update_assets_csv")
@patch.object(data_updater, "update_btc_csv")
def test_run_update_skips_backfill_when_disabled(
    mock_btc,
    mock_assets,
    mock_refit,
    mock_corr_reload,
    tmp_path: Path,
):
    mock_btc.return_value = data_updater.BtcUpdateResult(rows_added=0, duplicates_removed=0)
    mock_assets.return_value = data_updater.AssetsUpdateResult(
        rows_written=10,
        start_date="2024-01-01",
        end_date="2024-01-10",
    )

    with patch.object(data_updater, "maybe_backfill_btc_csv") as mock_backfill:
        summary = data_updater.run_update(
            btc_csv_path=tmp_path / "btc_daily.csv",
            assets_csv_path=tmp_path / "assets_daily.csv",
            backfill_btc=False,
            skip_sense_check=True,
        )
        mock_backfill.assert_not_called()

    assert summary.backfill.rows_prepended == 0

# --- Resilience: retries, ordering, atomic writes, isolated sources -----------------


def _http_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"HTTP {status}", response=response)


@pytest.fixture
def no_sleep(monkeypatch):
    delays = []
    monkeypatch.setattr(data_updater.time, "sleep", delays.append)
    return delays


def test_get_with_retry_recovers_from_transient_errors(no_sleep):
    ok = MagicMock()
    http = MagicMock()
    http.get.side_effect = [requests.ConnectionError("down"), _http_error(429), ok]
    assert data_updater._get_with_retry(http, "https://example.test") is ok
    assert no_sleep == list(data_updater.RETRY_DELAYS_SECONDS)


def test_get_with_retry_gives_up_and_skips_permanent_errors(no_sleep):
    http = MagicMock()
    http.get.side_effect = requests.ConnectionError("down")
    with pytest.raises(requests.ConnectionError):
        data_updater._get_with_retry(http, "https://example.test")
    assert http.get.call_count == 3

    http = MagicMock()
    http.get.side_effect = _http_error(404)
    with pytest.raises(requests.HTTPError):
        data_updater._get_with_retry(http, "https://example.test")
    assert http.get.call_count == 1


def test_append_fills_interior_gap_in_order_without_touching_other_rows(tmp_path: Path):
    btc_csv = tmp_path / "btc_daily.csv"
    btc_csv.write_bytes(b"Date,Close\r\n2024-01-01,100\r\n2024-01-03,103.50\r\n")
    btc_csv.chmod(0o640)

    assert data_updater.append_btc_rows(btc_csv, [("2024-01-02", 102.0), ("2024-01-04", 104.25)]) == 2

    assert btc_csv.read_bytes() == (
        b"Date,Close\r\n2024-01-01,100\r\n2024-01-02,102.0\r\n2024-01-03,103.50\r\n2024-01-04,104.25\r\n"
    )
    assert btc_csv.stat().st_mode & 0o777 == 0o640
    assert [p.name for p in tmp_path.iterdir()] == ["btc_daily.csv"]  # no temp file left behind


def test_failed_write_keeps_the_original_file(tmp_path: Path, monkeypatch):
    btc_csv = tmp_path / "btc_daily.csv"
    btc_csv.write_text("Date,Close\n2024-01-01,100.0\n")
    monkeypatch.setattr(data_updater.os, "replace", MagicMock(side_effect=OSError(28, "No space left")))
    with pytest.raises(OSError):
        data_updater.append_btc_rows(btc_csv, [("2024-01-02", 102.0)])
    assert btc_csv.read_text() == "Date,Close\n2024-01-01,100.0\n"
    assert [p.name for p in tmp_path.iterdir()] == ["btc_daily.csv"]


def test_write_falls_back_when_the_directory_is_read_only(tmp_path: Path, monkeypatch):
    btc_csv = tmp_path / "btc_daily.csv"
    btc_csv.write_text("Date,Close\n2024-01-01,100.0\n")
    monkeypatch.setattr(data_updater.tempfile, "mkstemp", MagicMock(side_effect=OSError(30, "Read-only")))
    assert data_updater.append_btc_rows(btc_csv, [("2024-01-02", 102.0)]) == 1
    assert data_updater.read_btc_dates(btc_csv) == ["2024-01-01", "2024-01-02"]


def _run(tmp_path: Path, **kwargs):
    btc_csv = tmp_path / "btc_daily.csv"
    if not btc_csv.exists():
        btc_csv.write_text("Date,Close\n2024-01-01,100.0\n2024-01-02,101.0\n")
    return data_updater.run_update(
        btc_csv_path=btc_csv, assets_csv_path=tmp_path / "assets_daily.csv", backfill_btc=False, **kwargs
    )


@patch.object(data_updater, "trigger_correlations_reload", return_value=True)
@patch.object(data_updater, "trigger_refit", return_value="2024-01-02")
@patch.object(data_updater, "update_assets_csv", side_effect=RuntimeError("Yahoo down"))
@patch.object(data_updater, "update_btc_csv")
def test_asset_failure_does_not_block_the_bitcoin_refit(mock_btc, _assets, mock_refit, _corr, tmp_path: Path):
    mock_btc.return_value = data_updater.BtcUpdateResult(rows_added=1, duplicates_removed=0)
    summary = _run(tmp_path)
    mock_refit.assert_called_once()
    assert summary.refit_date == "2024-01-02"
    assert summary.assets is None
    assert summary.errors == ["Asset update failed: Yahoo down"]


@pytest.mark.parametrize("served, refits", [("2024-01-01", 1), ("2024-01-02", 0), (None, 1)])
@patch.object(data_updater, "trigger_correlations_reload", return_value=True)
@patch.object(data_updater, "trigger_refit", return_value="2024-01-02")
@patch.object(data_updater, "update_assets_csv")
@patch.object(data_updater, "update_btc_csv")
def test_missed_refit_is_retried_on_the_next_run(
    mock_btc, _assets, mock_refit, _corr, served, refits, tmp_path: Path
):
    """No new rows, but the backend still serves an older close than the CSV holds."""
    mock_btc.return_value = data_updater.BtcUpdateResult(rows_added=0, duplicates_removed=0)
    session = MagicMock()
    session.get.return_value.json.return_value = {"data_end_date": served}
    summary = _run(tmp_path, session=session)
    assert mock_refit.call_count == refits
    assert summary.refit_attempted is bool(refits)


def test_admin_key_is_sent_only_when_configured(monkeypatch):
    session = MagicMock()
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    data_updater.trigger_refit("http://127.0.0.1:8000", session=session)
    assert session.post.call_args.kwargs["headers"] == {}

    monkeypatch.setenv("ADMIN_API_KEY", "secret")
    data_updater.trigger_refit("http://127.0.0.1:8000", session=session)
    assert session.post.call_args.kwargs["headers"] == {"X-API-Key": "secret"}
    data_updater.trigger_correlations_reload("http://127.0.0.1:8000", session=session)
    assert session.post.call_args.kwargs["headers"] == {"X-API-Key": "secret"}


@pytest.mark.parametrize("btc_ok, assets_ok, exit_code", [(True, False, 0), (False, True, 1), (True, True, 0)])
def test_cli_exit_code_depends_on_the_bitcoin_source(btc_ok, assets_ok, exit_code, monkeypatch, capsys):
    summary = data_updater.DataUpdateSummary(
        backfill=data_updater.BtcBackfillResult(0),
        btc=data_updater.BtcUpdateResult(1, 0) if btc_ok else None,
        assets=data_updater.AssetsUpdateResult(1, "2024-01-01", "2024-01-02") if assets_ok else None,
        refit_date=None,
        correlations_reloaded=False,
        errors=[] if btc_ok and assets_ok else ["a source failed"],
    )
    monkeypatch.setattr(update_data, "run_update", lambda **_kwargs: summary)
    monkeypatch.setattr(sys, "argv", ["update_data.py", "--no-refit", "--no-sense-check"])
    assert update_data.main() == exit_code
    assert ("a source failed" in capsys.readouterr().out) is not (btc_ok and assets_ok)
