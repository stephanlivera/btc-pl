/**
 * Ornstein–Uhlenbeck residual Monte Carlo around the Q50 power-law trend.
 *
 * Discrete daily step (dt = 1 day):
 *   r_next = r - kappa * (r - mu) * dt + sigma * sqrt(dt) * Z
 *   kappa  = ln(2) / halfLifeDays
 *
 * mode is reserved so a residual-bootstrap generator can be added later
 * without changing the Q50 projection or chart contract.
 */

export const DAYS_PER_MONTH = 365.25 / 12;
export const DT_DAILY = 1;
export const DEFAULT_HALF_LIFE_MONTHS = 10;
export const DEFAULT_VOL_SCALE = 1;
export const DEFAULT_VOL_REGIME: VolRegime = 'recent_4y';
export const DEFAULT_INCLUDE_TREND_UNCERTAINTY = true;
export const DEFAULT_N_PATHS = 250;
export const STUDENT_T_DF = 5;
export const SAMPLE_PATH_COUNT = 16;

export type ResidualProcessMode = 'ou';
export type ShockDist = 'normal' | 'student_t';
export type VolRegime = 'recent_4y' | 'full_history';
export type HorizonKey = '1y' | '2y' | '5y' | 'eoy2030' | 'eoy2035';

export const MC_HORIZONS: ReadonlyArray<{ key: HorizonKey; label: string }> = [
  { key: '1y', label: '1Y' },
  { key: '2y', label: '2Y' },
  { key: '5y', label: '5Y' },
  { key: 'eoy2030', label: 'End-2030' },
  { key: 'eoy2035', label: 'End-2035' },
];

export const MC_PATH_COUNTS = [100, 250, 500, 1000] as const;

export interface SimulateConfig {
  mode: ResidualProcessMode;
  nSteps: number;
  nPaths: number;
  r0: number;
  mu: number;
  kappa: number;
  sigma: number;
  dt: number;
  q50a: number;
  q50b: number;
  startDays: number;
  softFloor: boolean;
  floorValue: number;
  shock: ShockDist;
  studentDf: number;
  seed: number;
  outputStep: number;
  samplePathCount: number;
  spotPrice: number;
  trendSamples?: Array<[number, number]>;
}

export interface EnsembleResult {
  mode: ResidualProcessMode;
  days: number[];
  trend: number[];
  median: number[];
  q10: number[];
  q25: number[];
  q75: number[];
  q90: number[];
  samplePaths: number[][];
  summary: {
    horizonDays: number;
    nPaths: number;
    spotPrice: number;
    terminalMedian: number;
    terminalP10: number;
    terminalP90: number;
    trendAtHorizon: number;
    medianVsTrendPct: number | null;
    medianCagr: number | null;
    pctPathsAboveSpot: number;
    pctPathsAboveTrend: number;
  };
}

export function halfLifeDaysFromMonths(months: number): number {
  return months * DAYS_PER_MONTH;
}

export function kappaFromHalfLifeDays(halfLifeDays: number): number {
  if (halfLifeDays <= 0) throw new Error('halfLifeDays must be positive');
  return Math.LN2 / halfLifeDays;
}

export function getEndOfYearDays(year: number): number {
  const genesis = Date.UTC(2009, 0, 3);
  const dec31 = Date.UTC(year, 11, 31);
  return Math.floor((dec31 - genesis) / (1000 * 60 * 60 * 24));
}

export function horizonEndDays(key: HorizonKey, currentDays: number): number {
  const minEnd = currentDays + 30;
  switch (key) {
    case '1y':
      return currentDays + Math.round(365.25);
    case '2y':
      return currentDays + Math.round(2 * 365.25);
    case '5y':
      return currentDays + Math.round(5 * 365.25);
    case 'eoy2030':
      return Math.max(minEnd, getEndOfYearDays(2030));
    case 'eoy2035':
      return Math.max(minEnd, getEndOfYearDays(2035));
    default:
      return currentDays + Math.round(5 * 365.25);
  }
}

export function outputStepForHorizon(nSteps: number): number {
  return nSteps <= 400 ? 3 : 7;
}

