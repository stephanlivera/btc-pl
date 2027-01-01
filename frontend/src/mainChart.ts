import { Chart } from './chart';
import {
  daysToDate,
  formatPrice,
  getTimeTickValues,
  findNearestPoint,
  getCurveValue,
  computeChartYAxisLimits,
  computeParallelPriceAtDay,
  computeUnroundedPriceAtDay,
  computePointQuantileRank,
  positionLabel,
  quantileLabel,
  sliceHistoricalPoints,
  formatUtcDate,
  formatTimeTickLabel,
  getLogLadderTicks,
  TIGHT_LOG_STEPS,
  FLOOR_QUANTILE,
  FLOOR_LABEL,
} from './utils';
import { state, END_OF_2035_DAYS } from './state';
import {
  getParallelCurvesLocalOrFetch,
  getHistoricalRangeShared,
  ensureQuantileRankContext,
  getRequestedQuantiles,
} from './api';
import { setChartError, setChartLoading, updateRangeButtons } from './ui';
import { terminal as T, terminalChartBackgroundPlugin } from './theme';
import { chartAnimationDuration } from './motion';
import {
  clampView,
  dayAtFraction,
  decimateMinMax,
  formatViewTick,
  getViewTicks,
  isSameView,
  lerpView,
  logSpacedDays,
  lowerBound,
  padPriceRange,
  priceExtent,
  type Point,
  type View,
} from './viewport';
import type { GestureHost } from './chartGestures';

// --- Time Range Logic ---

export function getVisibleRanges(range: 'all' | '5y' | '3y' | '1y') {
  const historyEnd = state.currentLatestDays;
  let historyStart: number;
  let curveEnd: number;

  switch (range) {
    case 'all':
      historyStart = 800;                    // roughly 2011
      curveEnd = END_OF_2035_DAYS;           // project out to end of 2035
      break;
    case '5y':
      historyStart = Math.max(800, historyEnd - Math.round(5 * 365.25));
      curveEnd = historyEnd + Math.round(5 * 365.25);
      break;
    case '3y':
      historyStart = Math.max(800, historyEnd - Math.round(3 * 365.25));
      curveEnd = historyEnd + Math.round(3 * 365.25);
      break;
    case '1y':
    default:
      historyStart = Math.max(800, historyEnd - 365);
      curveEnd = historyEnd + 365;
  }

  return {
    historyStart,
    historyEnd,
    curveStart: historyStart,
    curveEnd,
  };
}

// --- Chart Rendering ---

function formatTooltipDate(date: Date, narrow: boolean): string {
  return formatUtcDate(
    date,
    narrow
      ? { month: 'short', day: 'numeric', year: 'numeric' }
      : { year: 'numeric', month: 'long', day: 'numeric' },
  );
}

function formatTooltipQuantileLine(quantile: number, price: number): string {
  const label = quantile === FLOOR_QUANTILE ? FLOOR_LABEL : quantile === 0.5 ? 'Trend Q50' : quantileLabel(quantile);
  return `${label} ${formatPrice(price)}`;
}

function curveFor(curves: Record<string, any>, quantile: number): Point[] | undefined {
  return curves[String(quantile)] ?? curves[quantile];
}

/** Model price on an exact day; the curves in state only have a point every 7 days. */
function modelPriceAt(quantile: number, day: number): number | null {
  const exact = state.curveParams ? computeParallelPriceAtDay(state.curveParams, day, quantile) : null;
  return exact ?? getCurveValue(curveFor(state.lastCurves, quantile), day, 30);
}

/** The daily close on a day, or null (future days, gaps). */
function closeOn(day: number): Point | null {
  const points = state.lastHistoricalPoints;
  const point = points[lowerBound(points, day - 0.5)];
  return point && point.x <= day + 0.5 ? point : null;
}

export function buildTooltipPriceLine(hist: { x: number; y: number }): string {
  let line = formatPrice(hist.y);
  if (state.q50Model && state.fullLogResiduals.length > 0) {
    const rank = computePointQuantileRank(
      state.fullLogResiduals,
      state.q50Model,
      hist.x,
      hist.y,
    );
    const floor = modelPriceAt(FLOOR_QUANTILE, hist.x);
    if (rank) line += ` · ${positionLabel(rank.quantile, floor != null && hist.y < floor)}`;
  }
  return line;
}

/** Quantiles to list in a tooltip or readout, high to low so the order matches the chart. */
function readoutQuantiles(narrow: boolean): number[] {
  const showInner = state.showBands;
  // On narrow charts with both band toggles on, show the inner corridor only.
  const showOuter = state.showOuterBands && !(narrow && showInner);
  return [
    ...(showOuter ? [0.9] : []),
    ...(showInner ? [0.75] : []),
    0.5,
    ...(showInner ? [0.25] : []),
    ...(showOuter ? [0.1] : []),
    ...(state.showFloor ? [FLOOR_QUANTILE] : []),
  ];
}

function buildTooltipModelLines(x: number, narrow: boolean): string[] {
  return readoutQuantiles(narrow).flatMap((q) => {
    const price = modelPriceAt(q, x);
    return price == null ? [] : [formatTooltipQuantileLine(q, price)];
  });
}

// --- Crosshair readout (touch) ---

export interface ChartReadout {
  day: number;
  date: string;
  close: number | null;
  /** Empirical position of the close, e.g. "Q12" or "below Q1". */
  position: string | null;
  trend: number | null;
  floor: number | null;
  /** Close against trend and floor, in percent. */
  trendGap: number | null;
  floorGap: number | null;
  band: { label: string; low: number; high: number } | null;
}

