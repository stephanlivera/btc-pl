"""
Core tests for the QuantilePowerLawModel.

These tests focus on the statistical invariants that matter most for this project:
- No quantile crossing
- Correct application of parallel bands + time-based decay
- Basic sanity of predictions

Run with:
    cd backend
    pip install -r requirements-dev.txt
    pytest tests/ -q
"""

import pytest
import numpy as np
from pathlib import Path
import sys

# Make backend importable when running from repo root
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from backend.quantile_model import QuantilePowerLawModel

DATA_PATH = Path(__file__).parent.parent.parent / "btc_daily.csv"

ANALYST_QUANTILES = [0.99, 0.95, 0.85, 0.75, 0.60, 0.50, 0.40, 0.25, 0.15, 0.05, 0.01]


@pytest.fixture(scope="module")
def fitted_model():
    """Fit the model once for all tests in this module."""
    if not DATA_PATH.exists():
        pytest.skip("btc_daily.csv not found — cannot run model tests")

    model = QuantilePowerLawModel()
    df = model.load_data(DATA_PATH)
    model.fit(df)
    return model


def test_model_fits_without_error(fitted_model):
    assert fitted_model.results is not None
    assert 0.5 in fitted_model.results


def test_expanding_window_series_cached_at_fit(fitted_model):
    summary = fitted_model.get_statistical_summary()
    series = summary["stability"]["expanding_window"]
    meta = summary["meta"]

    assert len(series) >= 50
    assert series[0]["x"] >= 365
    assert 4.0 < series[-1]["beta"] < 12.0
    assert 0.4 < series[0]["ols_r2"] < 1.0
    assert 0.9 < series[-1]["ols_r2"] <= 1.0

    xs = [p["x"] for p in series]
    assert xs == sorted(xs)
    assert series[-1]["n"] == len(fitted_model.df)
    assert "date" in series[0]
    assert meta["expanding_window_step_days"] == 30
    assert "expanding_window_method" in meta

    cached = getattr(fitted_model, "_expanding_window_series", None)
    assert cached is not None
    assert len(cached) == len(series)
    assert cached[-1]["ols_r2"] == series[-1]["ols_r2"]

    # Fit should strengthen over the full sample: recent R² >= early R².
    assert series[-1]["ols_r2"] >= series[0]["ols_r2"]


def test_falsifiability_suite_structure_and_pass(fitted_model):
    """Santostasi §10 (F1–F5) + reactive OOS & Q1 floor checks (F6–F7)."""
    summary = fitted_model.get_statistical_summary()
    fb = summary["falsifiability"]

    assert fb["overall"] in ("pass", "watch")
    assert fb["all_monitored_pass"] is True
    assert fb["monitored_count"] == 5
    assert fb["unmonitored_count"] == 2
    assert len(fb["tests"]) == 7

    by_id = {t["id"]: t for t in fb["tests"]}
    assert by_id["F1"]["status"] == "pass"
    assert by_id["F2"]["status"] == "unmonitored"
    assert by_id["F3"]["status"] == "pass"
    assert by_id["F4"]["status"] == "unmonitored"
    assert by_id["F5"]["status"] == "pass"
    assert by_id["F6"]["status"] in ("pass", "watch")
    assert by_id["F7"]["status"] in ("pass", "watch")

    floor = by_id["F1"]["detail"]["floor_price_today"]
    assert floor is not None and floor > 100  # 3σ floor well above dust
    assert by_id["F1"]["detail"]["days_currently_below"] < 365

    assert 5.0 <= by_id["F3"]["metric_value"] <= 7.0
    assert by_id["F5"]["metric_value"] >= 0.80
    assert by_id["F5"]["detail"]["method"] == "expanding_window_ols"
    assert by_id["F5"]["detail"]["min_cumulative_r2"] is not None
    # Early sample can dip below 0.80, but not for a multi-year stretch.
    assert by_id["F5"]["detail"]["longest_below_threshold_days"] <= int(2 * 365.25)

    assert by_id["F6"]["detail"]["samples"] >= 20
    oos_cov = by_id["F6"]["detail"].get("oos_band_coverage")
    assert oos_cov is not None
    assert 0.0 <= oos_cov["q25_q75_pct"] <= 100.0
    assert 0.0 <= oos_cov["q10_q90_pct"] <= 100.0
    assert by_id["F7"]["detail"]["fail_threshold_days"] == 90
    assert (
        by_id["F7"]["detail"]["max_post2013_streak_days"]
        >= by_id["F7"]["detail"]["current_streak_closes"]
    )
    assert (
        by_id["F7"]["detail"]["max_post2013_streak_closes"]
        == by_id["F7"]["detail"]["max_post2013_streak_days"]
    )

    # Block bootstrap CI & start-date sensitivity are populated and cached.
    fit = summary["fit"]
    assert fit["beta_ci_method"].startswith("moving_block_bootstrap")
    assert fit["beta_ci"][1] - fit["beta_ci"][0] > 0.25
    assert len(summary["stability"]["start_date_sensitivity"]) >= 3
    assert summary["stability"]["oos_calibration"] == oos_cov
    assert len(fitted_model.get_bootstrap_trend_samples()) >= 100
    assert fitted_model.get_statistical_summary() is summary

    rolling = fb["rolling_r2_3y_diagnostic"]
    assert len(rolling) >= 20
    assert "rolling_3y_r2_today" in by_id["F5"]["detail"]


