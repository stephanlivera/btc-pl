import {
  buildLogResiduals,
  computeParallelCurvesLocal,
  FLOOR_QUANTILE,
  formatUtcDate,
  positionLabel,
  sliceHistoricalPoints,
  type ModelCurveParams,
} from './utils';
import { state, GENESIS, MS_PER_DAY } from './state';

// --- API Helpers ---

/**
 * Tag a model URL with the data and fit it belongs to. /health is never cached but the model
 * endpoints are, so an untagged URL could show old figures under a new "Data through" date.
 */
export function versionedUrl(url: string): string {
  if (!state.modelVersion) return url;
  return `${url}${url.includes('?') ? '&' : '?'}v=${encodeURIComponent(state.modelVersion)}`;
}

export async function fetchCurves(
  startDays: number,
  endDays: number,
  step = 7,
  requestedQuantiles?: number[],
  parallel: boolean = true
) {
  const quantiles = requestedQuantiles ?? (state.showBands ? [0.25, 0.5, 0.75] : [0.5]);
  const qs = quantiles.map(q => `quantiles=${q}`).join('&');
  const parallelParam = parallel ? 'true' : 'false';
  const url = versionedUrl(
    `/api/curves?start_days=${startDays}&end_days=${endDays}&step=${step}&${qs}&parallel=${parallelParam}`,
  );

  const res = await fetch(url);
  if (!res.ok) throw new Error(`Backend error: ${res.status}`);
  return res.json();
}

export async function fetchHistorical(startDays: number, endDays: number, step = 1) {
  const url = `/api/historical?start_days=${startDays}&end_days=${endDays}&step=${step}`;
  const res = await fetch(url);
  if (!res.ok) throw new Error(`Backend error: ${res.status}`);
  return res.json();
}

export async function fetchCurrentPosition() {
  const url = versionedUrl('/api/current');
  const res = await fetch(url);
  if (!res.ok) throw new Error(`Backend error: ${res.status}`);
  return res.json();
}

export async function fetchLivePosition() {
  const res = await fetch('/api/live');
  if (!res.ok) throw new Error(`Live price unavailable (${res.status})`);
  return res.json();
}

export async function fetchFloorSummary() {
  const res = await fetch(versionedUrl('/api/floor'));
  if (!res.ok) throw new Error(`Backend error: ${res.status}`);
  return res.json();
}

export async function fetchModelParameters() {
  const res = await fetch(versionedUrl('/api/parameters'));
  if (!res.ok) throw new Error(`Backend error: ${res.status}`);
  return res.json();
}

export async function fetchModelStats() {
  const res = await fetch(versionedUrl('/api/stats'));
  if (!res.ok) throw new Error(`Backend error: ${res.status}`);
  return res.json();
}

export async function fetchMonteCarloCalibration(opts?: {
  includeResiduals?: boolean;
  includeHistory?: boolean;
}) {
  const includeResiduals = opts?.includeResiduals ?? false;
  const includeHistory = opts?.includeHistory ?? false;
  const url = versionedUrl(
    `/api/monte-carlo/calibration?include_residuals=${includeResiduals}&include_history=${includeHistory}`,
  );
  const res = await fetch(url);
  if (!res.ok) throw new Error(`Backend error: ${res.status}`);
  return res.json();
}

// --- Deduplicated in-memory caches (shared across cards & chart controls) ---

let parametersPromise: Promise<any> | null = null;
let parametersKey: string | null = null;
let fullHistoricalPromise: Promise<Array<{ x: number; y: number }>> | null = null;
let fullHistoricalKey: string | null = null;
let currentPositionPromise: Promise<any> | null = null;
let currentPositionKey: string | null = null;

function dataVersionKey(): string {
  return `${state.currentLatestDays}:${state.currentDataEndDate ?? ''}`;
}

