"""
Lightweight API smoke / contract tests.

These tests start the FastAPI app in-memory using TestClient.
They verify that the main endpoints return reasonable data structures.

Run with backend running or standalone:
    pytest backend/tests/test_api_smoke.py -q
"""

import pytest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from fastapi.testclient import TestClient

# Import the app
from backend.main import app

client = TestClient(app)


def test_health_endpoint():
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert "status" in data
    assert "data_end_date" in data or data.get("status") == "ok"
    if data.get("data_start_date"):
        assert data["data_start_date"] <= "2010-07-18"
        assert data["data_end_date"] >= data["data_start_date"]


def test_current_endpoint_returns_position_and_quantile():
    """Contract test for /current (Time Spent Below Quantile card + position fields)."""
    response = client.get("/current")
    assert response.status_code == 200
    data = response.json()

    assert "meta" in data
    assert "position" in data
    assert "time_below_quantile" in data
    assert "analog_projections" not in data
    assert "note" in data

    pos = data["position"]
    assert "actual_price" in pos and pos["actual_price"] > 0
    assert "quantile" in pos and 0.0 <= pos["quantile"] <= 1.0
    assert "quantile_label" in pos and pos["quantile_label"].startswith(("Q", "below Q1"))
    assert "deviation_pct" in pos
    assert "model_q50" in pos
    assert data["meta"].get("ref_days") is not None

    tbq = data["time_below_quantile"]
    assert tbq is not None
    assert "current_quantile" in tbq and 0.0 <= tbq["current_quantile"] <= 1.0
    assert tbq["current_quantile"] == pos["quantile"]
    assert tbq["quantile_label"] == pos["quantile_label"]
    assert "time_below_pct" in tbq and 0.0 <= tbq["time_below_pct"] <= 100.0
    assert "days_at_or_below" in tbq and tbq["days_at_or_below"] <= tbq["total_days"]
    assert tbq["total_days"] > 1000
    assert tbq.get("since_date")
    assert tbq["since_date"] <= tbq.get("data_end_date", "9999-12-31")
    assert abs(tbq["time_below_pct"] - (tbq["days_at_or_below"] / tbq["total_days"] * 100)) < 0.15

def test_current_endpoint_include_analogs():
    """Analog projections are opt-in via include_analogs=true."""
    response = client.get("/current?include_analogs=true")
    assert response.status_code == 200
    data = response.json()
    assert "analog_projections" in data
    ap = data["analog_projections"]
    if ap:
        assert "horizons" in ap
        assert "0" in ap["horizons"]
        h0 = ap["horizons"]["0"]
        assert h0.get("median_mult") is not None or h0.get("scaled_median") is not None


def test_curves_endpoint_returns_expected_structure():
    """Basic contract test for the main curves endpoint."""
    response = client.get("/curves?start_days=6000&end_days=6500&step=50&quantiles=0.5")
    assert response.status_code == 200

    data = response.json()
    assert "curves" in data
    assert "meta" in data
    assert 0.5 in data["curves"] or "0.5" in data["curves"]

    # Check that we got some points
    central = data["curves"].get(0.5) or data["curves"].get("0.5")
    assert isinstance(central, list)
    assert len(central) > 0
    assert "x" in central[0]
    assert "y" in central[0]


def test_curves_with_multiple_quantiles():
    response = client.get(
        "/curves?start_days=6000&end_days=7000&step=100&quantiles=0.25&quantiles=0.5&quantiles=0.75&parallel=true"
    )
    assert response.status_code == 200
    data = response.json()
    curves = data["curves"]

    # Should have the three quantiles
    for q in [0.25, 0.5, 0.75]:
        key = str(q)
        assert key in curves or q in curves


def test_curves_with_extreme_quantiles():
    """Analyst-style quantiles (Q99, Q1) via empirical residual offsets."""
    response = client.get(
        "/curves?start_days=6000&end_days=7000&step=50"
        "&quantiles=0.99&quantiles=0.01&parallel=true"
    )
    assert response.status_code == 200
    curves = response.json()["curves"]
    assert 0.99 in curves or "0.99" in curves
    assert 0.01 in curves or "0.01" in curves


def test_historical_endpoint():
    response = client.get("/historical?start_days=6000&end_days=6100&step=7")
    assert response.status_code == 200
    data = response.json()
    assert "points" in data
    assert isinstance(data["points"], list)


def test_conditional_returns_endpoint():
    """Contract test for the conditional forward returns card."""
    response = client.get("/conditional-returns?horizons=91&horizons=183&horizons=365&horizons=730")
    assert response.status_code == 200
    data = response.json()
    assert "meta" in data
    assert "current" in data
    assert "buckets" in data
    assert len(data["buckets"]) == 4
    assert "quantile" in data["current"]
    assert 0.0 <= data["current"]["quantile"] <= 1.0
    assert data["current"]["bucket_key"] is not None

    current_row = [b for b in data["buckets"] if b.get("is_current")]
    assert len(current_row) == 1
    assert current_row[0]["key"] == data["current"]["bucket_key"]

    # Rank should match /current position (same underlying model method).
    pos = client.get("/current").json()["position"]
    assert data["current"]["quantile"] == pos["quantile"]
    assert data["current"]["quantile_label"] == pos["quantile_label"]

    for bucket in data["buckets"]:
        assert "horizons" in bucket
        for key in ["91", "183", "365", "730"]:
            assert key in bucket["horizons"]
            h = bucket["horizons"][key]
            assert "median_return" in h
            assert "p25_return" in h
            assert "p75_return" in h
            assert "hit_rate" in h
            assert "count" in h
            if h["count"] > 0:
                assert h["median_return"] is not None
                assert 0.0 <= h["hit_rate"] <= 1.0


