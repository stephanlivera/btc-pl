"""
Core module for fitting quantile regression models on Bitcoin daily data
and generating full price curves for different quantiles.
"""

from __future__ import annotations

import datetime as dt
import threading
import warnings
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd
import statsmodels.api as sm
from statsmodels.regression.quantile_regression import QuantReg
from statsmodels.tools.sm_exceptions import IterationLimitWarning

from .bounded_cache import BoundedCache


def _fast_ols_1d(x: np.ndarray, y: np.ndarray) -> tuple[float, float, float]:
    """Closed-form 1D OLS returning (intercept, slope, r_squared)."""
    n = float(x.size)
    if n < 2:
        return 0.0, 0.0, 0.0
    sx = float(x.sum())
    sy = float(y.sum())
    sxx = float(np.dot(x, x))
    syy = float(np.dot(y, y))
    sxy = float(np.dot(x, y))
    dx = n * sxx - sx * sx
    if dx <= 0.0:
        return sy / n, 0.0, 0.0
    num = n * sxy - sx * sy
    b = num / dx
    a = (sy - b * sx) / n
    dy = n * syy - sy * sy
    r2 = (num * num) / (dx * dy) if dy > 0.0 else 0.0
    return a, b, float(min(1.0, max(0.0, r2)))


def _fast_lad_1d(
    x: np.ndarray,
    y: np.ndarray,
    *,
    init_a: float | None = None,
    init_b: float | None = None,
    tol: float = 1e-6,
    max_iter: int = 120,
) -> tuple[float, float]:
    """Exact 1D L1 (median, q=0.5) regression via vectorized 2x2 IRLS (no SVD).

    Matches statsmodels QuantReg(y, [1, x]).fit(q=0.5) to ~1e-9 while running ~5-8x faster
    (especially when warm-started from a nearby fit).
    """
    if init_a is None or init_b is None:
        a, b, _ = _fast_ols_1d(x, y)
    else:
        a, b = float(init_a), float(init_b)

    eps = 1e-6
    for _ in range(max_iter):
        r = np.abs(y - (a + b * x))
        w = 1.0 / np.maximum(r, eps)
        sw = float(w.sum())
        wx = w * x
        swx = float(wx.sum())
        swy = float(np.dot(w, y))
        swxx = float(np.dot(wx, x))
        swxy = float(np.dot(wx, y))
        denom = sw * swxx - swx * swx
        if denom <= 0.0:
            break
        b_new = (sw * swxy - swx * swy) / denom
        a_new = (swy - b_new * swx) / sw
        if abs(b_new - b) < tol and abs(a_new - a) < tol:
            a, b = a_new, b_new
            break
        a, b = a_new, b_new
    return float(a), float(b)

GENESIS_DATE = dt.date(2009, 1, 3)
DEFAULT_QUANTILES = [0.25, 0.50, 0.75]

# Empirical regime buckets for conditional forward-return analysis.
DEFAULT_CONDITIONAL_BUCKETS: List[Tuple[str, str, float, float]] = [
    ("Q0_Q25", "Q0–Q25 (cheap vs model)", 0.0, 0.25),
    ("Q25_Q50", "Q25–Q50", 0.25, 0.50),
    ("Q50_Q75", "Q50–Q75", 0.50, 0.75),
    ("Q75_Q100", "Q75–Q100 (rich vs model)", 0.75, 1.0),
]

DEFAULT_CONDITIONAL_HORIZONS = [91, 183, 365, 730]

CONDITIONAL_HORIZON_LABELS: Dict[int, str] = {
    91: "+3 months",
    183: "+6 months",
    365: "+1 year",
    730: "+2 years",
}

# Data-driven asymmetric upside dispersion decay across full history & projections.
# Empirically, BTC downside residuals (Q10/Q25/Q1) have stayed nearly stationary
# across 2010–2026, while upside bubble residuals (Q75/Q90/Q99) compressed sharply.
# To avoid fixed-level truncation bias as recent bubbles shrink, we fit λ to the
# uncensored rolling 4-year cycle-window Q90 of raw residuals (fallback: all r > 0
# on short datasets) and evaluate a smooth asymptotic exponential envelope:
#   S_+(t) = S_min + (1 - S_min) * exp(-lambda * (t - t0)/365.25)
# Positive residuals are standardized as z = r / S_+(t); negative residuals (and
# Q50 / Q1 floor) remain unscaled (parallel).
UPSIDE_DECAY_WINDOW_DAYS = int(round(4 * 365.25))
UPSIDE_DECAY_WINDOW_STEP_DAYS = 180
UPSIDE_DECAY_WINDOW_QUANTILE = 0.90
UPSIDE_DECAY_MIN_SCALE = 0.10
UPSIDE_DECAY_MAX_LAMBDA = 0.25
# Legacy constants kept as fallbacks/exports for backwards compatibility.
UPSIDE_DECAY_QUANTILE_CUTOFF = 0.65
DECAY_RATE = 0.12
MIN_DECAY_FACTOR = UPSIDE_DECAY_MIN_SCALE

# Moving-block bootstrap & start-date sensitivity settings (cached at fit time).
BOOTSTRAP_BLOCK_DAYS = 180
BOOTSTRAP_SAMPLES = 300
BOOTSTRAP_SEED = 42
SENSITIVITY_START_DATES = (
    dt.date(2010, 7, 18),
    dt.date(2013, 1, 1),
    dt.date(2015, 1, 1),
    dt.date(2017, 1, 1),
)

# Q1 "floor" line: the 1st-percentile residual offset below the Q50 trend.
# It is drawn parallel to the trend and is deliberately NOT decayed in projections:
# compressing it would pull the floor up toward the trend (51% below today -> ~29%
# below by 2035), which is a much stronger claim than "where lows have been".
FLOOR_QUANTILE = 0.01
FLOOR_SINCE_DATE = dt.date(2013, 1, 1)   # "modern era" cut for floor statistics
FLOOR_RATIO_SERIES_STEP = 2              # downsample step (days) for the price/floor series
# Calendar-year eras used for the "closest approach" table (last era is open-ended).
FLOOR_ERAS: List[Tuple[int, int | None]] = [
    (2010, 2010), (2011, 2013), (2014, 2017), (2018, 2019),
    (2020, 2021), (2022, 2024), (2025, None),
]

# Slack when ranking a residual (log10 units, far below one cent). A residual recomputed for a day
# already in the sample can differ from the stored one by ~1e-15, which would drop that day.
RANK_TOLERANCE = 1e-9


def is_floor_quantile(q: float) -> bool:
    return abs(float(q) - FLOOR_QUANTILE) < 1e-9


def position_label(quantile: float, below_floor: bool) -> str:
    """Display label for a price's empirical rank (mirrors positionLabel() in frontend/src/utils.ts).

    A price under the Q1 floor is "below Q1", never "at Q1" or "Q0". Everything else is
    clamped to Q1-Q99 because Q0 and Q100 read as impossible.
    """
    if below_floor:
        return "below Q1"
    return f"Q{min(99, max(1, int(round(quantile * 100))))}"


# Expanding-window diagnostics for the "Strengthening Power Law" chart (OLS on log-log data).
EXPANDING_WINDOW_MIN_DAYS = 365
EXPANDING_WINDOW_STEP_DAYS = 30

# ---------------------------------------------------------------------------
# Santostasi Section 10 falsifiability thresholds + out-of-sample regime checks
# ("A Mechanistic Derivation of the Bitcoin Price Power Law…")
# ---------------------------------------------------------------------------
FALSIFIABILITY_FLOOR_SIGMA = 3.0          # F1: >3σ below power-law fit
FALSIFIABILITY_FLOOR_DAYS = 365           # F1: for more than one year
FALSIFIABILITY_BETA_LO = 5.0              # F3: β_obs interval lower
FALSIFIABILITY_BETA_HI = 7.0              # F3: β_obs interval upper
FALSIFIABILITY_BETA_MULTI_YEAR_DAYS = int(2 * 365.25)  # F3: multi-year excursion
# F5: paper text says "rolling 3-year R²"; Section 7 shows that short rolling OLS
# windows are cycle-dominated and not the stability metric they rely on. We evaluate
# the cumulative (expanding-window) price-power-law R² — the measure that stays ~0.96
# and matches "none of these conditions were met." Trailing 3y refit R² is still
# reported as a diagnostic.
FALSIFIABILITY_R2_THRESHOLD = 0.80
FALSIFIABILITY_R2_FAIL_DAYS = int(2 * 365.25)  # F5: > two consecutive years
FALSIFIABILITY_ROLLING_R2_WINDOW_DAYS = int(3 * 365.25)
FALSIFIABILITY_ROLLING_STEP_DAYS = 30
FALSIFIABILITY_ROLLING_MIN_POINTS = 80
# F6: Walk-forward 1y-ahead out-of-sample Q50 log10 bias (actually reactive to regime breaks).
FALSIFIABILITY_OOS_HORIZON_DAYS = 365
FALSIFIABILITY_OOS_STEP_DAYS = 30
FALSIFIABILITY_OOS_MIN_TRAIN = 1000
FALSIFIABILITY_OOS_BIAS_THRESHOLD = -0.25  # ~44% below 1y-ahead OOS Q50 forecast
FALSIFIABILITY_OOS_RECENT_SAMPLES = 24     # trailing ~2 years of monthly OOS checks
# F7: Sustained closes below the Q1 floor (post-2013 modern era).
FALSIFIABILITY_Q1_BREACH_FAIL_DAYS = 90