/** Everything the crosshair shows for the day nearest to a position on the time axis. */
export function buildChartReadout(position: number): ChartReadout {
  const day = Math.round(position);
  const close = closeOn(day)?.y ?? null;
  const trend = modelPriceAt(0.5, day);
  const floor = modelPriceAt(FLOOR_QUANTILE, day);
  const gap = (model: number | null) => (close != null && model ? (close / model - 1) * 100 : null);

  let positionText: string | null = null;
  if (close != null && state.q50Model && state.fullLogResiduals.length > 0) {
    const rank = computePointQuantileRank(state.fullLogResiduals, state.q50Model, day, close);
    if (rank) positionText = positionLabel(rank.quantile, floor != null && close < floor);
  }

  const edges: [number, number] | null = state.showBands ? [0.25, 0.75] : state.showOuterBands ? [0.1, 0.9] : null;
  const low = edges && modelPriceAt(edges[0], day);
  const high = edges && modelPriceAt(edges[1], day);

  return {
    day,
    date: formatTooltipDate(daysToDate(day), true),
    close,
    position: positionText,
    trend,
    floor,
    trendGap: gap(trend),
    floorGap: gap(floor),
    band: edges && low && high ? { label: `${quantileLabel(edges[0])}–${quantileLabel(edges[1])}`, low, high } : null,
  };
}

function readoutPrice(value: number): string {
  return value >= 100 ? `$${Math.round(value).toLocaleString('en-US')}` : formatPrice(value);
}

function renderReadout(r: ChartReadout): string {
  const row = (kind: string, name: string, value: string, note = '') =>
    `<div class="chart-readout-row"><span class="chart-readout-name chart-readout-name--${kind}">${name}</span>` +
    `<span class="chart-readout-value">${value}</span><span class="chart-readout-note">${note}</span></div>`;
  const gap = (pct: number | null) => (pct == null ? '' : `${pct >= 0 ? '+' : '−'}${Math.abs(pct).toFixed(1)}%`);
  return (
    `<div class="chart-readout-date">${r.date}${r.close == null ? ' · projection' : ''}</div>` +
    (r.close == null ? '' : row('close', 'Close', readoutPrice(r.close), r.position ?? '')) +
    (r.trend == null ? '' : row('trend', 'Trend', readoutPrice(r.trend), gap(r.trendGap))) +
    (r.floor == null ? '' : row('floor', 'Floor', readoutPrice(r.floor), gap(r.floorGap))) +
    (r.band ? `<div class="chart-readout-band">${r.band.label} ${formatPrice(r.band.low)}–${formatPrice(r.band.high)}</div>` : '')
  );
}

let floorHatchPattern: CanvasPattern | null = null;

/** Diagonal hatch for the zone under the Q1 floor (texture, so it never reads as another band). */
function getFloorHatchPattern(): CanvasPattern | string {
  if (floorHatchPattern) return floorHatchPattern;
  if (typeof document === 'undefined') return T.floorFill;
  const tile = document.createElement('canvas');
  tile.width = tile.height = 8;
  const g = tile.getContext('2d');
  if (!g) return T.floorFill;
  g.strokeStyle = T.floorFill;
  g.lineWidth = 1;
  g.beginPath();
  g.moveTo(-2, 10); g.lineTo(10, -2);
  g.moveTo(-2, 2); g.lineTo(2, -2);
  g.moveTo(6, 10); g.lineTo(10, 6);
  g.stroke();
  floorHatchPattern = g.createPattern(tile, 'repeat');
  return floorHatchPattern ?? T.floorFill;
}

/**
 * Shade the area between two quantile curves. Painted directly instead of with Chart.js's Filler,
 * which needs two extra invisible datasets per corridor: a third of the work of a pan frame.
 */
function drawCorridor(ctx: CanvasRenderingContext2D, chart: any, upper?: Point[], lower?: Point[], color?: string): void {
  if (!upper?.length || !lower?.length || !color) return;
  const { x, y } = chart.scales;
  ctx.beginPath();
  for (const p of upper) ctx.lineTo(x.getPixelForValue(p.x), y.getPixelForValue(p.y));
  for (let i = lower.length - 1; i >= 0; i--) ctx.lineTo(x.getPixelForValue(lower[i].x), y.getPixelForValue(lower[i].y));
  ctx.closePath();
  ctx.fillStyle = color;
  ctx.fill();
}

/** Dots only when closes are far enough apart to tell them from the line. */
function closeLineStyle(visibleCloses: number): { pointRadius: number; tension: number } {
  return { pointRadius: visibleCloses > 400 ? 0 : 1.5, tension: 0.1 };
}

export function buildMainChartDatasets(curvesData: any, historicalData: any): any[] {
  const datasets: any[] = [];
  const curves = curvesData?.curves ?? {};

  if (historicalData?.points?.length) {
    datasets.push({
      label: 'Daily close',
      data: historicalData.points,
      borderColor: T.cyan,
      backgroundColor: T.cyan,
      borderWidth: 2,
      ...closeLineStyle(historicalData.points.length),
      pointHoverRadius: 4,
      order: 4,
    });
  }

  const floor = curveFor(curves, FLOOR_QUANTILE);
  if (state.showFloor && floor) {
    datasets.push({
      label: 'Floor (Q1)',
      data: floor,
      borderColor: T.floor,
      backgroundColor: getFloorHatchPattern(),
      fill: 'start',
      borderWidth: 2,
      pointRadius: 0,
      tension: 0,
      order: 3,
    });
  }

  if (curves[0.5]) {
    datasets.push({
      label: 'Trend (Q50)',
      data: curves[0.5],
      borderColor: T.accent,
      borderWidth: 3,
      pointRadius: 0,
      tension: 0,
      order: 2,
    });
  }

  if (state.showOuterBands && curves[0.1]) {
    datasets.push({
      label: 'Q10–Q90',
      data: curves[0.1],
      borderColor: 'rgba(245, 158, 11, 0.35)',
      borderWidth: 1.5,
      borderDash: [2, 4],
      pointRadius: 0,
      tension: 0,
      order: 3,
    });
  }
  if (state.showOuterBands && curves[0.9]) {
    datasets.push({
      label: '_q90',
      data: curves[0.9],
      borderColor: 'rgba(245, 158, 11, 0.35)',
      borderWidth: 1.5,
      borderDash: [2, 4],
      pointRadius: 0,
      tension: 0,
      order: 1,
    });
  }

  if (state.showBands && curves[0.25]) {
    datasets.push({
      label: 'Q25–Q75',
      data: curves[0.25],
      borderColor: 'rgba(245, 158, 11, 0.55)',
      borderWidth: 2,
      borderDash: [5, 3],
      pointRadius: 0,
      tension: 0,
      order: 3,
    });
  }
  if (state.showBands && curves[0.75]) {
    datasets.push({
      label: '_q75',
      data: curves[0.75],
      borderColor: 'rgba(245, 158, 11, 0.55)',
      borderWidth: 2,
      borderDash: [5, 3],
      pointRadius: 0,
      tension: 0,
      order: 1,
    });
  }

  return datasets;
}