function parseCurveParams(paramsData: any): ModelCurveParams | null {
  const q50 = paramsData?.parameters?.[0.5] ?? paramsData?.parameters?.['0.5'];
  if (!q50 || typeof q50.a !== 'number' || typeof q50.b !== 'number') {
    return null;
  }
  const ud = paramsData?.upside_decay;
  const upsideDecay =
    ud &&
    typeof ud.lambda_per_year === 'number' &&
    typeof ud.t0_days === 'number' &&
    typeof ud.min_scale === 'number'
      ? {
          lambdaPerYear: ud.lambda_per_year,
          t0Days: ud.t0_days,
          minScale: ud.min_scale,
        }
      : undefined;
  const rawRq = paramsData?.residual_quantiles ?? {};
  const residualQuantiles: Record<string, number> = {};
  for (const [k, v] of Object.entries(rawRq)) {
    if (typeof v === 'number') residualQuantiles[String(k)] = v;
  }
  return {
    q50: { a: q50.a, b: q50.b },
    residualQuantiles,
    upsideDecay,
  };
}

export function fetchModelParametersShared(): Promise<any> {
  const key = dataVersionKey();
  if (!parametersPromise || parametersKey !== key) {
    parametersKey = key;
    parametersPromise = fetchModelParameters()
      .then((data) => {
        const parsed = parseCurveParams(data);
        if (parsed) {
          state.curveParams = parsed;
          state.q50Model = {
            intercept: parsed.q50.a,
            slope: parsed.q50.b,
            upsideDecay: parsed.upsideDecay,
          };
        }
        return data;
      })
      .catch((err) => {
        parametersPromise = null;
        throw err;
      });
  }
  return parametersPromise;
}

/**
 * Fetch the full daily price history ONCE in compact columnar format and slice in memory
 * for every card, chart range, CAGR table, glance stats, and Monte Carlo history.
 */
export function fetchFullHistoricalShared(): Promise<Array<{ x: number; y: number }>> {
  const key = dataVersionKey();
  if (fullHistoricalKey === key && state.fullHistoricalPoints.length > 0) {
    return Promise.resolve(state.fullHistoricalPoints);
  }
  if (!fullHistoricalPromise || fullHistoricalKey !== key) {
    fullHistoricalKey = key;
    // Drop the previous version now, or callers during this fetch would get it under the new key.
    state.fullHistoricalPoints = [];
    const url = versionedUrl(
      `/api/historical?start_days=0&end_days=${state.currentLatestDays}&step=1&format=compact`,
    );
    fullHistoricalPromise = fetch(url)
      .then(async (res) => {
        if (!res.ok) throw new Error(`Backend error: ${res.status}`);
        const data = await res.json();
        let points: Array<{ x: number; y: number }>;
        if (Array.isArray(data?.days) && Array.isArray(data?.closes)) {
          const n = Math.min(data.days.length, data.closes.length);
          points = new Array(n);
          for (let i = 0; i < n; i++) {
            points[i] = { x: data.days[i], y: data.closes[i] };
          }
        } else {
          points = data?.points ?? [];
        }
        if (fullHistoricalKey === key) state.fullHistoricalPoints = points;
        return points;
      })
      .catch((err) => {
        fullHistoricalPromise = null;
        throw err;
      });
  }
  return fullHistoricalPromise;
}

export async function getHistoricalRangeShared(
  startDays: number,
  endDays: number,
): Promise<Array<{ x: number; y: number }>> {
  const all = await fetchFullHistoricalShared();
  return sliceHistoricalPoints(all, startDays, endDays);
}

export function fetchCurrentPositionShared(): Promise<any> {
  const key = dataVersionKey();
  if (!currentPositionPromise || currentPositionKey !== key) {
    currentPositionKey = key;
    currentPositionPromise = fetchCurrentPosition().catch((err) => {
      currentPositionPromise = null;
      throw err;
    });
  }
  return currentPositionPromise;
}

/**
 * Compute parallel quantile curves client-side from cached /parameters (0 network calls),
 * falling back to GET /curves if any requested quantile offset isn't cached.
 */
export async function getParallelCurvesLocalOrFetch(
  startDays: number,
  endDays: number,
  step: number,
  quantiles: number[],
): Promise<{ curves: Record<string, Array<{ x: number; y: number }>> }> {
  await fetchModelParametersShared();
  if (state.curveParams) {
    const local = computeParallelCurvesLocal(
      state.curveParams,
      startDays,
      endDays,
      step,
      quantiles,
    );
    if (local) {
      return { curves: local };
    }
  }
  return fetchCurves(startDays, endDays, step, quantiles, true);
}

/**
 * Load Q50 coefficients + full-history residuals for tooltip / snapshot quantile ranks.
 * Reuses the single shared /parameters and full /historical fetches (zero extra network calls).
 */