def test_stats_endpoint_returns_fit_summary():
    """Fit diagnostics for the Strengthening Power Law card and analysis."""
    response = client.get("/stats")
    assert response.status_code == 200
    data = response.json()
    assert "fit" in data
    assert "stability" in data
    assert "meta" in data
    fit = data["fit"]
    assert "beta" in fit
    assert "ols_r2" in fit
    assert "correlation" in fit
    assert "current_deviation_pct" in fit
    expanding = data["stability"].get("expanding_window", [])
    assert len(expanding) >= 50
    first, last = expanding[0], expanding[-1]
    for key in ("x", "date", "beta", "ols_r2", "n"):
        assert key in first
        assert key in last
    assert [p["x"] for p in expanding] == sorted(p["x"] for p in expanding)
    assert abs(last["ols_r2"] - fit["ols_r2"]) < 0.01
    assert data["meta"]["expanding_window_step_days"] == 30


def test_stats_endpoint_includes_falsifiability_suite():
    """Santostasi §10 F1–F5 + reactive OOS & Q1 floor checks F6–F7."""
    response = client.get("/stats")
    assert response.status_code == 200
    data = response.json()
    fb = data.get("falsifiability")
    assert fb is not None
    assert fb["overall"] in ("pass", "watch", "fail")
    assert "tests" in fb
    assert len(fb["tests"]) == 7
    ids = [t["id"] for t in fb["tests"]]
    assert ids == ["F1", "F2", "F3", "F4", "F5", "F6", "F7"]

    by_id = {t["id"]: t for t in fb["tests"]}
    assert by_id["F1"]["status"] in ("pass", "fail")
    assert by_id["F3"]["status"] in ("pass", "fail")
    assert by_id["F5"]["status"] in ("pass", "fail")
    assert by_id["F6"]["status"] in ("pass", "watch", "fail")
    assert by_id["F7"]["status"] in ("pass", "watch", "fail")
    assert by_id["F2"]["status"] == "unmonitored"
    assert by_id["F4"]["status"] == "unmonitored"

    # Live price history should not hard-fail the power law on monitored tests.
    assert fb["all_monitored_pass"] is True
    assert fb["overall"] in ("pass", "watch")
    assert fb["failed_ids"] == []

    f1 = by_id["F1"]
    assert f1["detail"]["floor_price_today"] is not None
    assert f1["detail"]["floor_price_today"] > 0
    assert f1["metric_value"] is not None

    f3 = by_id["F3"]
    assert 5.0 <= f3["metric_value"] <= 7.0

    f5 = by_id["F5"]
    assert f5["metric_value"] >= 0.80
    assert f5["detail"]["method"] == "expanding_window_ols"
    assert len(fb.get("rolling_r2_3y_diagnostic") or []) > 10


def test_refit_requires_admin_key_when_configured(monkeypatch):
    """POST /refit rejects missing/wrong keys when ADMIN_API_KEY is set."""
    monkeypatch.setenv("ADMIN_API_KEY", "test-secret-token")
    assert client.post("/refit").status_code == 401
    assert client.post("/refit", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.post("/correlations/reload").status_code == 401


def test_monte_carlo_calibration_endpoint():
    response = client.get("/monte-carlo/calibration")
    assert response.status_code == 200
    data = response.json()
    assert data["meta"]["mode"] == "ou"
    assert data["current"]["price"] > 0
    assert data["ou"]["sigma"] > 0
    assert data["ou"]["defaults"]["half_life_months"] == 10
    assert data["ou"]["defaults"]["n_paths"] == 250
    assert len(data["history"]["points"]) > 200
    assert len(data["residual_series"]["values"]) > 1000


def test_monte_carlo_simulate_endpoint():
    response = client.post(
        "/monte-carlo/simulate",
        json={"horizon_days": 365, "n_paths": 30, "seed": 1},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["mode"] == "ou"
    assert data["median"][0] == pytest.approx(data["current"]["price"], rel=1e-3)
    assert data["q10"][-1] <= data["q90"][-1]


def test_correlations_endpoint():
    response = client.get("/correlations?window=90&step=7")
    assert response.status_code == 200
    data = response.json()
    assert "meta" in data
    assert "current" in data
    assert "series" in data
    assert len(data["current"]) == 4
    assert "stocks" in data["series"]
    meta = data["meta"]
    assert meta["observations"] > 3000
    assert meta["start_date"] < "2012-01-01"
    for row in data["current"]:
        assert "windows" in row
        assert "90" in row["windows"]
    for pts in data["series"].values():
        assert len(pts) > 100


def test_floor_endpoint():
    response = client.get("/floor")
    assert response.status_code == 200
    data = response.json()
    assert data["quantile"] == 0.01
    assert data["today"]["floor"] > 0
    assert data["all_history"]["closes_below"] >= 0
    assert len(data["ratio_series"]) > 100
    assert len(data["closest_approaches"]) >= 5

    pos = client.get("/current").json()["position"]
    assert pos["floor_q1"] > 0
    assert "floor_gap_pct" in pos


def test_curves_floor_quantile_not_decayed():
    """/curves returns a Q1 floor at a constant ratio to Q50 in the projection."""
    ref = client.get("/current").json()["meta"]["ref_days"]
    data = client.get(
        f"/curves?start_days={ref}&end_days={ref + 3650}&step=3650&quantiles=0.01&quantiles=0.5"
    ).json()["curves"]
    first = data["0.01"][0]["y"] / data["0.5"][0]["y"]
    last = data["0.01"][-1]["y"] / data["0.5"][-1]["y"]
    assert abs(first - last) < 1e-3