export function drawTodayPriceCallout(
  ctx: CanvasRenderingContext2D,
  todayPx: number,
  yPx: number,
  priceStr: string,
  dateStr: string,
  chartArea: { left: number; right: number; top: number; bottom: number }
): void {
  const padX = 8;
  const padY = 5;
  const boxW = 88;
  const boxH = 34;

  ctx.beginPath();
  ctx.arc(todayPx, yPx, 4.5, 0, Math.PI * 2);
  ctx.fillStyle = T.cyan;
  ctx.fill();
  ctx.strokeStyle = T.cyanDim;
  ctx.lineWidth = 2;
  ctx.stroke();

  let left = todayPx + 12;
  if (left + boxW > chartArea.right - 6) {
    left = todayPx - boxW - 12;
  }
  let top = yPx - boxH / 2;
  top = Math.max(chartArea.top + 6, Math.min(top, chartArea.bottom - boxH - 6));

  ctx.fillStyle = T.calloutBg;
  ctx.strokeStyle = T.calloutBorder;
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.roundRect(left, top, boxW, boxH, 6);
  ctx.fill();
  ctx.stroke();

  ctx.textAlign = 'left';
  ctx.textBaseline = 'top';
  ctx.fillStyle = T.textMuted;
  ctx.font = '500 9px "IBM Plex Sans", system-ui, sans-serif';
  ctx.fillText(dateStr, left + padX, top + padY);
  ctx.fillStyle = T.cyan;
  ctx.font = '600 12px "IBM Plex Mono", monospace';
  ctx.fillText(priceStr, left + padX, top + padY + 13);
}

// --- Responsive layout ---

/** Charts narrower than this (phones in portrait) get the compact layout. */
const NARROW_CHART_PX = 560;
/** Charts lower than this (phones in landscape) drop the axis titles and tighten their spacing. */
const LOW_CHART_PX = 420;

let isNarrow = false;
/** Narrow or low: small spacing and short axis labels. */
let isCompact = false;

const LINE_END_FONT = (strong: boolean) => `${strong ? 600 : 400} 10px "IBM Plex Mono", monospace`;

function lineEndSpecs(): Array<{ q: number; name: string; strong: boolean; color: string }> {
  return [
    { q: 0.9, name: 'Q90', strong: false, color: T.textMuted, show: state.showOuterBands },
    { q: 0.75, name: 'Q75', strong: false, color: T.textMuted, show: state.showBands },
    { q: 0.5, name: 'Trend', strong: true, color: T.accent, show: true },
    { q: 0.25, name: 'Q25', strong: false, color: T.textMuted, show: state.showBands },
    { q: 0.1, name: 'Q10', strong: false, color: T.textMuted, show: state.showOuterBands },
    { q: FLOOR_QUANTILE, name: 'Floor', strong: true, color: T.floor, show: state.showFloor },
  ].filter((s) => s.show);
}

/**
 * Right-hand padding for the line-end labels: name and projected value on wide charts, only the
 * name on narrow ones. Names are measured, so a fallback font cannot clip them either.
 */
function lineEndLabelPadding(ctx: CanvasRenderingContext2D): number {
  if (!isNarrow) return 96;
  ctx.save();
  const widths = lineEndSpecs().map((s) => {
    ctx.font = LINE_END_FONT(s.strong);
    return ctx.measureText(s.name).width;
  });
  ctx.restore();
  return Math.ceil(Math.max(...widths)) + 9;
}

/** "$1.00M" → "$1M", "$5.0k" → "$5k": the same value in less axis width. */
export function compactPriceTick(value: number): string {
  return formatPrice(value).replace(/\.0+([Mk]?)$/, '$1').replace(/(\.[1-9])0([Mk])$/, '$1$2');
}

/** Options that depend on the chart's size; applied on creation and whenever it is resized. */
function applyLayout(chart: any, width: number, height: number): void {
  isNarrow = width < NARROW_CHART_PX;
  const o = chart.options;
  isCompact = isNarrow || height < LOW_CHART_PX;
  o.layout.padding.right = lineEndLabelPadding(chart.ctx);
  o.scales.x.title.display = !isCompact;
  o.scales.y.title.display = !isCompact;
  o.scales.x.grid.tickLength = o.scales.y.grid.tickLength = isCompact ? 4 : 8;
  o.scales.y.ticks.padding = isCompact ? 3 : 6;

  const legend = o.plugins.legend;
  legend.position = isNarrow ? 'bottom' : 'top';
  legend.align = isNarrow ? 'center' : 'end';
  legend.labels.font.size = isNarrow ? 9 : 10;
  legend.labels.padding = isCompact ? 6 : 14;
  legend.labels.pointStyleWidth = isNarrow ? 12 : 22;
}

/**
 * Label each model line where it leaves the plot ("Trend $583k", "Floor $285k"), so the
 * projection can be read without hovering. Labels are nudged apart when lines converge.
 */