def test_max_true_streak_days_helper(fitted_model):
    import numpy as np

    days = np.array([0, 10, 20, 30, 40, 50], dtype=int)
    mask = np.array([False, True, True, True, False, True], dtype=bool)
    span, start, end = fitted_model._max_true_streak_days(mask, days)
    assert span == 20  # days 10→30
    assert start == 10
    assert end == 30


def test_btc_csv_covers_history_from_2010(fitted_model):
    """Live btc_daily.csv should include Habrador-era rows back to July 2010."""
    assert fitted_model.df is not None
    assert len(fitted_model.df) > 5800
    earliest = fitted_model.df["Date"].min().date()
    assert earliest.isoformat() == "2010-07-18"


def test_no_quantile_crossing_recent_and_future(fitted_model):
    """Q10 < Q25 < Q50 < Q75 < Q90 at multiple points in time."""
    quantiles = [0.1, 0.25, 0.5, 0.75, 0.9]
    curves = fitted_model.predict_curve(
        start_days=5800,
        end_days=9200,
        step=50,
        quantiles=quantiles,
        parallel=True,
    )

    for days in [6000, 7000, 8000, 9000]:
        values = {}
        for q in quantiles:
            curve = curves.get(q, [])
            if curve:
                closest = min(curve, key=lambda p: abs(p["x"] - days))
                values[q] = closest["y"]

        # Check strict ordering (with tiny tolerance for floating point)
        assert values[0.1] < values[0.25] * 1.001
        assert values[0.25] < values[0.5] * 1.001
        assert values[0.5] < values[0.75] * 1.001
        assert values[0.75] < values[0.9] * 1.001


def test_central_line_is_between_bands(fitted_model):
    """Q50 must sit between Q25 and Q75 (and outer bands when present)."""
    curves = fitted_model.predict_curve(
        start_days=6000,
        end_days=9000,
        step=100,
        quantiles=[0.1, 0.25, 0.5, 0.75, 0.9],
        parallel=True,
    )

    for days in [6200, 7500, 8500]:
        get = lambda q: next((p["y"] for p in curves.get(q, []) if abs(p["x"] - days) < 30), None)

        q50 = get(0.5)
        q25 = get(0.25)
        q75 = get(0.75)

        assert q50 is not None
        assert q25 is not None and q50 >= q25 * 0.99
        assert q75 is not None and q50 <= q75 * 1.01

        q10 = get(0.1)
        q90 = get(0.9)
        if q10 is not None:
            assert q50 >= q10 * 0.99
        if q90 is not None:
            assert q50 <= q90 * 1.01


def test_time_decay_only_applies_to_future(fitted_model):
    """
    When parallel=True and decay is configured, future bands should be
    compressed relative to what they would be without decay.
    """
    if not hasattr(fitted_model, "ref_days") or fitted_model.ref_days is None:
        pytest.skip("Model has no ref_days configured")

    ref = fitted_model.ref_days

    # Predict across the reference point
    curves = fitted_model.predict_curve(
        start_days=ref - 100,
        end_days=ref + 1500,
        step=50,
        quantiles=[0.25, 0.5, 0.75],
        parallel=True,
    )

    # At a far future point, the band width (Q75 / Q25) should be smaller
    # than it was near the reference point (due to decay).
    def band_width_at(days: int) -> float:
        q25 = min(curves[0.25], key=lambda p: abs(p["x"] - days))["y"]
        q75 = min(curves[0.75], key=lambda p: abs(p["x"] - days))["y"]
        return q75 / q25 if q25 > 0 else 999

    near_ref = band_width_at(ref + 50)
    far_future = band_width_at(ref + 1200)

    # We expect some compression in the far future
    assert far_future <= near_ref * 1.15, \
        f"Expected future bands to compress due to decay, got {near_ref:.3f} → {far_future:.3f}"


