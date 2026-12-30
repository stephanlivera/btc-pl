"""Admin access, request bounds, atomic refit and error-detail tests for the public API."""

import threading

import pytest
from fastapi.testclient import TestClient

from backend import main
from backend.asset_correlations import AssetCorrelationModel
from backend.bounded_cache import BoundedCache
from backend.quantile_model import position_label

client = TestClient(main.app)


@pytest.fixture
def restore_model(monkeypatch):
    """Put the session-wide model back after a test swaps it."""
    monkeypatch.setattr(main, "model", main.model)


@pytest.fixture
def no_admin_env(monkeypatch):
    for name in ("ADMIN_API_KEY", "RENDER", "VERCEL_ENV"):
        monkeypatch.delenv(name, raising=False)


# --- Admin routes ---


def test_direct_refit_without_key_still_works(no_admin_env, restore_model):
    """The daily updater calls 127.0.0.1 directly, without a key or proxy headers."""
    old = main.model
    res = client.post("/refit")
    assert res.status_code == 200
    assert res.json()["data_end_date"] == str(old.data_end_date)
    assert main.model is not old and main.model.results


@pytest.mark.parametrize("header", ["X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded"])
@pytest.mark.parametrize("path", ["/refit", "/correlations/reload"])
def test_proxied_admin_calls_need_a_key(no_admin_env, monkeypatch, path, header):
    assert client.post(path, headers={header: "203.0.113.9"}).status_code == 403
    monkeypatch.setenv("ADMIN_API_KEY", "secret")
    assert client.post(path, headers={header: "203.0.113.9"}).status_code == 401


def test_proxied_admin_call_with_key_is_accepted(monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", "secret")
    headers = {"X-Forwarded-For": "203.0.113.9", "X-API-Key": "secret"}
    assert client.post("/correlations/reload", headers=headers).status_code == 200


# --- Atomic refit ---


def test_failed_refit_keeps_the_old_model_and_hides_paths(no_admin_env, restore_model, monkeypatch, tmp_path):
    old = main.model
    monkeypatch.setattr(main, "DATA_PATH", tmp_path / "missing.csv")
    res = client.post("/refit")
    assert res.status_code == 500
    assert str(tmp_path) not in res.text
    assert main.model is old
    assert client.get("/current").status_code == 200


def test_requests_during_a_refit_see_the_old_model(no_admin_env, restore_model, monkeypatch):
    fitting, finish = threading.Event(), threading.Event()
    real_fit = main.QuantilePowerLawModel.fit

    def slow_fit(self, df):
        fitting.set()
        assert finish.wait(10)
        real_fit(self, df)

    monkeypatch.setattr(main.QuantilePowerLawModel, "fit", slow_fit)
    before = client.get("/current").json()
    refit = threading.Thread(target=lambda: client.post("/refit"))
    refit.start()
    try:
        assert fitting.wait(10)
        assert client.get("/current").json() == before
        assert client.get("/health").json()["status"] == "ok"
    finally:
        finish.set()
        refit.join(20)


def test_failed_correlation_reload_keeps_the_old_data(tmp_path):
    corr = AssetCorrelationModel(assets_path=main.ASSETS_PATH, btc_path=main.DATA_PATH)
    summary = corr.get_summary()
    corr.assets_path = tmp_path / "missing.csv"
    with pytest.raises(FileNotFoundError):
        corr.reload()
    assert corr.get_summary() == summary


# --- Request bounds ---


@pytest.mark.parametrize(
    "url",
    [
        "/curves?start_days=1&end_days=999999999",
        "/curves?start_days=-5&end_days=100",
        "/curves?start_days=1&end_days=100&step=0",
        "/curves?start_days=1&end_days=100&" + "&".join(f"quantiles=0.{i}" for i in range(10, 21)),
        "/historical?start_days=-1&end_days=100",
        "/historical?start_days=0&end_days=100&step=0",
        "/correlations?window=4",
        "/correlations?window=100000",
        "/correlations?step=0",
        "/conditional-returns?horizons=0",
        "/conditional-returns?" + "&".join(f"horizons={i}" for i in range(1, 10)),
    ],
)
def test_out_of_range_requests_are_rejected(url):
    assert client.get(url).status_code == 422


@pytest.mark.parametrize(
    "url",
    [
        # Chart "All" range, year-end table fallback, verdict rail, shared history, correlation windows.
        "/curves?start_days=800&end_days=9858&step=7&quantiles=0.01&quantiles=0.1&quantiles=0.25&quantiles=0.5&quantiles=0.75&quantiles=0.9&parallel=true",
        "/curves?start_days=6471&end_days=10319&step=1&quantiles=0.01&quantiles=0.1&quantiles=0.25&quantiles=0.5&quantiles=0.75&quantiles=0.9&parallel=true",
        "/curves?start_days=6569&end_days=6569&step=1&quantiles=0.01&quantiles=0.1&quantiles=0.25&quantiles=0.5&quantiles=0.75&quantiles=0.9&quantiles=0.99&parallel=true",
        "/historical?start_days=0&end_days=6569&step=1&format=compact&v=2026-12-29",
        "/correlations?window=30&step=7",
        "/correlations?window=90&step=7",
        "/correlations?window=180&step=7",
        "/correlations?window=252&step=7&v=2026-12-29",
    ],
)
def test_every_ui_request_is_within_bounds(url):
    assert client.get(url).status_code == 200


def test_simulation_work_and_concurrency_are_capped():
    assert client.post("/monte-carlo/simulate", json={"horizon_days": 5479, "n_paths": 2000}).status_code == 422
    assert client.post("/monte-carlo/simulate", json={"horizon_days": 365, "seed": -1}).status_code == 422

    body = {"horizon_days": 30, "n_paths": 10, "seed": 1}
    assert main._simulation_slots.acquire(blocking=False) and main._simulation_slots.acquire(blocking=False)
    try:
        busy = client.post("/monte-carlo/simulate", json=body)
        assert busy.status_code == 503 and busy.headers["Retry-After"]
    finally:
        main._simulation_slots.release(2)
    assert client.post("/monte-carlo/simulate", json=body).status_code == 200


def test_bounded_cache_evicts_least_recently_used():
    cache = BoundedCache(maxsize=2)
    cache["a"], cache["b"] = 1, 2
    assert cache.get("a") == 1
    cache["c"] = 3
    assert cache.get("b") is None and cache.get("a") == 1 and cache.get("c") == 3
    assert len(cache) == 2


# --- Labels ---


def test_position_label():
    assert position_label(0.0047, below_floor=True) == "below Q1"
    assert position_label(0.0101, below_floor=True) == "below Q1"
    assert position_label(0.004, below_floor=False) == "Q1"
    assert position_label(0.0335, below_floor=False) == "Q3"
    assert position_label(1.0, below_floor=False) == "Q99"


def test_price_under_the_floor_is_labelled_below_q1_by_live():
    import datetime as dt

    now = dt.datetime.combine(main.model.data_end_date, dt.time(12), tzinfo=dt.timezone.utc)
    floor = main.model.get_live_position(1.0, now)["floor_q1"]
    assert main.model.get_live_position(floor * 0.99, now)["quantile_label"] == "below Q1"
    assert main.model.get_live_position(floor * 1.01, now)["quantile_label"].startswith("Q")


def test_floor_yearly_counts_add_up():
    data = client.get("/floor").json()["all_history"]
    assert sum(row["closes"] for row in data["closes_below_by_year"]) == data["closes_below"]