function drawLineEndLabels(ctx: CanvasRenderingContext2D, chart: any): void {
  const { chartArea, scales } = chart;
  // A range button's labels read off the last weekly model point, as they always have.
  const { min, max } = scales.x;
  const labelDay = state.customView ? max : min + Math.floor((max - min) / 7) * 7;

  const items = lineEndSpecs()
    .map((s) => {
      const value = modelPriceAt(s.q, labelDay);
      return value == null ? null : { ...s, value, y: scales.y.getPixelForValue(value) };
    })
    .filter((s): s is NonNullable<typeof s> => s != null && s.y >= chartArea.top - 2 && s.y <= chartArea.bottom + 2)
    .sort((a, b) => a.y - b.y);

  const minGap = 13;
  for (let i = 1; i < items.length; i++) {
    if (items[i].y - items[i - 1].y < minGap) items[i].y = items[i - 1].y + minGap;
  }
  // Pushed past the bottom edge: shift back up.
  for (let i = items.length - 1, limit = chartArea.bottom; i >= 0; i--, limit -= minGap) {
    if (items[i].y > limit) items[i].y = limit;
  }

  ctx.textAlign = 'left';
  ctx.textBaseline = 'middle';
  for (const item of items) {
    const x = chartArea.right + 6;
    ctx.font = LINE_END_FONT(item.strong);
    if (isNarrow) {
      // No room for the colour dash, so the name itself carries the line's colour.
      ctx.fillStyle = item.color;
      ctx.fillText(item.name, x, item.y);
      continue;
    }
    if (item.strong) {
      ctx.fillStyle = item.color;
      ctx.fillRect(x, item.y - 1, 8, 2);
    }
    ctx.fillStyle = item.strong ? T.text : T.textMuted;
    ctx.fillText(`${item.name} ${formatPrice(item.value)}`, x + (item.strong ? 12 : 0), item.y);
  }
}

/** Tick positions and labels the x-axis must use; module-level so the very first build sees them. */
let xTicks: number[] = [];
let xTickLabel: (day: number) => string = String;

/** Touch crosshair, pinned to a day so it stays on its date while the chart pans. */
let readout: ChartReadout | null = null;
/** A mouse drag is in progress: no hover tooltip or crosshair. */
let dragging = false;