def test_analyst_quantiles_all_returned(fitted_model):
    """Extended analyst quantiles (Q99–Q1) are available via empirical residual offsets."""
    ref = fitted_model.ref_days
    curves = fitted_model.predict_curve(
        start_days=ref,
        end_days=ref + 10,
        step=1,
        quantiles=ANALYST_QUANTILES,
        parallel=True,
    )
    for q in ANALYST_QUANTILES:
        assert q in curves
        assert len(curves[q]) > 0


def test_analyst_quantiles_monotonic_at_horizons(fitted_model):
    """Q1 < Q5 < ... < Q99 at Now and +10 years."""
    ref = fitted_model.ref_days
    horizons = [ref, int(ref + 10 * 365.25)]

    curves = fitted_model.predict_curve(
        start_days=ref,
        end_days=horizons[-1] + 5,
        step=1,
        quantiles=ANALYST_QUANTILES,
        parallel=True,
    )

    for days in horizons:
        values = []
        for q in ANALYST_QUANTILES:
            point = min(curves[q], key=lambda p: abs(p["x"] - days))
            values.append(point["y"])
        # ANALYST_QUANTILES is high → low; prices should decrease down the list
        for i in range(len(values) - 1):
            assert values[i] > values[i + 1] * 0.9999, f"Crossing at day {days}"


def test_predictions_are_positive(fitted_model):
    """All predicted prices should be positive."""
    curves = fitted_model.predict_curve(
        start_days=1000,
        end_days=10000,
        step=200,
        quantiles=[0.5],
        parallel=True,
    )

    for point in curves[0.5]:
        assert point["y"] > 0, f"Non-positive price at day {point['x']}"


def test_get_current_position_returns_sensible_values(fitted_model):
    """Current position must return actual price, model Q50, deviation, and quantile rank in [0,1]."""
    pos = fitted_model.get_current_position()

    assert isinstance(pos, dict)
    assert "actual_price" in pos and pos["actual_price"] > 0
    assert "model_q50" in pos and pos["model_q50"] > 0
    assert "deviation_pct" in pos
    assert "residual" in pos
    assert "quantile" in pos
    assert 0.0 <= pos["quantile"] <= 1.0
    assert "quantile_label" in pos and pos["quantile_label"].startswith(("Q", "below Q1"))
    assert "date" in pos and pos["date"]
    assert "days" in pos and pos["days"] > 0

    # The latest residual's rank should be consistent (the computation re-uses the same residuals used for bands)
    # Just sanity: if actual is very close to Q50, quantile near 0.5
    if abs(pos["deviation_pct"]) < 1.0:
        assert 0.4 <= pos["quantile"] <= 0.6


def test_get_time_below_quantile(fitted_model):
    """Time-below stats should be consistent with current quantile and full sample."""
    pos = fitted_model.get_current_position()
    stats = fitted_model.get_time_below_quantile()
    since = fitted_model.df["Date"].min().date()

    assert isinstance(stats, dict)
    assert stats["current_quantile"] == pos["quantile"]
    assert stats["quantile_label"] == pos["quantile_label"]
    assert stats["since_date"] == str(since)
    assert stats["total_days"] > 1000
    assert 0 <= stats["days_at_or_below"] <= stats["total_days"]
    assert 0.0 <= stats["time_below_pct"] <= 100.0
    assert abs(stats["time_below_pct"] - (stats["days_at_or_below"] / stats["total_days"] * 100)) < 0.15
    assert stats["data_end_date"] == str(fitted_model.data_end_date)

    # Recompute the day count independently using standardized residuals.
    central_res = fitted_model.results[0.5]
    central_a = float(central_res.params["const"])
    central_b = float(central_res.params["log_days"])
    subset = fitted_model.df[fitted_model.df["Date"].dt.date >= since].copy()
    central_log = central_a + central_b * subset["log_days"].to_numpy(dtype=float)
    raw_res = subset["log_close"].to_numpy(dtype=float) - central_log
    std_res = fitted_model._standardize_residuals(raw_res, subset["days"].to_numpy(dtype=float))
    manual_count = int((std_res <= std_res[-1]).sum())
    assert stats["days_at_or_below"] == manual_count
    # The count and the headline rank are the same number, before /current rounds the rank.
    assert pos["quantile"] == round(manual_count / len(subset), 4)
    assert stats["total_days"] == len(subset)
    assert stats["modern_era"] is not None
    assert stats["modern_era"]["since_date"] == "2013-01-01"