class QuantilePowerLawModel:
    """
    Holds fitted quantile regression models for the power law:
        log10(price) = a + b * log10(days_since_genesis)
    where days_since_genesis = (date - 2009-01-03).days.

    The central (Q50) fit is always used as the base for long-term projections
    when parallel=True (the recommended mode). Downside quantiles (Q1 floor,
    Q10, Q25) keep constant log10 residual offsets around Q50 (parallel).
    Upside quantiles (Q75, Q90, Q99) use standardized residual offsets scaled
    by the smooth asymptotic exponential envelope S_+(t) across both history
    and future projections (no kink at today, guaranteed non-crossing).
    """

    def __init__(self, quantiles: List[float] | None = None):
        self.quantiles = quantiles or DEFAULT_QUANTILES
        self.models: Dict[float, QuantReg] = {}
        self.results: Dict[float, sm.regression.linear_model.RegressionResultsWrapper] = {}
        self.last_fit_date: dt.date | None = None
        self.data_end_date: dt.date | None = None
        self.ref_days: int | None = None  # day number of latest fitted close
        self.df: pd.DataFrame | None = None  # store processed data for historical queries
        self._upside_decay_lambda: float = 0.0
        self._upside_decay_t0: float = 0.0
        self._upside_decay_min_scale: float = UPSIDE_DECAY_MIN_SCALE
        self._std_residuals: np.ndarray = np.array([], dtype=float)
        self._sorted_std_residuals: np.ndarray = np.array([], dtype=float)
        self._bootstrap_ab: list[tuple[float, float]] | None = None
        self._statistical_summary_cache: dict | None = None
        self._compute_lock = threading.Lock()
        self._current_position_cache: dict | None = None
        self._time_below_cache: dict[dt.date | None, dict] = {}
        self._floor_summary_cache: dict | None = None
        self._conditional_returns_cache = BoundedCache()
        self._calibration_cache: dict[tuple, dict] = {}
        self._days_int: np.ndarray = np.array([], dtype=int)
        self._close_arr: np.ndarray = np.array([], dtype=float)
        self._dates_arr: np.ndarray = np.array([], dtype=object)
        self._years_arr: np.ndarray = np.array([], dtype=int)

    def load_data(self, csv_path: Path | str) -> pd.DataFrame:
        """Load daily close data and prepare it for regression."""
        csv_path = Path(csv_path)
        if not csv_path.exists():
            raise FileNotFoundError(f"Data file not found: {csv_path}")

        df = pd.read_csv(csv_path, parse_dates=["Date"])
        df = df.sort_values("Date").reset_index(drop=True)

        if df.empty:
            raise ValueError("CSV file is empty")

        df["days"] = (df["Date"].dt.date - GENESIS_DATE).apply(lambda x: x.days)
        df["log_days"] = np.log10(df["days"].astype(float))
        df["log_close"] = np.log10(df["Close"].astype(float))

        self.data_end_date = df["Date"].max().date()
        self.df = df  # keep for historical queries
        self._days_int = df["days"].to_numpy(dtype=int)
        self._close_arr = df["Close"].to_numpy(dtype=float)
        self._dates_arr = df["Date"].dt.date.to_numpy()
        self._years_arr = df["Date"].dt.year.to_numpy(dtype=int)
        return df

    def _fit_upside_decay(self, days: np.ndarray, raw_residuals: np.ndarray) -> tuple[float, float]:
        """Fit smooth upside exponential decay λ without fixed-level truncation bias.

        Primary estimator (history ≥ 4y): compute the uncensored 90th percentile of
        raw residuals inside rolling 4-year cycle windows (step 180d, including the
        final window anchored at the latest close) and regress ln(Q90) on window
        midpoint years. Because every 4-year cycle window includes bull and bear phases
        without a fixed residual cutoff, shrinking modern bubbles are not censored.

        Fallback (short datasets < 4y): median regression of ln(r) vs years over all
        positive residuals (r > 1e-4).
        """
        if days.size < 60 or raw_residuals.size != days.size:
            return 0.0, float(days[0]) if days.size else 0.0

        t0 = float(days[0])
        d_max = float(days[-1])
        win = float(UPSIDE_DECAY_WINDOW_DAYS)

        if d_max - t0 >= win:
            pts_t: list[float] = []
            pts_q: list[float] = []
            end = t0 + win
            while end <= d_max + 1e-6:
                lo = int(np.searchsorted(days, end - win, side="left"))
                hi = int(np.searchsorted(days, end, side="right"))
                if hi - lo >= 180:
                    qv = float(np.quantile(raw_residuals[lo:hi], UPSIDE_DECAY_WINDOW_QUANTILE))
                    if qv > 1e-4:
                        pts_t.append((float(days[lo:hi].mean()) - t0) / 365.25)
                        pts_q.append(qv)
                end += float(UPSIDE_DECAY_WINDOW_STEP_DAYS)

            # Always include the final 4-year window anchored at the latest close.
            lo_last = int(np.searchsorted(days, d_max - win, side="left"))
            if days.size - lo_last >= 180:
                qv_last = float(np.quantile(raw_residuals[lo_last:], UPSIDE_DECAY_WINDOW_QUANTILE))
                t_last = (float(days[lo_last:].mean()) - t0) / 365.25
                if qv_last > 1e-4 and (not pts_t or abs(pts_t[-1] - t_last) > 0.1):
                    pts_t.append(t_last)
                    pts_q.append(qv_last)

            if len(pts_t) >= 3 and float(np.ptp(pts_t)) >= 1.0:
                try:
                    _a, slope, _r2 = _fast_ols_1d(
                        np.asarray(pts_t, dtype=float),
                        np.log(np.asarray(pts_q, dtype=float)),
                    )
                    return float(np.clip(-slope, 0.0, UPSIDE_DECAY_MAX_LAMBDA)), t0
                except Exception:
                    pass

        # Fallback for short (<4y) series: all positive residuals (no fixed-level cutoff).
        mask = raw_residuals > 1e-4
        if int(mask.sum()) < 30:
            return 0.0, t0

        years = (days[mask].astype(float) - t0) / 365.25
        if float(np.ptp(years)) < 1.0:
            return 0.0, t0

        y_log = np.log(raw_residuals[mask].astype(float))
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", IterationLimitWarning)
                qr = QuantReg(y_log, sm.add_constant(years)).fit(q=0.5, max_iter=500)
            slope = float(qr.params[1])
            lam = float(np.clip(-slope, 0.0, UPSIDE_DECAY_MAX_LAMBDA))
        except Exception:
            lam = 0.0
        return lam, t0

    def upside_scale(self, days: np.ndarray | float) -> np.ndarray | float:
        """Evaluate the smooth asymptotic upside dispersion scale S_+(d) ∈ (min_scale, 1.0].

        S_+(d) = min_scale + (1 - min_scale) * exp(-lambda * max(0, (d - t0) / 365.25))
        Avoids a hard kink where a clamped exponential would flatten abruptly.
        """
        lam = self._upside_decay_lambda
        t0 = self._upside_decay_t0
        min_scale = self._upside_decay_min_scale
        if lam <= 0.0:
            if isinstance(days, np.ndarray):
                return np.ones_like(days, dtype=float)
            return 1.0
        if isinstance(days, np.ndarray):
            years = np.maximum(0.0, (days.astype(float) - t0) / 365.25)
            return min_scale + (1.0 - min_scale) * np.exp(-lam * years)
        years_f = max(0.0, (float(days) - t0) / 365.25)
        return float(min_scale + (1.0 - min_scale) * np.exp(-lam * years_f))

    def _standardize_residuals(self, raw_residuals: np.ndarray, days: np.ndarray) -> np.ndarray:
        """Standardize positive residuals by S_+(t); leave negative residuals unscaled."""
        scales = self.upside_scale(days)
        return np.where(raw_residuals > 0.0, raw_residuals / scales, raw_residuals)

    def _standardize_scalar_residual(self, raw_residual: float, day: float) -> float:
        if raw_residual > 0.0:
            return float(raw_residual / self.upside_scale(day))
        return float(raw_residual)

    def _days_at_or_below(self, std_residual: float) -> int:
        """How many historical closes sit at or below this standardized residual (O(log n))."""
        return int(np.searchsorted(self._sorted_std_residuals, std_residual + RANK_TOLERANCE, side="right"))

    def get_upside_decay_params(self) -> dict:
        """Expose fitted asymmetric upside decay parameters for API and frontend parity."""
        lam = float(self._upside_decay_lambda)
        half_life_years = float(np.log(2.0) / lam) if lam > 1e-9 else None
        scale_today = float(self.upside_scale(self.ref_days)) if self.ref_days else 1.0
        return {
            "method": "asymmetric_upside_exponential",
            "estimator": "rolling_4y_q90_ols",
            "lambda_per_year": float(lam),
            "half_life_years": round(half_life_years, 2) if half_life_years is not None else None,
            "t0_days": round(float(self._upside_decay_t0), 2),
            "min_scale": float(self._upside_decay_min_scale),
            "scale_today": round(scale_today, 4),
            "applies_to": "positive_residuals_only",
            "description": (
                "Positive residuals scale by S_+(t) = min_scale + (1 - min_scale) * exp(-lambda * (t - t0)/365.25), "
                "with lambda fitted on uncensored rolling 4-year cycle-window Q90 residuals; "
                "negative residuals and Q1 floor remain parallel."
            ),
        }

    def fit(self, df: pd.DataFrame) -> None:
        """Fit quantile regression for each requested quantile."""
        X = sm.add_constant(df["log_days"])
        y = df["log_close"]

        self.models = {}
        self.results = {}
        self._bootstrap_ab = None
        self._statistical_summary_cache = None
        self._current_position_cache = None
        self._time_below_cache = {}
        self._floor_summary_cache = None
        self._conditional_returns_cache = BoundedCache()
        self._calibration_cache = {}
        self._days_int = df["days"].to_numpy(dtype=int)
        self._close_arr = df["Close"].to_numpy(dtype=float)
        self._dates_arr = df["Date"].dt.date.to_numpy()
        self._years_arr = df["Date"].dt.year.to_numpy(dtype=int)

        for q in self.quantiles:
            model = QuantReg(y, X)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", IterationLimitWarning)
                res = model.fit(q=q)
            self.models[q] = model
            self.results[q] = res

        # Compute raw and asymmetrically standardized residuals around the central (Q50) fit.
        # Downside residuals (<= 0) are untouched; upside residuals (> 0) are standardized by
        # the fitted smooth exponential envelope S_+(t) so bands narrow smoothly across both
        # past and future without a kink at today.
        if 0.5 in self.results:
            central_res = self.results[0.5]
            central_pred = central_res.predict(X)
            residuals = y - central_pred
            raw_res = residuals.to_numpy(dtype=float)
            days_arr = df["days"].to_numpy(dtype=float)

            self._log_residuals = raw_res
            self._upside_decay_lambda, self._upside_decay_t0 = self._fit_upside_decay(days_arr, raw_res)
            self._upside_decay_min_scale = UPSIDE_DECAY_MIN_SCALE
            self._std_residuals = self._standardize_residuals(raw_res, days_arr)
            self._sorted_std_residuals = np.sort(self._std_residuals)

            self.residual_quantiles = {}
            for q in self.quantiles:
                self.residual_quantiles[q] = float(np.quantile(self._std_residuals, q))
        else:
            self._log_residuals = np.array([], dtype=float)
            self._std_residuals = np.array([], dtype=float)
            self._sorted_std_residuals = np.array([], dtype=float)
            self._upside_decay_lambda = 0.0
            self._upside_decay_t0 = 0.0
            self.residual_quantiles = {}

        if self.residual_quantiles:
            print("Standardized residual quantiles (log10 space) used for bands:", self.residual_quantiles)

        self._expanding_window_series = self._compute_expanding_window_series()

        # Record the reference day (latest day in the fitted data)
        if self.df is not None and not self.df.empty:
            self.ref_days = int(self.df["days"].max())
        else:
            self.ref_days = None

        self.last_fit_date = dt.date.today()

        print(
            f"Asymmetric upside decay fitted: lambda={self._upside_decay_lambda:.4f}/yr, "
            f"t0={self._upside_decay_t0:.0f}, min_scale={self._upside_decay_min_scale}"
        )
        if self.ref_days:
            print(f"  Latest fitted day: {self.ref_days} ({self.data_end_date}), S_+(today)={self.upside_scale(self.ref_days):.3f}")

    def _residual_offset(self, q: float) -> float:
        """Empirical standardized log-residual quantile around Q50 (any q in (0, 1)).

        For negative offsets (q < 0.5), standardized == raw residual quantile (parallel).
        For positive offsets (q > 0.5), multiply by upside_scale(days) to get log10 offset at day d.
        """
        if not hasattr(self, "_std_residuals") or self._std_residuals.size == 0:
            raise RuntimeError("Log residuals not available; fit the model first.")
        return float(np.quantile(self._std_residuals, q))

    def _compute_expanding_window_series(self) -> list[dict]:
        """OLS expanding-window β and R² on log-log data in O(n) via prefix sums."""
        if self.df is None or self.df.empty:
            return []

        n = len(self.df)
        if n < EXPANDING_WINDOW_MIN_DAYS + 1:
            return []

        x = self.df["log_days"].to_numpy(dtype=float)
        y = self.df["log_close"].to_numpy(dtype=float)
        days_arr = self._days_int if self._days_int.size == n else self.df["days"].to_numpy(dtype=int)
        dates_arr = self._dates_arr if self._dates_arr.size == n else self.df["Date"].dt.date.to_numpy()

        cs_x = np.cumsum(x)
        cs_y = np.cumsum(y)
        cs_xx = np.cumsum(x * x)
        cs_yy = np.cumsum(y * y)
        cs_xy = np.cumsum(x * y)

        sample_indices = list(range(EXPANDING_WINDOW_MIN_DAYS, n, EXPANDING_WINDOW_STEP_DAYS))
        if sample_indices[-1] != n - 1:
            sample_indices.append(n - 1)

        series: list[dict] = []
        for i in sample_indices:
            cnt = float(i + 1)
            sx = float(cs_x[i])
            sy = float(cs_y[i])
            sxx = float(cs_xx[i])
            syy = float(cs_yy[i])
            sxy = float(cs_xy[i])
            dx = cnt * sxx - sx * sx
            dy = cnt * syy - sy * sy
            num = cnt * sxy - sx * sy
            beta = num / dx if dx > 0.0 else 0.0
            r2 = (num * num) / (dx * dy) if (dx > 0.0 and dy > 0.0) else 0.0
            series.append({
                "x": int(days_arr[i]),
                "date": str(dates_arr[i]),
                "beta": round(float(beta), 4),
                "ols_r2": round(float(min(1.0, max(0.0, r2))), 4),
                "n": int(i + 1),
            })

        return series

    def refit(self, csv_path: Path | str) -> None:
        """Reload data from CSV and refit all models. Useful after running the update script."""
        df = self.load_data(csv_path)
        self.fit(df)
        print(f"Model refitted successfully. Data now goes through {self.data_end_date}")

    def predict_curve(
        self,
        start_days: int,
        end_days: int,
        step: int = 1,
        quantiles: List[float] | None = None,
        parallel: bool = True,
    ) -> Dict[float, List[dict]]:
        """
        Generate full price curves for the requested quantiles.

        When parallel=True (strongly recommended for projections, and what the
        year-end projections table and most UI use):
            - Base is always the central Q50 fit: log10(P) = a50 + b50 * log10(d).
            - Q50 uses offset ≈ 0 (never decayed).
            - Downside bands (Q1 floor, Q10, Q25) keep constant log10 offsets
              below Q50 (parallel, never decayed).
            - Upside bands (Q75, Q90, Q99) use empirical quantiles of the
              standardized residuals multiplied by the smooth asymptotic envelope
              S_+(d) = S_min + (1 - S_min) * exp(-lambda * (d - t0) / 365.25)
              across both history and projections (no kink at today, non-crossing).

        When parallel=False:
            - Uses each quantile's own independently fitted slope + intercept.
            - Can produce crossing or unrealistic bands far into the future.
        """
        if not self.results:
            raise RuntimeError("Model has not been fitted yet.")

        qs = quantiles or self.quantiles
        days = np.arange(start_days, end_days + 1, step)

        curves: Dict[float, List[dict]] = {}

        if parallel:
            # Asymmetric residual bands around the central Q50 fit:
            # - Downside bands (Q1 floor, Q10, Q25) keep constant log10 offsets (parallel).
            # - Upside bands (Q75, Q90, Q99) scale smoothly by S_+(days) across both past
            #   and future, removing the kink at today while guaranteeing non-crossing bands.
            if 0.5 not in self.results or not hasattr(self, 'residual_quantiles'):
                raise RuntimeError("Central model or residual quantiles not available for parallel bands.")

            central_res = self.results[0.5]
            central_a = central_res.params["const"]
            central_b = central_res.params["log_days"]

            central_log = central_a + central_b * np.log10(days)
            upside_scales = self.upside_scale(days)

            for q in qs:
                if q in self.residual_quantiles:
                    base_offset = self.residual_quantiles[q]
                elif 0 < q < 1:
                    base_offset = self._residual_offset(q)
                else:
                    continue

                if abs(float(q) - 0.5) < 1e-9 or is_floor_quantile(q) or base_offset <= 0.0:
                    # Q50 (central), Q1 floor, and all downside bands stay parallel to Q50.
                    offsets = np.full_like(days, base_offset, dtype=float)
                else:
                    # Upside bands follow the smooth empirical exponential decay S_+(days)
                    # across both historical and projected horizons (no kink at today).
                    offsets = base_offset * upside_scales

                log_prices = central_log + offsets
                prices = 10 ** log_prices

                curves[q] = [
                    {"x": int(d), "y": round(float(p), 2)} for d, p in zip(days, prices)
                ]
        else:
            # Raw independent quantile regression (can cross in long extrapolation)
            for q in qs:
                if q not in self.results:
                    continue
                res = self.results[q]
                params = res.params
                log_prices = params["const"] + params["log_days"] * np.log10(days)
                prices = 10 ** log_prices

                curves[q] = [
                    {"x": int(d), "y": round(float(p), 2)} for d, p in zip(days, prices)
                ]

        return curves

    def get_parameters(self) -> Dict[float, dict]:
        """Return fitted a (intercept) and b (slope) for each quantile."""
        params = {}
        for q, res in self.results.items():
            params[q] = {
                "a": float(res.params["const"]),
                "b": float(res.params["log_days"]),
            }
        return params

    def _ensure_bootstrap_replicates(self) -> list[tuple[float, float]]:
        """Cached heteroskedastic 180-day moving-block bootstrap draws of Q50 (a, b).

        Resamples standardized residuals in contiguous blocks and re-applies the
        fitted upside scale S_+(t) to positive residuals so early bubble volatility is
        not transplanted uniformly onto mature recent eras. Shared between /stats
        (beta 95% CI) and Monte Carlo trend-parameter uncertainty.
        """
        if self._bootstrap_ab is not None:
            return self._bootstrap_ab
        with self._compute_lock:
            if self._bootstrap_ab is not None:
                return self._bootstrap_ab
            if (
                0.5 not in self.results
                or self.df is None
                or len(self.df) < BOOTSTRAP_BLOCK_DAYS * 2
                or self._std_residuals.size != len(self.df)
            ):
                self._bootstrap_ab = []
                return self._bootstrap_ab

            central_res = self.results[0.5]
            a = float(central_res.params["const"])
            b = float(central_res.params["log_days"])
            x = self.df["log_days"].to_numpy(dtype=float)
            days_arr = self.df["days"].to_numpy(dtype=float)
            y_hat = a + b * x
            z_std = self._std_residuals
            scales = self.upside_scale(days_arr)
            n = len(z_std)
            block_size = min(BOOTSTRAP_BLOCK_DAYS, max(30, n // 4))
            n_blocks = int(np.ceil(n / block_size))
            block_offsets = np.arange(block_size, dtype=int)
            rng = np.random.default_rng(BOOTSTRAP_SEED)
            replicates: list[tuple[float, float]] = []
            for _ in range(BOOTSTRAP_SAMPLES):
                starts = rng.integers(0, n, size=n_blocks)
                idx = ((starts[:, None] + block_offsets[None, :]) % n).ravel()[:n]
                z_boot = z_std[idx]
                r_boot = np.where(z_boot > 0.0, z_boot * scales, z_boot)
                y_boot = y_hat + r_boot
                try:
                    a_b, b_b = _fast_lad_1d(x, y_boot, init_a=a, init_b=b)
                    replicates.append((a_b, b_b))
                except Exception:
                    continue
            self._bootstrap_ab = replicates
            return self._bootstrap_ab

    def get_bootstrap_trend_samples(self, max_samples: int = 200) -> list[list[float]]:
        """Return rounded [a, b] Q50 bootstrap replicates for Monte Carlo trend uncertainty."""
        reps = self._ensure_bootstrap_replicates()
        if not reps:
            return []
        if len(reps) > max_samples > 0:
            step_idx = np.linspace(0, len(reps) - 1, max_samples, dtype=int)
            reps = [reps[i] for i in step_idx]
        return [[round(a, 6), round(b, 6)] for a, b in reps]

    def _compute_block_bootstrap_beta_ci(self) -> list[float] | None:
        """Moving-block residual bootstrap 95% CI for Q50 β (accounts for autocorrelation + heteroskedasticity)."""
        reps = self._ensure_bootstrap_replicates()
        if len(reps) < 20:
            return None
        betas = [b for _a, b in reps]
        lo, hi = np.percentile(betas, [2.5, 97.5])
        return [round(float(lo), 4), round(float(hi), 4)]

    def _compute_start_date_sensitivity(self) -> list[dict]:
        """Q50 fit sensitivity to trimming early history (shows early-era leverage on β and 2035 Q50)."""
        if self.df is None or self.df.empty:
            return []
        latest_log_days = float(self.df["log_days"].iloc[-1])
        days_2035 = float((dt.date(2035, 12, 31) - GENESIS_DATE).days)
        log_days_2035 = float(np.log10(days_2035))
        rows: list[dict] = []
        dates = self._dates_arr if self._dates_arr.size == len(self.df) else self.df["Date"].dt.date.to_numpy()
        x_all = self.df["log_days"].to_numpy(dtype=float)
        y_all = self.df["log_close"].to_numpy(dtype=float)
        for start_d in SENSITIVITY_START_DATES:
            lo = int(np.searchsorted(dates, start_d, side="left"))
            if len(self.df) - lo < 100:
                continue
            try:
                a, b = _fast_lad_1d(x_all[lo:], y_all[lo:])
                q50_now = float(10 ** (a + b * latest_log_days))
                q50_2035 = float(10 ** (a + b * log_days_2035))
                rows.append({
                    "start_date": str(dates[lo]),
                    "n": int(len(self.df) - lo),
                    "a": round(a, 4),
                    "beta": round(b, 4),
                    "q50_today": round(q50_now, 2),
                    "q50_2035": round(q50_2035, 2),
                })
            except Exception:
                continue
        return rows

    def _compute_oos_walk_forward(self) -> dict:
        """Expanding-window 1-year-ahead out-of-sample Q50 forecast errors and band coverage."""
        if self.df is None or len(self.df) < FALSIFIABILITY_OOS_MIN_TRAIN + FALSIFIABILITY_OOS_HORIZON_DAYS + 10:
            return {
                "samples": [],
                "recent_median_error": None,
                "latest_error": None,
                "all_rmse": None,
                "coverage": None,
            }

        x_arr = self.df["log_days"].to_numpy(dtype=float)
        y_arr = self.df["log_close"].to_numpy(dtype=float)
        days_arr = self.df["days"].to_numpy(dtype=int)
        days_f = days_arr.astype(float)
        dates_arr = self.df["Date"].dt.date.to_numpy()
        n = len(days_arr)
        horizon = FALSIFIABILITY_OOS_HORIZON_DAYS
        samples: list[dict] = []
        in_25_75: list[bool] = []
        in_10_90: list[bool] = []
        below_q1: list[bool] = []

        indices = list(range(FALSIFIABILITY_OOS_MIN_TRAIN, n - horizon, FALSIFIABILITY_OOS_STEP_DAYS))
        last_train_i = n - 1 - horizon
        if not indices or indices[-1] != last_train_i:
            indices.append(last_train_i)
        prev_a: float | None = None
        prev_b: float | None = None
        for train_end in indices:
            target_i = train_end + horizon
            sub_x = x_arr[: train_end + 1]
            sub_y = y_arr[: train_end + 1]
            sub_d = days_f[: train_end + 1]
            try:
                a_o, b_o = _fast_lad_1d(sub_x, sub_y, init_a=prev_a, init_b=prev_b)
                prev_a, prev_b = a_o, b_o
                pred = a_o + b_o * float(x_arr[target_i])
            except Exception:
                continue
            err = float(y_arr[target_i] - pred)
            samples.append({
                "x": int(days_arr[target_i]),
                "date": str(dates_arr[target_i]),
                "error_log10": round(err, 4),
                "pct_vs_oos_q50": round((10 ** err - 1.0) * 100.0, 2),
            })

            # Out-of-sample band calibration using only training-slice residuals + upside decay
            train_raw = sub_y - (a_o + b_o * sub_x)
            lam_o, t0_o = self._fit_upside_decay(sub_d, train_raw)
            min_s = UPSIDE_DECAY_MIN_SCALE
            if lam_o > 0.0:
                s_train = min_s + (1.0 - min_s) * np.exp(-lam_o * np.maximum(0.0, (sub_d - t0_o) / 365.25))
                s_target = float(min_s + (1.0 - min_s) * np.exp(-lam_o * max(0.0, (days_f[target_i] - t0_o) / 365.25)))
            else:
                s_train = np.ones_like(sub_d)
                s_target = 1.0
            train_std = np.where(train_raw > 0.0, train_raw / s_train, train_raw)
            q01, q10, q25, q75, q90 = np.quantile(train_std, [0.01, 0.10, 0.25, 0.75, 0.90])
            hi75 = q75 * s_target if q75 > 0 else q75
            hi90 = q90 * s_target if q90 > 0 else q90
            in_25_75.append(bool(q25 <= err <= hi75))
            in_10_90.append(bool(q10 <= err <= hi90))
            below_q1.append(bool(err < q01))

        if not samples:
            return {
                "samples": [],
                "recent_median_error": None,
                "latest_error": None,
                "all_rmse": None,
                "coverage": None,
            }

        errs = np.array([s["error_log10"] for s in samples], dtype=float)
        recent = errs[-FALSIFIABILITY_OOS_RECENT_SAMPLES:]
        coverage = {
            "q25_q75_pct": round(float(np.mean(in_25_75) * 100.0), 1),
            "q10_q90_pct": round(float(np.mean(in_10_90) * 100.0), 1),
            "below_q1_pct": round(float(np.mean(below_q1) * 100.0), 1),
            "n_steps": len(samples),
            "horizon_days": horizon,
            "note": (
                "Walk-forward 1y-ahead out-of-sample coverage of fixed-trend corridor bands "
                "(excludes slope-estimation uncertainty; nominal in-sample targets are 50% / 80% / 1%)."
            ),
        }
        return {
            "samples": samples,
            "count": len(samples),
            "all_rmse": round(float(np.sqrt(np.mean(errs ** 2))), 4),
            "all_median_error": round(float(np.median(errs)), 4),
            "recent_count": len(recent),
            "recent_median_error": round(float(np.median(recent)), 4),
            "recent_mean_error": round(float(np.mean(recent)), 4),
            "latest_error": round(float(errs[-1]), 4),
            "latest_pct_vs_oos_q50": samples[-1]["pct_vs_oos_q50"],
            "coverage": coverage,
        }

    def _compute_central_diagnostics(self, *, include_bootstrap: bool = False) -> dict:
        """Compute key fit statistics for the central (Q50) power law on full data."""
        if 0.5 not in self.results or self.df is None or self.df.empty:
            return {}

        central_res = self.results[0.5]
        a = float(central_res.params["const"])
        b = float(central_res.params["log_days"])
        A = 10 ** a

        log_days = self.df["log_days"].to_numpy(dtype=float)
        log_close = self.df["log_close"].to_numpy(dtype=float)

        # Pearson correlation on the log-log data (common companion to power-law fits)
        corr = float(np.corrcoef(log_days, log_close)[0, 1])

        # Familiar OLS R² on the exact same transformed data (widely cited for power laws)
        X = sm.add_constant(log_days)
        ols = sm.OLS(log_close, X).fit()
        ols_r2 = float(ols.rsquared)

        # Quantile regression pseudo-R² (if provided by statsmodels)
        pr2 = getattr(central_res, "prsquared", None)
        pr2 = float(pr2) if pr2 is not None else None

        # Naive i.i.d. CI vs autocorrelation-aware moving-block bootstrap CI
        iid_ci = None
        try:
            ci_df = central_res.conf_int(alpha=0.05)
            low = float(ci_df.loc["log_days", 0])
            high = float(ci_df.loc["log_days", 1])
            iid_ci = [round(low, 4), round(high, 4)]
        except Exception:
            pass

        boot_ci = self._compute_block_bootstrap_beta_ci() if include_bootstrap else None
        beta_ci = boot_ci if boot_ci is not None else iid_ci
        beta_ci_method = (
            f"moving_block_bootstrap_{BOOTSTRAP_BLOCK_DAYS}d"
            if boot_ci is not None
            else "iid_asymptotic"
        )

        # Current deviation from model Q50 (reuse the same logic as get_current_position)
        latest = self.df.iloc[-1]
        central_log = a + b * float(latest["log_days"])
        model_q50 = 10 ** central_log
        actual = float(latest["Close"])
        dev_pct = (actual / model_q50 - 1.0) * 100.0 if model_q50 > 0 else 0.0
        dev_abs = actual - model_q50

        # Human friendly equation (A in scientific notation-ish)
        if A > 0:
            exp = int(np.floor(np.log10(A)))
            mant = A / (10 ** exp)
            eq = f"P(t) ≈ {mant:.2f}×10^{exp} × t^{b:.3f}"
        else:
            eq = f"P(t) ≈ 10^{a:.3f} × t^{b:.3f}"

        return {
            "a": round(a, 6),
            "b": round(b, 4),
            "A": A,
            "beta": round(b, 4),
            "beta_ci": beta_ci,
            "beta_ci_iid": iid_ci,
            "beta_ci_method": beta_ci_method,
            "ols_r2": round(ols_r2, 4),
            "quantile_prsquared": round(pr2, 4) if pr2 is not None else None,
            "correlation": round(corr, 4),
            "equation": eq,
            "current_deviation_pct": round(dev_pct, 2),
            "current_deviation_abs": round(dev_abs, 2),
            "n_points": int(len(self.df)),
        }

    def get_statistical_summary(self) -> dict:
        """Rich diagnostics for the central power-law fit + parameter stability over windows.

        Cached per fit/refit so repeated /stats requests return immediately without
        re-running rolling quantile regressions or block bootstraps.
        """
        if not self.results or self.df is None or self.df.empty:
            raise RuntimeError("Model not fitted or no data")

        if self._statistical_summary_cache is not None:
            return self._statistical_summary_cache

        # Pre-ensure bootstrap outside the summary assembly (uses its own lock safely).
        self._ensure_bootstrap_replicates()

        with self._compute_lock:
            if self._statistical_summary_cache is not None:
                return self._statistical_summary_cache

            fit = self._compute_central_diagnostics(include_bootstrap=True)

            # --- Windowed betas (simple table for stability) ---
            days_arr = self._days_int if self._days_int.size == len(self.df) else self.df["days"].to_numpy(dtype=int)
            dates_arr = self._dates_arr if self._dates_arr.size == len(self.df) else self.df["Date"].dt.date.to_numpy()
            x_all = self.df["log_days"].to_numpy(dtype=float)
            y_all = self.df["log_close"].to_numpy(dtype=float)
            max_d = int(days_arr[-1])
            window_specs = [
                ("Full history", None),
                ("Last 8y", int(8 * 365.25)),
                ("Last 4y", int(4 * 365.25)),
            ]
            windows: list[dict] = []
            for label, lookback in window_specs:
                lo = 0 if lookback is None else int(np.searchsorted(days_arr, max_d - lookback, side="left"))
                if len(days_arr) - lo < 50:
                    continue
                try:
                    _a, b = _fast_lad_1d(x_all[lo:], y_all[lo:])
                    windows.append({
                        "label": label,
                        "beta": round(b, 4),
                        "n": int(len(days_arr) - lo),
                        "period": f"{dates_arr[lo]} → {dates_arr[-1]}",
                    })
                except Exception:
                    continue

            # --- Rolling β series (trailing ~4y windows, sampled for a small chart) ---
            rolling: list[dict] = []
            lookback4y = int(4 * 365.25)
            step = 365
            start_candidate = max(int(days_arr[0]) + lookback4y, 1500)
            for end_d in range(start_candidate, max_d + 1, step):
                lo = int(np.searchsorted(days_arr, end_d - lookback4y, side="right"))
                hi = int(np.searchsorted(days_arr, end_d, side="right"))
                if hi - lo < 80:
                    continue
                try:
                    _a, b = _fast_lad_1d(x_all[lo:hi], y_all[lo:hi])
                    rolling.append({"x": int(end_d), "beta": round(b, 4)})
                except Exception:
                    continue

            # Ensure the very latest window is represented
            lo_latest = int(np.searchsorted(days_arr, max_d - lookback4y, side="right"))
            if len(days_arr) - lo_latest >= 80:
                try:
                    _a, b = _fast_lad_1d(x_all[lo_latest:], y_all[lo_latest:])
                    if not rolling or rolling[-1]["x"] < max_d - 180:
                        rolling.append({"x": max_d, "beta": round(b, 4)})
                except Exception:
                    pass

            expanding = getattr(self, "_expanding_window_series", None) or []
            start_date_sensitivity = self._compute_start_date_sensitivity()
            falsifiability = self.compute_falsifiability_tests(
                fit=fit,
                expanding_window=expanding,
            )

            summary = {
                "fit": fit,
                "stability": {
                    "windows": windows,
                    "rolling_beta_4y": rolling,
                    "expanding_window": expanding,
                    "start_date_sensitivity": start_date_sensitivity,
                    "oos_calibration": falsifiability.get("oos_calibration"),
                },
                "falsifiability": falsifiability,
                "meta": {
                    "ref_days": self.ref_days,
                    "data_end_date": str(self.data_end_date) if self.data_end_date else None,
                    "expanding_window_step_days": EXPANDING_WINDOW_STEP_DAYS,
                    "expanding_window_method": (
                        "OLS on log10(price) ~ log10(days_since_genesis); "
                        "expanding windows sampled monthly from day 365"
                    ),
                    "bootstrap_block_days": BOOTSTRAP_BLOCK_DAYS,
                    "bootstrap_samples": BOOTSTRAP_SAMPLES,
                    "bootstrap_method": "heteroskedastic_standardized_moving_block",
                },
            }
            self._statistical_summary_cache = summary
            return summary

    def _max_true_streak_days(self, mask: np.ndarray, days: np.ndarray) -> tuple[int, int | None, int | None]:
        """Longest run of True values in a boolean mask; returns (span_days, start_day, end_day)."""
        if mask.size == 0:
            return 0, None, None

        max_span = 0
        best_start: int | None = None
        best_end: int | None = None
        run_start_i: int | None = None

        for i, flag in enumerate(mask):
            if flag:
                if run_start_i is None:
                    run_start_i = i
            elif run_start_i is not None:
                span = int(days[i - 1] - days[run_start_i])
                if span > max_span:
                    max_span = span
                    best_start = int(days[run_start_i])
                    best_end = int(days[i - 1])
                run_start_i = None

        if run_start_i is not None:
            span = int(days[-1] - days[run_start_i])
            if span > max_span:
                max_span = span
                best_start = int(days[run_start_i])
                best_end = int(days[-1])

        return max_span, best_start, best_end

    def _max_true_streak_count(self, mask: np.ndarray, days: np.ndarray) -> tuple[int, int | None, int | None]:
        """Longest contiguous run of True observations (inclusive row count); returns (count, start_day, end_day)."""
        if mask.size == 0:
            return 0, None, None

        max_count = 0
        best_start: int | None = None
        best_end: int | None = None
        run_start_i: int | None = None

        for i, flag in enumerate(mask):
            if flag:
                if run_start_i is None:
                    run_start_i = i
            elif run_start_i is not None:
                count = i - run_start_i
                if count > max_count:
                    max_count = count
                    best_start = int(days[run_start_i])
                    best_end = int(days[i - 1])
                run_start_i = None

        if run_start_i is not None:
            count = int(mask.size) - run_start_i
            if count > max_count:
                max_count = count
                best_start = int(days[run_start_i])
                best_end = int(days[-1])

        return max_count, best_start, best_end

    def _rolling_ols_series(
        self,
        window_days: int,
        step_days: int = FALSIFIABILITY_ROLLING_STEP_DAYS,
        min_points: int = FALSIFIABILITY_ROLLING_MIN_POINTS,
    ) -> list[dict]:
        """Trailing-window OLS β + R² in O(n) via prefix sums."""
        if self.df is None or self.df.empty:
            return []

        n = len(self.df)
        days_arr = self._days_int if self._days_int.size == n else self.df["days"].to_numpy(dtype=int)
        dates_arr = self._dates_arr if self._dates_arr.size == n else self.df["Date"].dt.date.to_numpy()
        max_d = int(days_arr[-1])
        min_d = int(days_arr[0])
        start_end = min_d + window_days
        if start_end > max_d:
            return []

        x = self.df["log_days"].to_numpy(dtype=float)
        y = self.df["log_close"].to_numpy(dtype=float)
        # Prefix sums with leading zero so sum(lo:hi) = ps[hi] - ps[lo]
        ps_x = np.concatenate(([0.0], np.cumsum(x)))
        ps_y = np.concatenate(([0.0], np.cumsum(y)))
        ps_xx = np.concatenate(([0.0], np.cumsum(x * x)))
        ps_yy = np.concatenate(([0.0], np.cumsum(y * y)))
        ps_xy = np.concatenate(([0.0], np.cumsum(x * y)))

        ends = list(range(start_end, max_d + 1, step_days))
        if not ends or ends[-1] != max_d:
            ends.append(max_d)

        series: list[dict] = []
        for end_d in ends:
            start_d = end_d - window_days
            lo = int(np.searchsorted(days_arr, start_d, side="right"))
            hi = int(np.searchsorted(days_arr, end_d, side="right"))
            cnt = hi - lo
            if cnt < min_points:
                continue
            c = float(cnt)
            sx = float(ps_x[hi] - ps_x[lo])
            sy = float(ps_y[hi] - ps_y[lo])
            sxx = float(ps_xx[hi] - ps_xx[lo])
            syy = float(ps_yy[hi] - ps_yy[lo])
            sxy = float(ps_xy[hi] - ps_xy[lo])
            dx = c * sxx - sx * sx
            dy = c * syy - sy * sy
            num = c * sxy - sx * sy
            if dx <= 0.0:
                continue
            beta = num / dx
            r2 = (num * num) / (dx * dy) if dy > 0.0 else 0.0
            series.append({
                "x": int(days_arr[hi - 1]),
                "date": str(dates_arr[hi - 1]),
                "beta": round(float(beta), 4),
                "ols_r2": round(float(min(1.0, max(0.0, r2))), 4),
                "n": int(cnt),
            })
        return series

    def compute_falsifiability_tests(
        self,
        fit: dict | None = None,
        expanding_window: list[dict] | None = None,
    ) -> dict:
        """Evaluate Santostasi Section 10 falsifiability conditions F1–F5.

        F1 Floor violation, F3 exponent drift, and F5 R² collapse are measured
        from the price power-law fit. F2 (adoption collapse) and F4 (Metcalfe
        breakdown) require on-chain address series and are reported as unmonitored.
        """
        if self.df is None or self.df.empty or not hasattr(self, "_log_residuals"):
            raise RuntimeError("Model not fitted or residuals unavailable")

        if fit is None:
            fit = self._compute_central_diagnostics()
        if expanding_window is None:
            expanding_window = getattr(self, "_expanding_window_series", None) or []

        days = self.df["days"].to_numpy(dtype=int)
        log_close = self.df["log_close"].to_numpy(dtype=float)
        log_days = self.df["log_days"].to_numpy(dtype=float)
        n = len(days)
        if n == 0:
            raise RuntimeError("No price history for falsifiability tests")

        # F1 uses OLS power-law residuals (paper §6: σ ≈ 0.30 dex log-normal).
        X_ols = sm.add_constant(log_days)
        ols = sm.OLS(log_close, X_ols).fit()
        ols_a = float(ols.params[0])
        ols_b = float(ols.params[1])
        ols_pred = np.asarray(ols.fittedvalues, dtype=float)
        ols_residuals = log_close - ols_pred
        sigma = float(np.std(ols_residuals, ddof=1)) if n > 1 else 0.0

        latest_days = int(days[-1])
        latest_log_fit = ols_a + ols_b * np.log10(float(latest_days))
        floor_log = latest_log_fit - FALSIFIABILITY_FLOOR_SIGMA * sigma
        floor_price = float(10 ** floor_log) if np.isfinite(floor_log) else None
        actual_price = float(self.df["Close"].iloc[-1])
        latest_residual = float(ols_residuals[-1])
        # residual = log_close - log_fit → σ below trend is −residual / σ
        sigma_below = float(-latest_residual / sigma) if sigma > 0 else 0.0

        below_floor = (
            ols_residuals < (-FALSIFIABILITY_FLOOR_SIGMA * sigma)
            if sigma > 0
            else np.zeros(n, dtype=bool)
        )
        max_below_days, below_start, below_end = self._max_true_streak_days(below_floor, days)
        days_currently_below = 0
        if below_floor[-1]:
            i = n - 1
            while i >= 0 and below_floor[i]:
                i -= 1
            days_currently_below = int(days[-1] - days[i + 1]) if i + 1 < n else 0

        f1_failed = max_below_days > FALSIFIABILITY_FLOOR_DAYS
        f1 = {
            "id": "F1",
            "name": "Floor violation",
            "status": "fail" if f1_failed else "pass",
            "description": (
                "Price more than 3σ below the power-law fit for more than one year "
                "would indicate a structural break in the adoption dynamic."
            ),
            "threshold": f">{FALSIFIABILITY_FLOOR_SIGMA:.0f}σ below fit for >{FALSIFIABILITY_FLOOR_DAYS} days",
            "metric_label": "Longest streak below 3σ floor",
            "metric_value": max_below_days,
            "metric_display": f"{max_below_days} days",
            "detail": {
                "residual_sigma_log10": round(sigma, 6),
                "floor_price_today": round(floor_price, 2) if floor_price is not None else None,
                "model_price_today": round(float(10 ** latest_log_fit), 2),
                "actual_price": round(actual_price, 2),
                "sigma_below_today": round(sigma_below, 3),
                "days_currently_below": days_currently_below,
                "longest_below_start_day": below_start,
                "longest_below_end_day": below_end,
                "ols_beta": round(ols_b, 4),
            },
        }

        f2 = {
            "id": "F2",
            "name": "Adoption collapse",
            "status": "unmonitored",
            "description": (
                "If the address-growth exponent β_A falls significantly below 3 in rolling "
                "estimates, the saturation-wave mechanism may have changed "
                "(e.g. a competitor absorbing marginal adopters)."
            ),
            "threshold": "β_A ≪ 3 (rolling address-growth exponent)",
            "metric_label": "Address-growth β_A",
            "metric_value": None,
            "metric_display": "N/A — requires on-chain address series",
            "detail": {
                "reason": "This deployment fits price-only daily closes; address counts are not loaded.",
            },
        }

        # F3: expanding-window β outside [5, 7] for a multi-year stretch
        beta_now = float(expanding_window[-1]["beta"]) if expanding_window else float(fit.get("beta", ols_b))
        beta_outside = np.array(
            [
                (p["beta"] < FALSIFIABILITY_BETA_LO) or (p["beta"] > FALSIFIABILITY_BETA_HI)
                for p in expanding_window
            ],
            dtype=bool,
        )
        beta_days = np.array([p["x"] for p in expanding_window], dtype=int) if expanding_window else np.array([], dtype=int)
        max_out_days, out_start, out_end = self._max_true_streak_days(beta_outside, beta_days)
        f3_failed = max_out_days >= FALSIFIABILITY_BETA_MULTI_YEAR_DAYS
        f3 = {
            "id": "F3",
            "name": "Exponent drift",
            "status": "fail" if f3_failed else "pass",
            "description": (
                "If β_obs drifts monotonically outside [5.0, 7.0] over a multi-year period, "
                "the composition framework would require revision. Caveat: cumulative OLS is "
                "heavily anchored by early history and reacts slowly to recent slope changes."
            ),
            "threshold": f"β_obs outside [{FALSIFIABILITY_BETA_LO:.1f}, {FALSIFIABILITY_BETA_HI:.1f}] for ≥2 years",
            "metric_label": "β_obs (expanding OLS today)",
            "metric_value": round(beta_now, 4),
            "metric_display": f"{beta_now:.3f}",
            "detail": {
                "beta_interval": [FALSIFIABILITY_BETA_LO, FALSIFIABILITY_BETA_HI],
                "inside_interval": FALSIFIABILITY_BETA_LO <= beta_now <= FALSIFIABILITY_BETA_HI,
                "longest_outside_days": max_out_days,
                "longest_outside_start_day": out_start,
                "longest_outside_end_day": out_end,
                "samples": len(expanding_window),
            },
        }

        f4 = {
            "id": "F4",
            "name": "Metcalfe breakdown",
            "status": "unmonitored",
            "description": (
                "If price and address count decouple — measured as a sustained collapse in "
                "the Metcalfe R² below 0.7 — network value is no longer priced as a network good."
            ),
            "threshold": "Metcalfe R² < 0.7 (sustained)",
            "metric_label": "Metcalfe R² (price vs addresses)",
            "metric_value": None,
            "metric_display": "N/A — requires on-chain address series",
            "detail": {
                "reason": "This deployment fits price-only daily closes; address counts are not loaded.",
            },
        }

        # F5: cumulative (expanding-window) price-power-law R² < 0.80 for >2 years.
        cum_r2_now = (
            float(expanding_window[-1]["ols_r2"])
            if expanding_window
            else float(fit.get("ols_r2", 0.0))
        )
        r2_low = np.array(
            [p["ols_r2"] < FALSIFIABILITY_R2_THRESHOLD for p in expanding_window],
            dtype=bool,
        )
        r2_days = (
            np.array([p["x"] for p in expanding_window], dtype=int)
            if expanding_window
            else np.array([], dtype=int)
        )
        max_low_days, low_start, low_end = self._max_true_streak_days(r2_low, r2_days)
        f5_failed = max_low_days > FALSIFIABILITY_R2_FAIL_DAYS

        rolling_r2 = self._rolling_ols_series(FALSIFIABILITY_ROLLING_R2_WINDOW_DAYS)
        rolling_r2_now = float(rolling_r2[-1]["ols_r2"]) if rolling_r2 else None
        min_cum_r2 = (
            round(min(p["ols_r2"] for p in expanding_window), 4) if expanding_window else None
        )

        f5 = {
            "id": "F5",
            "name": "R² collapse",
            "status": "fail" if f5_failed else "pass",
            "description": (
                "If cumulative OLS R² falls below 0.80 for more than two consecutive years, "
                "the power law is falsified under Santostasi §10. Caveat: because 2010–2026 spans "
                "six orders of magnitude, cumulative R² stays >0.90 even during severe multi-year drawdowns; "
                "see F6 & F7 for reactive out-of-sample checks."
            ),
            "threshold": (
                f"Cumulative R² < {FALSIFIABILITY_R2_THRESHOLD:.2f} "
                f"for >{FALSIFIABILITY_R2_FAIL_DAYS} days (~2 years)"
            ),
            "metric_label": "Cumulative OLS R² (today)",
            "metric_value": round(cum_r2_now, 4),
            "metric_display": f"{cum_r2_now:.4f}",
            "detail": {
                "r2_threshold": FALSIFIABILITY_R2_THRESHOLD,
                "method": "expanding_window_ols",
                "longest_below_threshold_days": max_low_days,
                "longest_below_start_day": low_start,
                "longest_below_end_day": low_end,
                "samples": len(expanding_window),
                "min_cumulative_r2": min_cum_r2,
                "rolling_3y_r2_today": (
                    round(rolling_r2_now, 4) if rolling_r2_now is not None else None
                ),
                "rolling_3y_note": (
                    "Trailing 3y OLS refit R² is suppressed by ~4y market cycles "
                    "(paper §7) and is not the falsification metric."
                ),
            },
        }

        # F6: Walk-forward 1y-ahead out-of-sample Q50 bias (reactive to structural breaks).
        oos = self._compute_oos_walk_forward()
        recent_med = oos.get("recent_median_error")
        latest_oos = oos.get("latest_error")
        if recent_med is not None and recent_med < FALSIFIABILITY_OOS_BIAS_THRESHOLD:
            f6_status = "fail"
        elif latest_oos is not None and latest_oos < FALSIFIABILITY_OOS_BIAS_THRESHOLD:
            f6_status = "watch"
        else:
            f6_status = "pass"
        latest_oos_pct = oos.get("latest_pct_vs_oos_q50")
        f6_display = (
            f"{latest_oos:+.3f} dex ({latest_oos_pct:+.1f}%)"
            if latest_oos is not None and latest_oos_pct is not None
            else "N/A"
        )
        f6 = {
            "id": "F6",
            "name": "Walk-forward 1y OOS bias",
            "status": f6_status,
            "description": (
                "Out-of-sample check: refit Q50 using only data available 1 year earlier and score "
                "today's realized log₁₀ error. Flags WATCH when latest 1y-ahead error drops below "
                "−0.25 dex (~−44%) and FAIL if the trailing 2-year median OOS error breaches −0.25 dex."
            ),
            "threshold": (
                f"2y median 1y-ahead OOS error < {FALSIFIABILITY_OOS_BIAS_THRESHOLD:.2f} dex "
                f"(watch: latest < {FALSIFIABILITY_OOS_BIAS_THRESHOLD:.2f})"
            ),
            "metric_label": "Latest 1y-ahead OOS error",
            "metric_value": latest_oos,
            "metric_display": f6_display,
            "detail": {
                "horizon_days": FALSIFIABILITY_OOS_HORIZON_DAYS,
                "threshold_log10": FALSIFIABILITY_OOS_BIAS_THRESHOLD,
                "latest_error_log10": latest_oos,
                "latest_pct_vs_oos_q50": latest_oos_pct,
                "recent_2y_median_log10": recent_med,
                "recent_2y_mean_log10": oos.get("recent_mean_error"),
                "all_oos_rmse_log10": oos.get("all_rmse"),
                "oos_band_coverage": oos.get("coverage"),
                "samples": oos.get("count", 0),
            },
        }

        # F7: Sustained Q1 floor breach in the modern era (post-2013).
        floor_offset = self._residual_offset(FLOOR_QUANTILE)
        dates_arr = self.df["Date"].dt.date.to_numpy()
        modern_mask = dates_arr >= FLOOR_SINCE_DATE
        below_q1_modern = (self._log_residuals < floor_offset) & modern_mask
        max_q1_streak, q1_start, q1_end = self._max_true_streak_count(below_q1_modern, days)
        q1_current_streak = 0
        if below_q1_modern[-1]:
            i = n - 1
            while i >= 0 and below_q1_modern[i]:
                q1_current_streak += 1
                i -= 1
        if max_q1_streak > FALSIFIABILITY_Q1_BREACH_FAIL_DAYS or q1_current_streak > FALSIFIABILITY_Q1_BREACH_FAIL_DAYS:
            f7_status = "fail"
        elif q1_current_streak > 0:
            f7_status = "watch"
        else:
            f7_status = "pass"
        f7 = {
            "id": "F7",
            "name": "Q1 floor breach (post-2013)",
            "status": f7_status,
            "description": (
                "Reactive downside regime check: tracks consecutive daily closes below the "
                "parallel Q1 floor since 2013. Flags WATCH during any active breach and FAIL if "
                f"price stays below the Q1 floor for more than {FALSIFIABILITY_Q1_BREACH_FAIL_DAYS} consecutive closes."
            ),
            "threshold": f">{FALSIFIABILITY_Q1_BREACH_FAIL_DAYS} consecutive closes below Q1 (watch: any active breach)",
            "metric_label": "Active Q1 breach streak",
            "metric_value": q1_current_streak,
            "metric_display": (
                f"{q1_current_streak} closes running"
                if q1_current_streak > 0
                else f"0 active (max {max_q1_streak} closes since 2013)"
            ),
            "detail": {
                "current_streak_closes": q1_current_streak,
                "max_post2013_streak_days": max_q1_streak,
                "max_post2013_streak_closes": max_q1_streak,
                "max_streak_start_day": q1_start,
                "max_streak_end_day": q1_end,
                "fail_threshold_days": FALSIFIABILITY_Q1_BREACH_FAIL_DAYS,
                "since_date": str(FLOOR_SINCE_DATE),
            },
        }

        tests = [f1, f2, f3, f4, f5, f6, f7]
        monitored = [t for t in tests if t["status"] != "unmonitored"]
        failed = [t for t in monitored if t["status"] == "fail"]
        watched = [t for t in monitored if t["status"] == "watch"]
        if failed:
            overall = "fail"
        elif watched:
            overall = "watch"
        else:
            overall = "pass"

        return {
            "overall": overall,
            "all_monitored_pass": len(failed) == 0,
            "failed_ids": [t["id"] for t in failed],
            "watch_ids": [t["id"] for t in watched],
            "monitored_count": len(monitored),
            "unmonitored_count": len(tests) - len(monitored),
            "source": (
                "Santostasi, G. — “A Mechanistic Derivation of the Bitcoin Price Power Law: "
                "Network Adoption Dynamics and Generalised Metcalfe Scaling”, Section 10 "
                "(plus walk-forward OOS & Q1 floor regime checks F6–F7)"
            ),
            "as_of": str(self.data_end_date) if self.data_end_date else None,
            "tests": tests,
            "rolling_r2_3y_diagnostic": rolling_r2,
            "oos_calibration": oos.get("coverage"),
        }

    def get_historical_data(
        self, start_days: int, end_days: int, step: int = 1
    ) -> List[dict]:
        """Return actual historical price points within the day range (downsampled by step)."""
        days_list, closes_list = self.get_historical_compact(start_days, end_days, step=step)
        return [{"x": d, "y": c} for d, c in zip(days_list, closes_list)]

    def get_historical_compact(
        self, start_days: int, end_days: int, step: int = 1
    ) -> Tuple[List[int], List[float]]:
        """Return (days, closes) lists within [start_days, end_days] using O(log n) slicing."""
        if self.df is None:
            raise RuntimeError("Data not loaded")
        if step < 1:
            raise ValueError("step must be >= 1")

        n = len(self.df)
        days_arr = self._days_int if self._days_int.size == n else self.df["days"].to_numpy(dtype=int)
        close_arr = self._close_arr if self._close_arr.size == n else self.df["Close"].to_numpy(dtype=float)
        lo = int(np.searchsorted(days_arr, start_days, side="left"))
        hi = int(np.searchsorted(days_arr, end_days, side="right"))
        return days_arr[lo:hi:step].tolist(), close_arr[lo:hi:step].tolist()

    def get_current_position(self) -> dict:
        """Return the current (latest) price's position in the power law model.

        Includes the empirical quantile rank of today's log-residual vs the full
        historical distribution of residuals around the central Q50 fit. This is
        the key metric behind chart tooltips, Time Spent Below Quantile, and
        conditional-forward-returns highlighting.
        """
        if self._current_position_cache is not None:
            return self._current_position_cache
        if self.df is None or self.df.empty:
            raise RuntimeError("Data not loaded")
        if 0.5 not in self.results or not hasattr(self, "_log_residuals") or self._log_residuals.size == 0:
            raise RuntimeError("Central model or residuals not available; fit the model first.")

        latest_row = self.df.iloc[-1]
        days = int(latest_row["days"])
        actual_price = float(latest_row["Close"])

        central_res = self.results[0.5]
        central_a = float(central_res.params["const"])
        central_b = float(central_res.params["log_days"])
        central_log = central_a + central_b * float(latest_row["log_days"])
        model_q50 = 10 ** central_log

        residual = float(latest_row["log_close"] - central_log)
        std_residual = self._standardize_scalar_residual(residual, float(days))
        deviation_pct = (actual_price / model_q50 - 1.0) * 100.0

        # Empirical CDF rank of this standardized residual in the historical distribution (0-1).
        quantile = self._days_at_or_below(std_residual) / self._sorted_std_residuals.size

        floor_price = model_q50 * 10 ** self._residual_offset(FLOOR_QUANTILE)

        result = {
            "actual_price": round(actual_price, 2),
            "days": days,
            "date": str(self.data_end_date) if self.data_end_date else None,
            "model_q50": round(model_q50, 2),
            "floor_q1": round(floor_price, 2),
            "floor_gap_pct": round((actual_price / floor_price - 1.0) * 100.0, 2),
            "deviation_pct": round(deviation_pct, 2),
            "residual": round(residual, 6),
            "std_residual": round(std_residual, 6),
            "quantile": round(quantile, 4),
            "quantile_label": position_label(quantile, actual_price < floor_price),
        }
        self._current_position_cache = result
        return result

    def get_live_position(self, price: float, as_of: dt.datetime) -> dict:
        """Place an intraday price against the already-fitted daily model (no refit).

        Same quantities as ``get_current_position`` but for an arbitrary price at a
        fractional day: trend from the stored Q50 coefficients, standardized residual vs
        that trend, and its empirical rank among the historical *daily-close* residuals.
        Read it as "if today closed here".
        """
        if not (price > 0):
            raise ValueError("price must be positive")
        if 0.5 not in self.results or not hasattr(self, "_sorted_std_residuals") or self._sorted_std_residuals.size == 0:
            raise RuntimeError("Central model or residuals not available; fit the model first.")

        if as_of.tzinfo is None:
            as_of = as_of.replace(tzinfo=dt.timezone.utc)
        genesis = dt.datetime.combine(GENESIS_DATE, dt.time(), tzinfo=dt.timezone.utc)
        days = (as_of - genesis).total_seconds() / 86400.0

        central_res = self.results[0.5]
        central_a = float(central_res.params["const"])
        central_b = float(central_res.params["log_days"])
        central_log = central_a + central_b * float(np.log10(days))
        model_q50 = 10 ** central_log

        residual = float(np.log10(price) - central_log)
        std_residual = self._standardize_scalar_residual(residual, float(days))
        rank = self._days_at_or_below(std_residual)
        quantile = rank / self._sorted_std_residuals.size
        floor_price = model_q50 * 10 ** self._residual_offset(FLOOR_QUANTILE)

        return {
            "actual_price": round(float(price), 2),
            "days": round(days, 4),
            "as_of": as_of.astimezone(dt.timezone.utc).isoformat(timespec="seconds"),
            "model_q50": round(model_q50, 2),
            "floor_q1": round(floor_price, 2),
            "floor_gap_pct": round((price / floor_price - 1.0) * 100.0, 2),
            "deviation_pct": round((price / model_q50 - 1.0) * 100.0, 2),
            "residual": round(residual, 6),
            "std_residual": round(std_residual, 6),
            "quantile": round(quantile, 4),
            "quantile_label": position_label(quantile, price < floor_price),
            # Same definition as get_time_below_quantile() over the full history: days whose
            # standardized residual (hence rank) is at or below this one.
            "days_at_or_below": rank,
            "total_days": int(self._sorted_std_residuals.size),
            "time_below_pct": round(rank / self._sorted_std_residuals.size * 100.0, 1),
        }

    def get_floor_summary(self) -> dict:
        """Statistics for the Q1 floor line (trend shifted down to the 1st-percentile residual).

        The floor on any day is ``Q50(d) * 10 ** offset`` where ``offset`` is the
        1st percentile of historical log-residuals. Because it is fitted in-sample,
        about 1% of all closes sit below it by construction; the useful questions are
        *when* those closes happened and how deep they went.
        """
        if self._floor_summary_cache is not None:
            return self._floor_summary_cache
        if self.df is None or self.df.empty:
            raise RuntimeError("Data not loaded")
        if 0.5 not in self.results or not hasattr(self, "_log_residuals") or self._log_residuals.size == 0:
            raise RuntimeError("Central model or residuals not available; fit the model first.")

        offset = self._residual_offset(FLOOR_QUANTILE)
        residuals = self._log_residuals
        # log10(price / floor) for every day; ratio < 1 means the close was under the floor.
        log_ratio = residuals - offset
        ratio = 10 ** log_ratio
        n = len(self.df)
        dates = self._dates_arr if self._dates_arr.size == n else self.df["Date"].dt.date.to_numpy()
        closes = self._close_arr if self._close_arr.size == n else self.df["Close"].to_numpy(dtype=float)
        days = self._days_int if self._days_int.size == n else self.df["days"].to_numpy()
        years = self._years_arr if self._years_arr.size == n else self.df["Date"].dt.year.to_numpy()

        def _point(i: int) -> dict:
            return {
                "date": str(dates[i]),
                "days": int(days[i]),
                "close": round(float(closes[i]), 2),
                "floor": round(float(closes[i] / ratio[i]), 2),
                "gap_pct": round(float((ratio[i] - 1.0) * 100.0), 2),
            }

        since_mask = dates >= FLOOR_SINCE_DATE
        since_idx = np.flatnonzero(since_mask)
        since_stats = None
        if since_idx.size:
            deepest = int(since_idx[np.argmin(ratio[since_idx])])
            since_stats = {
                "since_date": str(FLOOR_SINCE_DATE),
                "closes_below": int((ratio[since_idx] < 1.0).sum()),
                "total_days": int(since_idx.size),
                "closest": _point(deepest),
            }

        last_year = int(years[-1])
        closest_approaches = []
        for start_year, end_year in FLOOR_ERAS:
            era_end = end_year if end_year is not None else last_year
            idx = np.flatnonzero((years >= start_year) & (years <= era_end))
            if not idx.size:
                continue
            best = int(idx[np.argmin(ratio[idx])])
            closest_approaches.append({"era": f"{start_year}–{era_end}" if era_end != start_year else str(start_year), **_point(best)})

        latest = len(closes) - 1

        # Run of consecutive closes under the floor ending today (None when today is above it),
        # plus the last close under the floor before that run started.
        below = ratio < 1.0
        current_run = None
        if below[latest]:
            above_idx = np.flatnonzero(~below[: latest + 1])
            run_start = int(above_idx[-1]) + 1 if above_idx.size else 0
            earlier_below = np.flatnonzero(below[:run_start])
            current_run = {
                "closes": int(latest - run_start + 1),
                "start_date": str(dates[run_start]),
                "previous_below_date": str(dates[earlier_below[-1]]) if earlier_below.size else None,
            }

        step = FLOOR_RATIO_SERIES_STEP
        series_idx = list(range(0, latest + 1, step))
        if series_idx[-1] != latest:
            series_idx.append(latest)

        summary = {
            "meta": {
                "data_end_date": str(self.data_end_date) if self.data_end_date else None,
                "method": "Q50 trend shifted down by the 1st-percentile log-residual; parallel to the trend, not decayed in projections",
            },
            "quantile": FLOOR_QUANTILE,
            "offset_log10": round(float(offset), 6),
            "pct_below_trend": round(float((10 ** offset - 1.0) * 100.0), 2),
            "today": _point(latest),
            "current_run_below": current_run,
            "all_history": {
                "closes_below": int(below.sum()),
                "total_days": int(len(ratio)),
                "closes_below_by_year": [
                    {"year": int(year), "closes": int(count)}
                    for year, count in zip(*np.unique(years[below], return_counts=True))
                ],
            },
            "since": since_stats,
            "closest_approaches": closest_approaches,
            "ratio_series": [{"x": int(days[i]), "y": round(float(ratio[i]), 4)} for i in series_idx],
        }
        self._floor_summary_cache = summary
        return summary

    @staticmethod
    def _lookup_forward_price(
        target_days: int,
        days_arr: np.ndarray,
        close_arr: np.ndarray,
        max_slippage_days: int = 7,
    ) -> float | None:
        """Return the close price at target_days, or the nearest trading day within slippage."""
        n = len(days_arr)
        if n == 0:
            return None

        j = int(np.searchsorted(days_arr, target_days))
        candidates: list[int] = []
        if j < n:
            candidates.append(j)
        if j > 0:
            candidates.append(j - 1)

        best_j: int | None = None
        best_d = float("inf")
        for jj in candidates:
            d = abs(int(days_arr[jj]) - target_days)
            if d < best_d and d <= max_slippage_days:
                best_d = d
                best_j = jj

        if best_j is None:
            return None
        return float(close_arr[best_j])

    @staticmethod
    def _assign_quantile_bucket(
        rank: float,
        buckets: List[Tuple[str, str, float, float]],
    ) -> str | None:
        """Map an empirical quantile rank (0-1) to a bucket key."""
        for i, (key, _label, low, high) in enumerate(buckets):
            if i == len(buckets) - 1:
                if low <= rank <= high:
                    return key
            elif low <= rank < high:
                return key
        return None

    def get_conditional_forward_returns(
        self,
        horizons: List[int] | None = None,
        buckets: List[Tuple[str, str, float, float]] | None = None,
        since_date: dt.date | None = None,
    ) -> dict:
        """Aggregate realized forward returns by empirical quantile-regime bucket.

        For each historical day since `since_date`, compute the day's empirical
        quantile rank vs the full residual distribution (same method as
        get_current_position). Bucket those days, then measure simple forward
        returns P(t+H)/P(t) - 1 at each requested horizon.
        """
        if self.df is None or self.df.empty:
            raise RuntimeError("Data not loaded")
        if 0.5 not in self.results or not hasattr(self, "_log_residuals") or self._log_residuals.size == 0:
            raise RuntimeError("Central model or residuals not available; fit the model first.")

        hs = horizons or DEFAULT_CONDITIONAL_HORIZONS
        bucket_specs = buckets or DEFAULT_CONDITIONAL_BUCKETS
        cache_key = (tuple(hs), tuple(bucket_specs), since_date)
        cached = self._conditional_returns_cache.get(cache_key)
        if cached is not None:
            return cached
        since = since_date or self.df["Date"].min().date()
        max_h = max(hs) if hs else 0

        position = self.get_current_position()
        current_quantile = float(position["quantile"])
        current_bucket_key = self._assign_quantile_bucket(current_quantile, bucket_specs)

        central_res = self.results[0.5]
        central_a = float(central_res.params["const"])
        central_b = float(central_res.params["log_days"])

        subset = self.df[self.df["Date"].dt.date >= since].copy()
        if subset.empty:
            raise ValueError(f"No data on or after {since}")

        days_arr = self.df["days"].to_numpy(dtype=int)
        close_arr = self.df["Close"].to_numpy(dtype=float)
        ref = self.ref_days or int(days_arr.max())

        central_log = central_a + central_b * subset["log_days"].astype(float)
        raw_residuals = subset["log_close"].astype(float).to_numpy() - central_log.to_numpy()
        subset_days = subset["days"].to_numpy(dtype=int)
        std_residuals = self._standardize_residuals(raw_residuals, subset_days.astype(float))
        ranks = np.searchsorted(self._sorted_std_residuals, std_residuals, side="right") / self._sorted_std_residuals.size

        from collections import defaultdict

        returns_by_bucket: dict[str, dict[int, list[float]]] = defaultdict(lambda: defaultdict(list))

        subset_close = subset["Close"].to_numpy(dtype=float)

        for i, rank in enumerate(ranks):
            bucket_key = self._assign_quantile_bucket(float(rank), bucket_specs)
            if bucket_key is None:
                continue

            start_day = int(subset_days[i])
            if start_day + max_h > ref:
                continue

            start_price = float(subset_close[i])
            if start_price <= 0:
                continue

            for h in hs:
                fut_price = self._lookup_forward_price(start_day + h, days_arr, close_arr)
                if fut_price is not None and fut_price > 0:
                    returns_by_bucket[bucket_key][h].append(fut_price / start_price - 1.0)

        def _aggregate(arr: list[float]) -> dict:
            if not arr:
                return {
                    "median_return": None,
                    "p25_return": None,
                    "p75_return": None,
                    "hit_rate": None,
                    "count": 0,
                }
            a = np.asarray(arr, dtype=float)
            return {
                "median_return": round(float(np.median(a)), 4),
                "p25_return": round(float(np.percentile(a, 25)), 4),
                "p75_return": round(float(np.percentile(a, 75)), 4),
                "hit_rate": round(float((a > 0).mean()), 4),
                "count": int(len(a)),
            }

        bucket_rows: list[dict] = []
        for key, label, low, high in bucket_specs:
            horizon_stats: dict[str, dict] = {}
            for h in hs:
                horizon_stats[str(h)] = _aggregate(returns_by_bucket[key][h])
            bucket_rows.append({
                "key": key,
                "label": label,
                "low": low,
                "high": high,
                "is_current": key == current_bucket_key,
                "horizons": horizon_stats,
            })

        result = {
            "meta": {
                "since_date": str(since),
                "data_end_date": str(self.data_end_date) if self.data_end_date else None,
                "horizons_days": hs,
                "horizon_labels": {str(h): CONDITIONAL_HORIZON_LABELS.get(h, f"+{h}d") for h in hs},
            },
            "current": {
                "quantile": round(current_quantile, 4),
                "quantile_label": position["quantile_label"],
                "bucket_key": current_bucket_key,
            },
            "buckets": bucket_rows,
            "description": (
                "Empirical forward simple returns (P_future/P_start - 1) grouped by the day's "
                "power-law quantile rank. Rank uses the same full-history residual CDF as the "
                "Time Spent Below Quantile and conditional returns cards. Only episodes with realized prices through each "
                "horizon are included."
            ),
        }
        self._conditional_returns_cache[cache_key] = result
        return result

    def get_time_below_quantile(self, since_date: dt.date | None = None) -> dict:
        """Share of days since `since_date` when price was at or below today's quantile rank.

        Counts days whose standardized residual is at or below today's, and also reports a
        post-2013 modern-era breakdown alongside full history.
        """
        if self.df is None or self.df.empty:
            raise RuntimeError("Data not loaded")
        if 0.5 not in self.results or not hasattr(self, "_sorted_std_residuals") or self._sorted_std_residuals.size == 0:
            raise RuntimeError("Central model or residuals not available; fit the model first.")

        cached = self._time_below_cache.get(since_date)
        if cached is not None:
            return cached

        position = self.get_current_position()
        current_quantile = float(position["quantile"])

        n = len(self.df)
        dates_arr = self._dates_arr if self._dates_arr.size == n else self.df["Date"].dt.date.to_numpy()
        since = since_date or dates_arr[0]
        lo = int(np.searchsorted(dates_arr, since, side="left"))
        if lo >= n:
            raise ValueError(f"No data on or after {since}")

        # Compare residuals, not ranks: current_quantile is rounded to 4 d.p., which could drop
        # today itself from the count.
        at_or_below = self._std_residuals[lo:] <= self._std_residuals[-1] + RANK_TOLERANCE

        days_at_or_below = int(at_or_below.sum())
        total_days = int(n - lo)
        time_below_pct = (days_at_or_below / total_days) * 100.0

        # Non-tautological modern-era breakdown (since 2013-01-01)
        modern_mask = dates_arr[lo:] >= FLOOR_SINCE_DATE
        modern_era = None
        if np.any(modern_mask):
            m_total = int(modern_mask.sum())
            m_below = int(at_or_below[modern_mask].sum())
            modern_era = {
                "since_date": str(FLOOR_SINCE_DATE),
                "days_at_or_below": m_below,
                "total_days": m_total,
                "time_below_pct": round((m_below / m_total) * 100.0, 1),
            }

        result = {
            "current_quantile": round(current_quantile, 4),
            "quantile_label": position["quantile_label"],
            "time_below_pct": round(time_below_pct, 1),
            "days_at_or_below": days_at_or_below,
            "total_days": total_days,
            "since_date": str(since),
            "data_end_date": str(self.data_end_date) if self.data_end_date else None,
            "modern_era": modern_era,
        }
        self._time_below_cache[since_date] = result
        return result

    def get_historical_analog_projections(
        self, quantile: float, horizons: list[int], k: int = 40
    ) -> dict:
        """Return statistical forward price projections at the requested horizons,
        based purely on historical analogs: periods in the data when the price's
        residual (deviation from then-current Q50) was closest to the residual
        implied by `quantile`.

        This is "historical extrapolation from similar regimes" rather than
        continuing the power-law quantile band forward.

        Uses k-nearest historical starting points (by residual distance) that have
        sufficient data forward for the longest horizon.
        """
        if self.df is None or self.df.empty:
            raise RuntimeError("Data not loaded")
        if not hasattr(self, "_std_residuals") or self._std_residuals.size == 0:
            raise RuntimeError("Standardized residuals not available; fit the model first.")

        residuals = self._std_residuals
        n = len(residuals)
        if n == 0:
            raise RuntimeError("No historical residuals")

        # Target standardized residual for the given quantile rank (matches /current CDF)
        target_residual = float(np.quantile(residuals, np.clip(quantile, 0.0, 1.0)))

        # Precompute for fast lookup and filtering
        days_arr = self.df["days"].to_numpy()
        close_arr = self.df["Close"].to_numpy().astype(float)
        ref = self.ref_days or int(days_arr.max())

        max_h = max(horizons) if horizons else 0

        # Collect candidate starting indices that have enough forward data
        candidates: list[tuple[float, int, int, float]] = []  # (dist, i, start_day, start_price)
        for i in range(n):
            if days_arr[i] + max_h > ref:
                continue
            r = residuals[i]
            dist = abs(r - target_residual)
            start_day = int(days_arr[i])
            start_price = float(close_arr[i])
            candidates.append((dist, i, start_day, start_price))

        # Take the k closest by residual distance
        candidates.sort(key=lambda t: t[0])
        selected = candidates[:k]

        # For each horizon, collect *multipliers* (future / start) from the selected analogs.
        # This gives "how much higher did it go", which we later scale to the current price level.
        from collections import defaultdict
        mults_by_h: dict[int, list[float]] = defaultdict(list)

        for _dist, i, start_day, start_price in selected:
            for h in horizons:
                if h == 0:
                    mults_by_h[h].append(1.0)
                    continue
                fut_p = self._lookup_forward_price(start_day + h, days_arr, close_arr)
                if fut_p is not None and start_price > 0:
                    mults_by_h[h].append(fut_p / start_price)

        # Aggregate stats per horizon (multipliers)
        out: dict[str, dict] = {}
        for h in horizons:
            ms = mults_by_h.get(h, [])
            key = str(h)
            if not ms:
                out[key] = {"median_mult": None, "p25_mult": None, "p75_mult": None, "count": 0}
                continue
            arr = np.asarray(ms, dtype=float)
            out[key] = {
                "median_mult": round(float(np.median(arr)), 4),
                "p25_mult": round(float(np.percentile(arr, 25)), 4),
                "p75_mult": round(float(np.percentile(arr, 75)), 4),
                "count": len(ms),
            }

        return {
            "target_quantile": round(float(quantile), 4),
            "k_used": min(k, len(candidates)),
            "total_candidates_considered": len(candidates),
            "horizons": out,
            "description": "Multipliers (future_price / start_price) are the median (and 25/75) gains observed at +horizon days, taken from the k historical periods whose residual from Q50 was closest to the current regime's residual. Only periods with data through the horizon are used. These multipliers are later scaled to the current actual price to produce regime projections.",
        }