/** Lines, dots and axis tags of the touch crosshair; the figures are in the #chart-readout panel. */
function drawTouchCrosshair(ctx: CanvasRenderingContext2D, chart: any): void {
  if (!readout) return;
  const { chartArea: area, scales } = chart;
  const x = scales.x.getPixelForValue(readout.day);
  if (x < area.left - 1 || x > area.right + 1) return;
  const price = readout.close ?? readout.trend;

  ctx.strokeStyle = 'rgba(148, 163, 184, 0.75)';
  ctx.lineWidth = 1;
  ctx.setLineDash([4, 3]);
  ctx.beginPath();
  ctx.moveTo(x, area.top);
  ctx.lineTo(x, area.bottom);
  const y = price == null ? null : scales.y.getPixelForValue(price);
  if (y != null && y >= area.top && y <= area.bottom) {
    ctx.moveTo(area.left, y);
    ctx.lineTo(area.right, y);
  }
  ctx.stroke();
  ctx.setLineDash([]);

  const dots: Array<[number | null, string]> = [
    [state.showFloor ? readout.floor : null, T.floor],
    [readout.trend, T.accent],
    [readout.close, T.cyan],
  ];
  for (const [value, color] of dots) {
    if (value == null) continue;
    const py = scales.y.getPixelForValue(value);
    if (py < area.top || py > area.bottom) continue;
    ctx.beginPath();
    ctx.arc(x, py, 4, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.fill();
    ctx.strokeStyle = T.cardInset;
    ctx.lineWidth = 1.5;
    ctx.stroke();
  }

  const tag = (text: string, cx: number, cy: number) => {
    ctx.font = '600 10px "IBM Plex Mono", monospace';
    const w = Math.ceil(ctx.measureText(text).width) + 8;
    const left = Math.max(1, Math.min(cx - w / 2, chart.width - w - 1));
    ctx.fillStyle = T.textMuted;
    ctx.beginPath();
    ctx.roundRect(left, cy - 8, w, 16, 3);
    ctx.fill();
    ctx.fillStyle = T.bg;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(text, left + w / 2, cy + 0.5);
  };
  tag(formatUtcDate(daysToDate(readout.day)), x, area.bottom + 11);
  if (price != null && y != null && y >= area.top && y <= area.bottom) {
    tag(compactPriceTick(price), area.left / 2, y);
  }
}

const mainChartDecorationsPlugin = {
  id: 'mainChartDecorations',
  beforeEvent() {
    return !dragging; // Chart.js skips the event, so no tooltip follows the drag
  },
  afterEvent(chart: any, args: any) {
    const event = args.event;
    if (!args.inChartArea || event.type === 'mouseout') {
      if ((chart as any)._crosshairX != null) {
        (chart as any)._crosshairX = null;
        args.changed = true;
      }
      return;
    }
    if (event.x != null && (chart as any)._crosshairX !== event.x) {
      (chart as any)._crosshairX = event.x;
      args.changed = true;
    }
  },
  beforeDatasetsDraw(chart: any) {
    const xScale = chart.scales?.x;
    const { chartArea } = chart;
    if (!xScale || !chartArea) return;

    const todayPx = xScale.getPixelForValue(state.currentLatestDays);
    const ctx = chart.ctx;

    ctx.save();

    if (todayPx < chartArea.right) {
      const left = Math.max(todayPx, chartArea.left);
      ctx.fillStyle = T.todayFill;
      ctx.fillRect(left, chartArea.top, chartArea.right - left, chartArea.bottom - chartArea.top);
    }

    if (todayPx >= chartArea.left && todayPx <= chartArea.right) {
      ctx.strokeStyle = T.todayLine;
      ctx.lineWidth = 1;
      ctx.setLineDash([5, 5]);
      ctx.beginPath();
      ctx.moveTo(todayPx, chartArea.top);
      ctx.lineTo(todayPx, chartArea.bottom);
      ctx.stroke();
      ctx.setLineDash([]);
    }

    const curves = dataWindow?.curves ?? {};
    ctx.beginPath();
    ctx.rect(chartArea.left, chartArea.top, chartArea.right - chartArea.left, chartArea.bottom - chartArea.top);
    ctx.clip();
    if (state.showOuterBands) drawCorridor(ctx, chart, curves['0.9'], curves['0.1'], T.corridorOuter);
    if (state.showBands) drawCorridor(ctx, chart, curves['0.75'], curves['0.25'], T.corridorInner);

    ctx.restore();
  },
  afterDatasetsDraw(chart: any) {
    const xScale = chart.scales?.x;
    const yScale = chart.scales?.y;
    const { chartArea } = chart;
    if (!xScale || !yScale || !chartArea) return;

    const ctx = chart.ctx;
    const todayPx = xScale.getPixelForValue(state.currentLatestDays);

    ctx.save();

    if (todayPx >= chartArea.left + 28 && todayPx <= chartArea.right - 4) {
      ctx.font = '600 10px Inter, system-ui, sans-serif';
      ctx.fillStyle = T.textMuted;
      ctx.font = '600 10px "IBM Plex Mono", monospace';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'top';
      ctx.fillText('TODAY', todayPx, chartArea.top + 8);
    }

    const todayPoint = findNearestPoint(state.lastHistoricalPoints, state.currentLatestDays, 3);
    const live = state.livePosition;
    let liveDrawn = false;
    if (live && todayPoint) {
      // Intraday marker: dashed link from the last close to a hollow live dot, which
      // takes the price callout. Display only — not part of the fitted series.
      const lx = xScale.getPixelForValue(live.days);
      const ly = yScale.getPixelForValue(live.actual_price);
      const cx = xScale.getPixelForValue(todayPoint.x);
      const cy = yScale.getPixelForValue(todayPoint.y);
      if (lx >= chartArea.left && lx <= chartArea.right && ly >= chartArea.top + 20 && ly <= chartArea.bottom - 20) {
        ctx.strokeStyle = T.cyan;
        ctx.lineWidth = 1.5;
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(cx, cy);
        ctx.lineTo(lx, ly);
        ctx.stroke();
        ctx.setLineDash([]);
        const time = new Date(live.as_of).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit', timeZone: 'UTC' });
        drawTodayPriceCallout(ctx, lx, ly, formatPrice(live.actual_price), `Live ${time} UTC`, chartArea);
        ctx.beginPath();
        ctx.arc(lx, ly, 3, 0, Math.PI * 2);
        ctx.fillStyle = T.calloutBg;
        ctx.fill();
        liveDrawn = true;
      }
    }
    if (
      !liveDrawn &&
      todayPoint &&
      todayPx >= chartArea.left &&
      todayPx <= chartArea.right
    ) {
      const yPx = yScale.getPixelForValue(todayPoint.y);
      if (yPx >= chartArea.top + 20 && yPx <= chartArea.bottom - 20) {
        const dateStr = formatUtcDate(daysToDate(todayPoint.x), { month: 'short', day: 'numeric' });
        drawTodayPriceCallout(ctx, todayPx, yPx, formatPrice(todayPoint.y), dateStr, chartArea);
      }
    }

    drawLineEndLabels(ctx, chart);

    drawTouchCrosshair(ctx, chart);

    const crosshairX = (chart as any)._crosshairX;
    if (crosshairX != null && crosshairX >= chartArea.left && crosshairX <= chartArea.right) {
      ctx.strokeStyle = 'rgba(148, 163, 184, 0.28)';
      ctx.lineWidth = 1;
      ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(crosshairX, chartArea.top);
      ctx.lineTo(crosshairX, chartArea.bottom);
      ctx.stroke();
      ctx.setLineDash([]);
    }

    ctx.restore();
  },
};

// --- View engine ---
//
// The chart always shows one view (time range + price limits). Gestures only store the view they
// want; one requestAnimationFrame callback per frame applies the latest one. Applying a view moves
// the scales and calls chart.update('none'). Datasets hold a thinned window around the view and
// are refilled only when the view leaves that window or the zoom level changes a lot.

interface PriceLimits {
  min: number;
  max: number;
}
interface Frame {
  view: View;
  price: PriceLimits;
}

const VIEW_ANIMATION_MS = 280;
/** Time constant for the price axis easing towards its fit while panning or zooming. */
const PRICE_EASE_MS = 60;
/** Extra data loaded on each side of the view, as a fraction of its width. */
const WINDOW_MARGIN = 0.4;

let shown: Frame | null = null;
let shownAt = 0;
let tween: { from: Frame; to: Frame; startedAt: number } | null = null;
let frameRequest = 0;
let redrawOnly = true;
let dataWindow: { view: View; logSpan: number; curves: Record<string, Point[]> } | null = null;
/** Widest y-axis so far in a custom view, so changing labels do not shift the plot mid-gesture. */
let yAxisWidth = 0;

/** Everything that can be shown: first close to the end of the projection. */
function viewExtent(): View {
  const first = state.lastHistoricalPoints[0]?.x ?? 800;
  return {
    start: Math.min(first, 800),
    end: Math.max(END_OF_2035_DAYS, getVisibleRanges('5y').curveEnd),
  };
}

function targetView(): View {
  if (state.customView) return state.customView;
  const range = getVisibleRanges(state.currentRange);
  return { start: range.curveStart, end: range.curveEnd };
}

/** Range buttons keep their usual price limits; custom views fit whatever is visible. */
function priceLimitsFor(view: View): PriceLimits {
  if (!state.customView) {
    return computeChartYAxisLimits(
      state.lastHistoricalPoints,
      state.lastCurves,
      view.start,
      view.end,
      state.currentRange,
      { includeInnerBands: state.showBands, includeOuterBands: state.showOuterBands, includeFloor: state.showFloor },
    );
  }
  const live = state.livePosition;
  const extent = priceExtent(
    [
      state.lastHistoricalPoints,
      ...getRequestedQuantiles().map((q) => curveFor(state.lastCurves, q)),
      live ? [{ x: live.days, y: live.actual_price }] : undefined,
    ],
    view,
  );
  return extent ? padPriceRange(extent) : (shown?.price ?? { min: 0.01, max: 10_000_000 });
}

function plotWidth(): number {
  const chart = state.chart;
  const area = chart?.chartArea;
  return area && area.right > area.left ? area.right - area.left : Math.max(200, (chart?.width ?? 400) - 90);
}

/** Datasets for a window around the view, thinned to what the plot can resolve. */
function buildWindowDatasets(view: View): any[] {
  const extent = viewExtent();
  const logSpan = Math.log(view.end / view.start);
  const margin = Math.exp(logSpan * WINDOW_MARGIN);
  const window = {
    start: Math.max(extent.start, view.start / margin),
    end: Math.min(extent.end, view.end * margin),
  };
  const width = plotWidth();

  // The curves are almost straight on log-log axes, so a phone needs few points. Wide charts get
  // more, because the hover tooltip snaps to them in the projection area.
  const pointsPerView = isNarrow ? 48 : Math.max(120, Math.round(width / 2.5));
  const days = logSpacedDays(window, Math.ceil((pointsPerView * Math.log(window.end / window.start)) / logSpan));
  const curves: Record<string, Point[]> = {};
  for (const q of getRequestedQuantiles()) {
    const exact = state.curveParams && computeUnroundedPriceAtDay(state.curveParams, days[0], q) != null;
    curves[String(q)] = exact
      ? days.map((x) => ({ x, y: computeUnroundedPriceAtDay(state.curveParams!, x, q)! }))
      : sliceHistoricalPoints(curveFor(state.lastCurves, q) ?? [], window.start, window.end);
  }

  dataWindow = { view: window, logSpan, curves };

  const closes = sliceHistoricalPoints(state.lastHistoricalPoints, window.start, window.end);
  const visible = lowerBound(closes, view.end) - lowerBound(closes, view.start);
  const datasets = buildMainChartDatasets({ curves }, { points: decimateMinMax(closes, logSpan / width / 2) });
  if (datasets[0]?.label === 'Daily close') Object.assign(datasets[0], closeLineStyle(visible));
  return datasets;
}

function windowCovers(view: View): boolean {
  if (!dataWindow) return false;
  const extent = viewExtent();
  const zoom = Math.log(view.end / view.start) / dataWindow.logSpan;
  return (
    zoom > 0.6 &&
    zoom < 1.6 &&
    (view.start >= dataWindow.view.start || dataWindow.view.start <= extent.start) &&
    (view.end <= dataWindow.view.end || dataWindow.view.end >= extent.end)
  );
}

/** Refill the existing datasets in place, which keeps legend state (hidden series) intact. */
function refillDatasets(view: View): void {
  const current = state.chart.data.datasets;
  buildWindowDatasets(view).forEach((fresh, i) => Object.assign(current[i], fresh));
}

function setTicks(view: View): void {
  if (!state.customView && !tween && !isNarrow) {
    // Range buttons on wide charts: log-spaced for All, annual for 3y/5y, bi-monthly for 1y.
    xTicks = getTimeTickValues(view.start, view.end);
    xTickLabel = (day) => formatTimeTickLabel(day, view.start, view.end);
    return;
  }
  // Labels are 10px mono (6px per character): "2027" on long views, "Mar ’24" or "Jan 15" on short ones.
  const minGap = !isNarrow ? 56 : view.end - view.start > 500 ? 34 : 50;
  xTicks = getViewTicks(view, plotWidth(), minGap);
  xTickLabel = (day) => formatViewTick(day, xTicks);
}

function applyFrame(frame: Frame): void {
  const chart = state.chart;
  shown = frame;
  if (!windowCovers(frame.view)) refillDatasets(frame.view);
  setTicks(frame.view);
  const { x, y } = chart.options.scales;
  x.min = frame.view.start;
  x.max = frame.view.end;
  y.min = frame.price.min;
  y.max = frame.price.max;
  if (readout && (readout.day < frame.view.start || readout.day > frame.view.end)) readout = null;
  chart.update('none');
  syncOverlays();
}

/** One step of the price axis towards its fit; exact once it is within a fraction of a pixel. */
function easePrice(from: PriceLimits, to: PriceLimits, elapsed: number): PriceLimits {
  const t = chartAnimationDuration(1) === 0 ? 1 : 1 - Math.exp(-elapsed / PRICE_EASE_MS);
  const step = (a: number, b: number) => {
    const gap = Math.log(b / a);
    return Math.abs(gap) < 0.002 ? b : a * Math.exp(gap * t);
  };
  return { min: step(from.min, to.min), max: step(from.max, to.max) };
}

function onFrame(now: number): void {
  frameRequest = 0;
  if (!state.chart || !shown) return;
  if (redrawOnly) {
    state.chart.draw();
    syncOverlays();
    return;
  }

  let frame: Frame;
  let settled: boolean;
  if (tween) {
    const t = Math.max(0, Math.min(1, (now - tween.startedAt) / VIEW_ANIMATION_MS));
    const eased = 1 - Math.pow(1 - t, 3);
    const mix = (a: number, b: number) => a * Math.pow(b / a, eased);
    settled = t >= 1;
    frame = settled
      ? tween.to
      : {
          view: lerpView(tween.from.view, tween.to.view, eased),
          price: {
            min: mix(tween.from.price.min, tween.to.price.min),
            max: mix(tween.from.price.max, tween.to.price.max),
          },
        };
    if (settled) tween = null;
  } else {
    const view = targetView();
    const fit = priceLimitsFor(view);
    // After a pause the last frame is long ago; start easing from one frame's worth of time.
    const price = easePrice(shown.price, fit, Math.min(50, Math.max(8, now - shownAt)));
    settled = price.min === fit.min && price.max === fit.max;
    frame = { view, price };
  }
  shownAt = now;
  applyFrame(frame);
  redrawOnly = true;
  if (!settled) requestFrame();
}

function requestFrame(drawOnly = false): void {
  if (!drawOnly) redrawOnly = false;
  if (!frameRequest) frameRequest = requestAnimationFrame(onFrame);
}

/** Glide from what is on screen to the target view and its price limits. */
function animateToTarget(): void {
  const view = targetView();
  const to = { view, price: priceLimitsFor(view) };
  const unchanged =
    shown && isSameView(shown.view, view) && shown.price.min === to.price.min && shown.price.max === to.price.max;
  tween =
    shown && !unchanged && chartAnimationDuration(1) > 0
      ? { from: shown, to, startedAt: performance.now() }
      : null;
  if (!tween && shown) shown = to;
  requestFrame();
}

function setCustomView(view: View, animate = false): void {
  const next = clampView(view, viewExtent());
  if (isSameView(next, targetView())) return; // e.g. zooming out at full extent is not "custom"
  const wasCustom = state.customView != null;
  state.customView = next;
  if (!wasCustom) updateRangeButtons();
  if (animate) {
    animateToTarget();
  } else {
    tween = null;
    requestFrame();
  }
}

/** Back to the selected range; its button lights up again. */
export function resetMainChartView(): void {
  if (!state.customView) return;
  state.customView = null;
  readout = null;
  updateRangeButtons();
  animateToTarget();
}

// --- HTML over the canvas: Reset button and crosshair readout ---

let overlayKey = '';

function syncOverlays(): void {
  const chart = state.chart;
  const container = document.getElementById('main-chart-container');
  if (!chart?.chartArea || !container) return;

  const { left, right, top, bottom } = chart.chartArea;
  const canvas: HTMLCanvasElement = chart.canvas;
  const key = [canvas.offsetLeft, canvas.offsetTop, left, right, top, bottom, chart.width, chart.height].join();
  if (key !== overlayKey) {
    overlayKey = key;
    const set = (name: string, px: number) => container.style.setProperty(name, `${Math.round(px)}px`);
    set('--plot-left', canvas.offsetLeft + left);
    set('--plot-top', canvas.offsetTop + top);
    set('--plot-right', container.clientWidth - canvas.offsetLeft - right);
    set('--plot-bottom', container.clientHeight - canvas.offsetTop - bottom);
  }

  document.getElementById('chart-reset-btn')?.classList.toggle('hidden', !state.customView);

  const panel = document.getElementById('chart-readout');
  if (!panel) return;
  panel.classList.toggle('hidden', !readout);
  if (readout) {
    panel.innerHTML = renderReadout(readout);
    // Sit on the other half of the plot from the finger.
    const x = chart.scales.x.getPixelForValue(readout.day);
    panel.classList.toggle('chart-readout--right', x < (left + right) / 2);
  }
}

/** Connects chartGestures.ts to the view engine. */
export const mainChartGestureHost: GestureHost = {
  plot: () => state.chart?.chartArea ?? null,
  view: targetView,
  extent: viewExtent,
  setView: setCustomView,
  resetView: resetMainChartView,
  showCrosshair(canvasX) {
    if (!shown || !state.chart) return;
    const { left, right } = state.chart.chartArea;
    const fraction = Math.max(0, Math.min(1, (canvasX - left) / (right - left)));
    const day = Math.round(dayAtFraction(shown.view, fraction));
    readout = buildChartReadout(Math.max(Math.ceil(shown.view.start), Math.min(Math.floor(shown.view.end), day)));
    requestFrame(true);
  },
  hideCrosshair() {
    if (!readout) return;
    readout = null;
    requestFrame(true);
  },
  crosshairVisible: () => readout != null,
  setDragging(active) {
    dragging = active;
    state.chart?.canvas.classList.toggle('is-dragging', active);
    if (!active || !state.chart) return;
    readout = null;
    state.chart._crosshairX = null;
    state.chart.setActiveElements([]);
    state.chart.tooltip?.setActiveElements([], { x: 0, y: 0 });
  },
  isExpanded: () => document.getElementById('main-chart-card')?.classList.contains('is-expanded') ?? false,
};

// --- Chart creation ---

/** Take new data and draw it, in the custom view if there is one, otherwise in the selected range. */
export function renderChart(curvesData: any, historicalData: any): void {
  // Full source data; the chart itself only gets a thinned window of it.
  state.lastHistoricalPoints = historicalData?.points ?? [];
  state.lastCurves = curvesData?.curves ?? {};

  const canvas = document.getElementById('chart') as HTMLCanvasElement;
  if (!canvas) return;

  if (state.chart && shown) {
    // Band toggles change the set of datasets, so replace them at the current position first.
    state.chart.data.datasets = buildWindowDatasets(shown.view);
    state.chart.options.layout.padding.right = lineEndLabelPadding(state.chart.ctx);
    if (readout) readout = buildChartReadout(readout.day);
    applyFrame(shown);
    animateToTarget();
    return;
  }

  const view = targetView();
  shown = { view, price: priceLimitsFor(view) };
  isNarrow = canvas.parentElement!.clientWidth < NARROW_CHART_PX;
  setTicks(view);
  createChart(canvas, shown);
  // The first layout settles the plot width, which decides tick density and thinning.
  dataWindow = null;
  applyFrame(shown);
  // Canvas text does not redraw by itself when the web fonts arrive.
  void document.fonts?.ready.then(() => {
    applyLayout(state.chart, state.chart.width, state.chart.height);
    requestFrame();
  });
}

function createChart(canvas: HTMLCanvasElement, frame: Frame): void {
  const axisTitle = (text: string) => ({
    display: true,
    text,
    color: T.textMuted,
    font: { family: "'IBM Plex Sans', sans-serif", size: 11 },
  });
  const tickFont = { family: "'IBM Plex Mono', monospace", size: 10 };

  state.chart = new Chart(canvas, {
    type: 'line',
    plugins: [
      terminalChartBackgroundPlugin,
      mainChartDecorationsPlugin,
      {
        id: 'mainChartLayout',
        // Runs before the first layout and before every resize layout.
        beforeInit: (chart: any) => applyLayout(chart, canvas.parentElement!.clientWidth, canvas.parentElement!.clientHeight),
        resize(chart: any, args: any) {
          applyLayout(chart, args.size.width, args.size.height);
          dataWindow = null;
          yAxisWidth = 0;
          if (shown) requestFrame();
        },
      },
    ],
    data: { datasets: buildWindowDatasets(frame.view) },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      // The view engine animates the scales itself; Chart.js would animate every point.
      animation: false,
      // Hover is for the mouse; touch has its own crosshair (chartGestures.ts). Click is for the legend.
      events: ['mousemove', 'mouseout', 'click'],
      interaction: { mode: 'nearest', axis: 'x', intersect: false },
      layout: { padding: { right: 96 } },
      scales: {
        x: {
          type: 'logarithmic',
          min: frame.view.start,
          max: frame.view.end,
          title: axisTitle('Year'),
          grid: { color: T.grid, tickLength: 8 },
          ticks: {
            color: T.textDim,
            font: tickFont,
            autoSkip: false,
            maxRotation: 0,
            callback: (value: string | number) => xTickLabel(Number(value)),
          },
          // Exact tick positions: on a logarithmic scale Chart.js generates its own, which
          // repeated year labels (2022, 2022, 2022).
          afterBuildTicks: (axis: any) => {
            if (xTicks.length > 0) axis.ticks = xTicks.map((value) => ({ value }));
          },
        },
        y: {
          type: 'logarithmic',
          min: frame.price.min,
          max: frame.price.max,
          title: axisTitle('Price (USD)'),
          grid: { color: T.grid, tickLength: 8 },
          border: { color: T.border },
          // 1–2–5 ladder ($10k, $20k, $50k, …) instead of Chart.js's every-mantissa log ticks.
          afterBuildTicks: (axis: any) => {
            let ladder = getLogLadderTicks(axis.min, axis.max);
            // Zoomed in, 1–2–5 can leave only two or three lines: add the steps between.
            if (state.customView && ladder.length < 4) ladder = getLogLadderTicks(axis.min, axis.max, TIGHT_LOG_STEPS);
            if (ladder.length >= 3) axis.ticks = ladder.map((value: number) => ({ value }));
          },
          afterFit: (axis: any) => {
            yAxisWidth = state.customView ? Math.max(yAxisWidth, axis.width) : axis.width;
            axis.width = yAxisWidth;
          },
          ticks: {
            color: T.textDim,
            font: tickFont,
            padding: 6,
            callback: (value: string | number) =>
              isCompact ? compactPriceTick(Number(value)) : formatPrice(Number(value)),
          },
        },
      },
      plugins: {
        legend: {
          display: true,
          position: 'top',
          align: 'end',
          labels: {
            color: T.textMuted,
            font: { family: "'IBM Plex Sans', sans-serif", size: 10 },
            usePointStyle: true,
            pointStyle: 'line',
            pointStyleWidth: 22,
            padding: 14,
            filter: (item: any) => !String(item.text).startsWith('_'),
          },
        },
        tooltip: {
          // 'nearest' + axis:'x' follows the mouse along the time axis. All visible datasets
          // take part, so there are good candidates in the projection area too.
          mode: 'nearest',
          axis: 'x',
          intersect: false,
          filter: (item: any) => !String(item.dataset.label).startsWith('_'),
          backgroundColor: T.tooltipBg,
          borderColor: T.tooltipBorder,
          titleFont: { family: "'IBM Plex Mono', monospace", size: 12, weight: 600 },
          bodyFont: { family: "'IBM Plex Mono', monospace", size: 11 },
          borderWidth: 1,
          padding: 10,
          titleSpacing: 6,
          bodySpacing: 4,
          caretPadding: 6,
          boxPadding: 4,
          callbacks: {
            title: (tooltipItems: any[]) =>
              tooltipItems.length ? formatTooltipDate(daysToDate(tooltipItems[0].raw.x), isNarrow) : '',
            label: () => '', // fully custom body via afterBody
            afterBody: (tooltipItems: any[]) => {
              if (!tooltipItems.length) return [];
              const x = tooltipItems[0].raw.x;
              const hist = closeOn(x);
              const lines: string[] = [];
              if (hist) lines.push(buildTooltipPriceLine(hist));
              lines.push(...buildTooltipModelLines(x, isNarrow));
              if (hist && state.showFloor) {
                const floor = modelPriceAt(FLOOR_QUANTILE, hist.x);
                if (floor != null && floor > 0) {
                  const gap = (hist.y / floor - 1) * 100;
                  lines.push(`Close ${Math.abs(gap).toFixed(1)}% ${gap >= 0 ? 'above' : 'below'} floor`);
                }
              }
              return lines;
            },
          },
        },
      },
      elements: {
        line: { tension: 0 },
      },
    },
  });
}

// --- Main Load Function ---

/**
 * Load and draw the main chart. A range shows that range; without one, the chart is redrawn where
 * it is (band toggles). Returns false (with an error state in the chart) on failure.
 */
export async function loadAndRender(range?: 'all' | '5y' | '3y' | '1y'): Promise<boolean> {
  if (range) {
    state.currentRange = range;
    state.customView = null;
    readout = null;
  }
  updateRangeButtons();

  const isWarm = state.fullHistoricalPoints.length > 0 && state.curveParams != null;
  if (!isWarm) {
    setChartLoading('main-chart-loading', true, 'Loading power law chart and price data…');
  }

  try {
    const [points] = await Promise.all([
      getHistoricalRangeShared(0, state.currentLatestDays),
      ensureQuantileRankContext(),
    ]);
    state.lastHistoricalPoints = points;
    const extent = viewExtent();
    const curvesData = await getParallelCurvesLocalOrFetch(extent.start, extent.end, 7, getRequestedQuantiles());

    renderChart(curvesData, { points });
    setChartLoading('main-chart-loading', false);
    return true;
  } catch (err) {
    console.error(err);
    setChartError('main-chart-loading', 'The chart could not be loaded.');
    return false;
  }
}