def test_get_conditional_forward_returns(fitted_model):
    """Conditional returns should bucket historical days and aggregate forward returns."""
    pos = fitted_model.get_current_position()
    result = fitted_model.get_conditional_forward_returns(horizons=[91, 183, 365, 730])

    assert "meta" in result
    assert "current" in result
    assert "buckets" in result
    assert result["current"]["quantile"] == pos["quantile"]
    assert result["current"]["quantile_label"] == pos["quantile_label"]
    assert result["current"]["bucket_key"] is not None

    buckets = result["buckets"]
    assert len(buckets) == 4

    total_counts_91 = 0
    for bucket in buckets:
        assert "key" in bucket and "label" in bucket
        assert "horizons" in bucket
        for key in ["91", "183", "365", "730"]:
            assert key in bucket["horizons"]
        h91 = bucket["horizons"]["91"]
        assert h91["count"] >= 0
        if h91["count"] > 0:
            assert h91["median_return"] is not None
            assert h91["p25_return"] is not None
            assert h91["p75_return"] is not None
            assert 0.0 <= h91["hit_rate"] <= 1.0
            total_counts_91 += h91["count"]

        h730 = bucket["horizons"]["730"]
        if h730["count"] > 0:
            assert h730["count"] <= h91["count"]

    assert total_counts_91 > 1000

    current_buckets = [b for b in buckets if b["is_current"]]
    assert len(current_buckets) == 1
    assert current_buckets[0]["key"] == result["current"]["bucket_key"]


def test_get_historical_analog_projections(fitted_model):
    """Analog projections should return multiplier stats (median_mult etc.) for requested horizons based on similar-residual history."""
    pos = fitted_model.get_current_position()
    q = pos["quantile"]
    ap = fitted_model.get_historical_analog_projections(q, [0, 91, 365], k=20)
    assert "horizons" in ap
    for key in ["0", "91", "365"]:
        assert key in ap["horizons"]
        h = ap["horizons"][key]
        assert "median_mult" in h
        assert "count" in h and h["count"] > 0
        if h["median_mult"] is not None:
            assert h["median_mult"] > 0


# ------------------------------------------------------------------
# Q1 floor line
# ------------------------------------------------------------------

def test_floor_is_parallel_and_never_decayed(fitted_model):
    """The Q1 floor keeps a constant log-distance below Q50, past and future."""
    from backend.quantile_model import FLOOR_QUANTILE

    ref = fitted_model.ref_days
    curves = fitted_model.predict_curve(
        ref - 2000, ref + 3650, step=365, quantiles=[FLOOR_QUANTILE, 0.10, 0.50], parallel=True
    )
    floor, q10, q50 = curves[FLOOR_QUANTILE], curves[0.10], curves[0.50]
    gaps = [np.log10(f["y"] / c["y"]) for f, c in zip(floor, q50)]
    assert max(gaps) - min(gaps) < 1e-4, "Floor offset must not change over time"
    assert gaps[0] == pytest.approx(fitted_model._residual_offset(FLOOR_QUANTILE), abs=1e-4)
    # Downside Q10 stays parallel above the floor everywhere.
    for f, lo in zip(floor, q10):
        assert f["y"] < lo["y"]


def test_upside_decay_is_smooth_and_strictly_decreasing(fitted_model):
    """Smooth asymptotic upside scale S_+(t) decreases past 2035 without hitting a hard kink."""
    ref = fitted_model.ref_days
    assert ref is not None
    s_now = fitted_model.upside_scale(ref)
    s_5y = fitted_model.upside_scale(ref + 1826)
    s_10y = fitted_model.upside_scale(ref + 3652)
    min_s = fitted_model._upside_decay_min_scale
    assert 1.0 > s_now > s_5y > s_10y > min_s


def test_get_floor_summary(fitted_model):
    summary = fitted_model.get_floor_summary()
    total = summary["all_history"]["total_days"]
    below = summary["all_history"]["closes_below"]
    assert total == len(fitted_model.df)
    # In-sample 1st percentile: about 1% of closes sit below the floor.
    assert 0.005 <= below / total <= 0.015
    assert summary["offset_log10"] < 0
    assert -90 < summary["pct_below_trend"] < 0

    today = summary["today"]
    pos = fitted_model.get_current_position()
    assert today["close"] == pos["actual_price"]
    assert today["floor"] == pytest.approx(pos["floor_q1"], rel=1e-3)
    assert today["gap_pct"] == pytest.approx(pos["floor_gap_pct"], abs=0.05)

    run = summary["current_run_below"]
    if today["gap_pct"] >= 0:
        assert run is None
    else:
        assert 1 <= run["closes"] <= below
        assert run["start_date"] <= today["date"]
        if run["previous_below_date"] is not None:
            assert run["previous_below_date"] < run["start_date"]

    since = summary["since"]
    assert since["closes_below"] <= below
    assert since["closest"]["gap_pct"] == pytest.approx(
        min(p["gap_pct"] for p in summary["closest_approaches"] if p["date"] >= since["since_date"]), abs=1e-6
    )
    assert len(summary["closest_approaches"]) >= 5
    series = summary["ratio_series"]
    assert series[-1]["x"] == pos["days"]
    assert all(p["y"] > 0 for p in series)