export function q50LogPrice(a: number, b: number, days: number): number {
  return a + b * Math.log10(days);
}

export function q50Price(a: number, b: number, days: number): number {
  return 10 ** q50LogPrice(a, b, days);
}

export function mulberry32(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

export function gaussian(rng: () => number): number {
  let u = 0;
  let v = 0;
  while (u === 0) u = rng();
  while (v === 0) v = rng();
  return Math.sqrt(-2 * Math.log(u)) * Math.cos(2 * Math.PI * v);
}

/** Unit-variance Student-t via normal / sqrt(chi²/ν). */
export function studentT(rng: () => number, df: number): number {
  if (df <= 2) throw new Error('student-t df must be > 2');
  const z0 = gaussian(rng);
  let chi = 0;
  for (let i = 0; i < df; i++) {
    const z = gaussian(rng);
    chi += z * z;
  }
  const t = z0 / Math.sqrt(chi / df);
  return t / Math.sqrt(df / (df - 2));
}

export function sampleShock(rng: () => number, shock: ShockDist, df: number): number {
  return shock === 'student_t' ? studentT(rng, df) : gaussian(rng);
}

export function applySoftFloor(r: number, floor: number): number {
  if (r >= floor) return r;
  return Math.max(2 * floor - r, floor);
}

export function ouStep(
  r: number,
  mu: number,
  kappa: number,
  sigma: number,
  dt: number,
  z: number,
): number {
  if (kappa > 0) {
    const phi = Math.exp(-kappa * dt);
    const stepSigma = sigma * Math.sqrt((1 - phi * phi) / (2 * kappa));
    return mu + (r - mu) * phi + stepSigma * z;
  }
  return r + sigma * Math.sqrt(dt) * z;
}

export function downsampleIndices(nSteps: number, outputStep: number): number[] {
  const step = Math.max(1, outputStep);
  const idx: number[] = [];
  for (let i = 0; i <= nSteps; i += step) idx.push(i);
  if (idx[idx.length - 1] !== nSteps) idx.push(nSteps);
  return idx;
}

export function percentile(sorted: ArrayLike<number>, p: number): number {
  if (sorted.length === 0) return NaN;
  const idx = (sorted.length - 1) * p;
  const lo = Math.floor(idx);
  const hi = Math.ceil(idx);
  if (lo === hi) return sorted[lo];
  return sorted[lo] * (hi - idx) + sorted[hi] * (idx - lo);
}

function samplePathIndices(nPaths: number, count: number): number[] {
  const n = Math.max(0, Math.min(count, nPaths));
  if (n === 0) return [];
  if (n === 1) return [0];
  const out: number[] = [];
  for (let i = 0; i < n; i++) {
    out.push(Math.round((i * (nPaths - 1)) / (n - 1)));
  }
  return out;
}

export function simulateEnsemble(config: SimulateConfig): EnsembleResult {
  if (config.mode !== 'ou') {
    throw new Error(`Unsupported residual process mode: ${config.mode}`);
  }

  const {
    nSteps,
    nPaths,
    r0,
    mu,
    kappa,
    sigma,
    dt,
    q50a,
    q50b,
    startDays,
    softFloor,
    floorValue,
    shock,
    studentDf,
    seed,
    outputStep,
    samplePathCount,
    spotPrice,
    trendSamples,
  } = config;

  const rng = mulberry32(seed);
  const useTrendUncertainty = Array.isArray(trendSamples) && trendSamples.length > 0;
  const trendRng = useTrendUncertainty ? mulberry32((seed ^ 0x9e3779b9) >>> 0) : null;
  const outIdx = downsampleIndices(nSteps, outputStep);
  const outLen = outIdx.length;

  const days = new Array<number>(outLen);
  const logDaysOut = new Float64Array(outLen);
  const trend = new Array<number>(outLen);
  for (let i = 0; i < outLen; i++) {
    const d = startDays + outIdx[i];
    days[i] = d;
    const ld = Math.log10(d);
    logDaysOut[i] = ld;
    trend[i] = 10 ** (q50a + q50b * ld);
  }

  const columns: Float64Array[] = Array.from({ length: outLen }, () => new Float64Array(nPaths));
  const sampleIdx = samplePathIndices(nPaths, samplePathCount);
  const sampleLookup = new Int32Array(nPaths).fill(-1);
  for (let i = 0; i < sampleIdx.length; i++) sampleLookup[sampleIdx[i]] = i;
  const samplePaths: number[][] = sampleIdx.map(() => new Array<number>(outLen));
  const terminal = new Float64Array(nPaths);

  const phi = kappa > 0 ? Math.exp(-kappa * dt) : 1;
  const stepSigma = kappa > 0 ? sigma * Math.sqrt((1 - phi * phi) / (2 * kappa)) : sigma * Math.sqrt(dt);
  const drift = mu * (1 - phi);
  const logStartDays = Math.log10(startDays);
  const spotAnchor =
    spotPrice > 0 ? spotPrice : 10 ** (q50a + q50b * logStartDays + r0);
  const logSpot = Math.log10(Math.max(spotAnchor, 0.01));
  const clampedSpot = Math.max(0.01, spotAnchor);
  const isStudentT = shock === 'student_t';

  for (let p = 0; p < nPaths; p++) {
    let aPath = q50a;
    let bPath = q50b;
    let r = r0;
    if (useTrendUncertainty && trendRng && trendSamples) {
      const pair = trendSamples[Math.floor(trendRng() * trendSamples.length)];
      aPath = pair[0];
      bPath = pair[1];
      r = logSpot - (aPath + bPath * logStartDays);
    }
    const sampleSlot = sampleLookup[p];
    let nextCol = 0;
    let nextStep = outIdx[0];

    for (let t = 0; t <= nSteps; t++) {
      if (t === nextStep) {
        const price =
          t === 0 && useTrendUncertainty
            ? clampedSpot
            : Math.max(0.01, 10 ** (aPath + bPath * logDaysOut[nextCol] + r));
        columns[nextCol][p] = price;
        if (sampleSlot !== -1) samplePaths[sampleSlot][nextCol] = price;
        if (t === nSteps) terminal[p] = price;
        nextCol += 1;
        nextStep = nextCol < outLen ? outIdx[nextCol] : -1;
      }
      if (t === nSteps) break;
      const z = isStudentT ? studentT(rng, studentDf) : gaussian(rng);
      r = drift + r * phi + stepSigma * z;
      if (softFloor && r < floorValue) {
        r = 2 * floorValue - r;
        if (r < floorValue) r = floorValue;
      }
    }
  }

  const median: number[] = new Array(outLen);
  const q10: number[] = new Array(outLen);
  const q25: number[] = new Array(outLen);
  const q75: number[] = new Array(outLen);
  const q90: number[] = new Array(outLen);

  for (let i = 0; i < outLen; i++) {
    const col = columns[i];
    col.sort();
    q10[i] = percentile(col, 0.1);
    q25[i] = percentile(col, 0.25);
    median[i] = percentile(col, 0.5);
    q75[i] = percentile(col, 0.75);
    q90[i] = percentile(col, 0.9);
  }

  const trendEnd = trend[trend.length - 1];
  const medianEnd = median[median.length - 1];
  const years = nSteps / 365.25;
  const spot = spotPrice > 0 ? spotPrice : median[0];
  const cagr = years > 0 && spot > 0 ? (medianEnd / spot) ** (1 / years) - 1 : null;
  let aboveSpot = 0;
  let aboveTrend = 0;
  for (const px of terminal) {
    if (px > spot) aboveSpot += 1;
    if (px > trendEnd) aboveTrend += 1;
  }

  return {
    mode: 'ou',
    days,
    trend,
    median,
    q10,
    q25,
    q75,
    q90,
    samplePaths,
    summary: {
      horizonDays: nSteps,
      nPaths,
      spotPrice: spot,
      terminalMedian: medianEnd,
      terminalP10: q10[q10.length - 1],
      terminalP90: q90[q90.length - 1],
      trendAtHorizon: trendEnd,
      medianVsTrendPct: trendEnd > 0 ? (medianEnd / trendEnd - 1) * 100 : null,
      medianCagr: cagr,
      pctPathsAboveSpot: (aboveSpot / nPaths) * 100,
      pctPathsAboveTrend: (aboveTrend / nPaths) * 100,
    },
  };
}

export interface MonteCarloCalibration {
  meta: {
    data_end_date: string | null;
    ref_days: number | null;
    mode: ResidualProcessMode;
    note?: string;
  };
  trend: { a: number; b: number; bootstrap_samples?: Array<[number, number]> };
  current: {
    days: number;
    date: string | null;
    price: number;
    residual: number;
    model_q50: number;
  };
  ou: {
    mu: number;
    sigma: number;
    sigma_recent_4y?: number;
    sigma_full_history?: number;
    vol_regime?: VolRegime;
    residual_floor_q1?: number;
    residual_floor_minus_2sigma: number;
    residual_std: number;
    suggested_half_life_months: number | null;
    defaults: {
      half_life_months: number;
      vol_scale: number;
      vol_regime?: VolRegime;
      include_trend_uncertainty?: boolean;
      n_paths: number;
      horizon: string;
      soft_floor: boolean;
      shock: ShockDist;
    };
  };
  history: { points: Array<{ x: number; y: number }> };
  residual_series?: { days: number[]; values: number[] };
}

export function resolveBaseSigma(calib: MonteCarloCalibration, regime: VolRegime = DEFAULT_VOL_REGIME): number {
  if (regime === 'full_history' && typeof calib.ou.sigma_full_history === 'number') {
    return calib.ou.sigma_full_history;
  }
  if (regime === 'recent_4y' && typeof calib.ou.sigma_recent_4y === 'number') {
    return calib.ou.sigma_recent_4y;
  }
  return calib.ou.sigma;
}

export function buildSimulateConfig(
  calib: MonteCarloCalibration,
  opts: {
    horizonKey: HorizonKey;
    halfLifeMonths: number;
    volScale: number;
    volRegime?: VolRegime;
    includeTrendUncertainty?: boolean;
    nPaths: number;
    softFloor: boolean;
    shock: ShockDist;
    seed: number;
  },
): SimulateConfig {
  const startDays = calib.current.days;
  const endDays = horizonEndDays(opts.horizonKey, startDays);
  const nSteps = Math.max(1, endDays - startDays);
  const trendNow = q50LogPrice(calib.trend.a, calib.trend.b, startDays);
  const r0 = Math.log10(Math.max(calib.current.price, 0.01)) - trendNow;
  const baseSigma = resolveBaseSigma(calib, opts.volRegime ?? DEFAULT_VOL_REGIME);
  const floorValue =
    typeof calib.ou.residual_floor_q1 === 'number'
      ? calib.ou.residual_floor_q1
      : calib.ou.residual_floor_minus_2sigma;
  const includeTrendUnc = opts.includeTrendUncertainty ?? DEFAULT_INCLUDE_TREND_UNCERTAINTY;
  const trendSamples =
    includeTrendUnc && Array.isArray(calib.trend.bootstrap_samples) && calib.trend.bootstrap_samples.length > 0
      ? calib.trend.bootstrap_samples
      : undefined;
  return {
    mode: 'ou',
    nSteps,
    nPaths: opts.nPaths,
    r0,
    mu: 0,
    kappa: kappaFromHalfLifeDays(halfLifeDaysFromMonths(opts.halfLifeMonths)),
    sigma: baseSigma * opts.volScale,
    dt: DT_DAILY,
    q50a: calib.trend.a,
    q50b: calib.trend.b,
    startDays,
    softFloor: opts.softFloor,
    floorValue,
    shock: opts.shock,
    studentDf: STUDENT_T_DF,
    seed: opts.seed,
    outputStep: outputStepForHorizon(nSteps),
    samplePathCount: SAMPLE_PATH_COUNT,
    spotPrice: calib.current.price,
    trendSamples,
  };
}