export async function ensureQuantileRankContext() {
  const cacheKey = dataVersionKey();
  if (state.quantileContextKey === cacheKey && state.fullLogResiduals.length > 0 && state.q50Model) {
    return;
  }

  const [, allPoints] = await Promise.all([
    fetchModelParametersShared(),
    fetchFullHistoricalShared(),
  ]);

  if (!state.q50Model) {
    throw new Error('Q50 model parameters unavailable from /parameters');
  }

  state.fullLogResiduals = buildLogResiduals(allPoints, state.q50Model);
  state.quantileContextKey = cacheKey;
}

/** Cache GET /current position so mobile snapshot + cards share one Q-label. */
export function cacheCurrentPosition(pos: Record<string, unknown> | null | undefined) {
  if (!pos || typeof pos.quantile !== 'number') {
    return;
  }
  const label =
    typeof pos.quantile_label === 'string' && pos.quantile_label
      ? pos.quantile_label
      : positionLabel(
          pos.quantile,
          typeof pos.actual_price === 'number' && typeof pos.floor_q1 === 'number' && pos.actual_price < pos.floor_q1,
        );
  state.currentPosition = {
    quantile: pos.quantile,
    quantile_label: label,
    model_q50: typeof pos.model_q50 === 'number' ? pos.model_q50 : undefined,
    deviation_pct: typeof pos.deviation_pct === 'number' ? pos.deviation_pct : undefined,
    actual_price: typeof pos.actual_price === 'number' ? pos.actual_price : undefined,
    floor_q1: typeof pos.floor_q1 === 'number' ? pos.floor_q1 : undefined,
    floor_gap_pct: typeof pos.floor_gap_pct === 'number' ? pos.floor_gap_pct : undefined,
  };
}

/** Returns the list of quantiles we should request from the backend based on current toggles */
export function getRequestedQuantiles(): number[] {
  const qs = new Set<number>([0.5]);
  if (state.showFloor) {
    qs.add(FLOOR_QUANTILE);
  }
  if (state.showBands) {
    qs.add(0.25);
    qs.add(0.75);
  }
  if (state.showOuterBands) {
    qs.add(0.10);
    qs.add(0.90);
  }
  return Array.from(qs).sort((a, b) => a - b);
}

/**
 * Fetches the actual latest day from the backend (/health) so the UI
 * automatically stays in sync after running update_data.py.
 * Falls back to the previous hardcoded value if the backend is unreachable.
 */
export async function fetchLatestDataDay(): Promise<number> {
  try {
    const res = await fetch('/api/health');
    if (!res.ok) throw new Error('Health check failed');

    const data = await res.json();
    if (data.data_end_date) {
      // data_end_date is in YYYY-MM-DD format
      const endDate = new Date(data.data_end_date + 'T00:00:00Z');
      const days = Math.floor((endDate.getTime() - GENESIS.getTime()) / MS_PER_DAY);
      if (days > 0) {
        state.currentLatestDays = days;
        state.currentDataEndDate = data.data_end_date;
        state.modelVersion = [data.data_end_date, data.last_fit_date].filter(Boolean).join('_');
        return days;
      }
    }
  } catch (e) {
    console.warn('Could not fetch latest data date from backend, using fallback value.', e);
  }
  return state.currentLatestDays;
}

/**
 * Updates UI elements that display data freshness using the value
 * fetched from the backend. Called after fetchLatestDataDay().
 */
export function updateDataFreshnessDisplay() {
  if (!state.currentDataEndDate) {
    return;
  }

  const dateEl = document.getElementById('data-freshness-date');
  if (dateEl) {
    const date = new Date(state.currentDataEndDate + 'T00:00:00Z');
    // Phones show just "Dec 29"; the rest stays available to screen readers.
    dateEl.textContent = formatUtcDate(date, { month: 'short', day: 'numeric' });
    const year = document.createElement('span');
    year.className = 'freshness-long';
    year.textContent = `, ${date.getUTCFullYear()}`;
    dateEl.append(year);

    const pill = document.getElementById('data-freshness-pill');
    if (pill) {
      const daysOld = Math.floor((Date.now() - date.getTime()) / (1000 * 60 * 60 * 24));
      if (daysOld <= 7) {
        pill.classList.add('is-fresh');
      }
    }
  }
}
