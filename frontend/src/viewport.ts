/**
 * Pure viewport math for the main chart: pan, zoom, clamping, price auto-fit, ticks, decimation.
 * No DOM and no Chart.js, so all of it is unit-tested in __tests__/viewport.test.ts.
 *
 * The time axis is logarithmic in days since genesis, so pan and zoom work on log(day): a pan
 * multiplies both ends by the same factor, which keeps the grabbed date under the finger.
 */
import { daysToDate } from './utils';

export interface View {
  start: number;
  end: number;
}

export interface Point {
  x: number;
  y: number;
}

/** Tightest zoom, in days. */
export const MIN_SPAN_DAYS = 30;

const logSpan = (v: View) => Math.log(v.end / v.start);

/** Day at a horizontal position in the plot (0 = left edge, 1 = right edge). */
export function dayAtFraction(view: View, fraction: number): number {
  return view.start * Math.exp(fraction * logSpan(view));
}

/** Horizontal position of a day in the plot (0 = left edge, 1 = right edge). */
export function fractionOfDay(view: View, day: number): number {
  return Math.log(day / view.start) / logSpan(view);
}

export function isSameView(a: View, b: View): boolean {
  return Math.abs(a.start - b.start) < 0.01 && Math.abs(a.end - b.end) < 0.01;
}

/** Keep a view inside the data and no tighter than minSpan. An overshoot slides back, it is not cut. */
export function clampView(view: View, extent: View, minSpan = MIN_SPAN_DAYS): View {
  let { start, end } = view;
  if (!(start > 0) || !Number.isFinite(end)) return { ...extent };
  if (extent.end - extent.start <= minSpan || end / start >= extent.end / extent.start) return { ...extent };

  if (end - start < minSpan) {
    const mid = (start + end) / 2;
    start = mid - minSpan / 2;
    end = mid + minSpan / 2;
  }
  if (start < extent.start) {
    end *= extent.start / start;
    start = extent.start;
  }
  if (end > extent.end) {
    start *= extent.end / end;
    end = extent.end;
  }
  // Sliding left along a log axis shortens the span in days a little.
  if (end - start < minSpan) start = end - minSpan;
  return { start: Math.max(start, extent.start), end: Math.min(end, extent.end) };
}

/** Drag the content by a fraction of the plot width; positive drags right, towards the past. */
export function panView(view: View, fraction: number, extent: View, minSpan = MIN_SPAN_DAYS): View {
  const shift = Math.exp(-fraction * logSpan(view));
  return clampView({ start: view.start * shift, end: view.end * shift }, extent, minSpan);
}

/** Zoom around a day that stays where it is on screen. factor > 1 zooms in. */
export function zoomView(view: View, focalDay: number, factor: number, extent: View, minSpan = MIN_SPAN_DAYS): View {
  if (!(factor > 0) || !Number.isFinite(factor)) return view;
  const scaled = (k: number): View => ({
    start: focalDay * Math.pow(view.start / focalDay, k),
    end: focalDay * Math.pow(view.end / focalDay, k),
  });
  const spanAt = (k: number) => {
    const v = scaled(k);
    return v.end - v.start;
  };

  let k = 1 / factor;
  if (k < 1 && spanAt(k) < minSpan) {
    if (view.end - view.start <= minSpan * 1.0001) return view;
    // Stop exactly at the limit with the focal day still in place, instead of drifting sideways.
    let lo = k;
    let hi = 1;
    for (let i = 0; i < 40; i++) {
      const mid = (lo + hi) / 2;
      if (spanAt(mid) < minSpan) lo = mid;
      else hi = mid;
    }
    k = hi;
  }
  return clampView(scaled(k), extent, minSpan);
}

/**
 * Two-finger gesture relative to the view at its start: zoom by the finger distance ratio around
 * the day under the starting midpoint, then follow the midpoint.
 */
export function pinchView(
  startView: View,
  startMid: number,
  currentMid: number,
  distanceRatio: number,
  extent: View,
  minSpan = MIN_SPAN_DAYS,
): View {
  const zoomed = zoomView(startView, dayAtFraction(startView, startMid), distanceRatio, extent, minSpan);
  return panView(zoomed, currentMid - startMid, extent, minSpan);
}

/** Interpolate two views along the log axis (t from 0 to 1). */
export function lerpView(from: View, to: View, t: number): View {
  return {
    start: from.start * Math.pow(to.start / from.start, t),
    end: from.end * Math.pow(to.end / from.end, t),
  };
}

/** The range button to highlight: the chosen range, or none while the view is custom. */
export function activeRange<T>(selected: T, customView: View | null): T | null {
  return customView ? null : selected;
}

// --- Data in view ---

/** Index of the first point with x >= day. */
export function lowerBound(points: Point[], day: number): number {
  let lo = 0;
  let hi = points.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (points[mid].x < day) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

/** Lowest and highest positive price of several series inside a view, or null when there is none. */
export function priceExtent(series: Array<Point[] | undefined>, view: View): { min: number; max: number } | null {
  let min = Infinity;
  let max = 0;
  for (const points of series) {
    if (!points) continue;
    for (let i = lowerBound(points, view.start); i < points.length && points[i].x <= view.end; i++) {
      const y = points[i].y;
      if (!(y > 0)) continue;
      if (y < min) min = y;
      if (y > max) max = y;
    }
  }
  return max > 0 ? { min, max } : null;
}

/** Log-price limits for a view: 6% of the visible log range as headroom, never under 5% of price. */
export function padPriceRange(range: { min: number; max: number }): { min: number; max: number } {
  const pad = Math.exp(Math.max(0.06 * Math.log(range.max / range.min), Math.log(1.05)));
  return { min: range.min / pad, max: range.max * pad };
}

/**
 * Thin a daily series to the low and high of each bucket of `logStep` on the log axis (about one
 * pixel). Buckets sit on a fixed grid, so the result does not shimmer while panning.
 */
export function decimateMinMax(points: Point[], logStep: number): Point[] {
  if (!(logStep > 0) || points.length < 3) return points;
  const out: Point[] = [];
  let i = 0;
  while (i < points.length) {
    const bucketEnd = Math.exp((Math.floor(Math.log(points[i].x) / logStep) + 1) * logStep);
    let lo = i;
    let hi = i;
    let j = i + 1;
    for (; j < points.length && points[j].x < bucketEnd; j++) {
      if (points[j].y < points[lo].y) lo = j;
      if (points[j].y > points[hi].y) hi = j;
    }
    out.push(points[Math.min(lo, hi)]);
    if (lo !== hi) out.push(points[Math.max(lo, hi)]);
    i = j;
  }
  const last = points[points.length - 1];
  if (out[out.length - 1] !== last) out.push(last); // the latest close is always drawn
  return out;
}

/** Whole days spaced evenly along the log axis, always including both ends. */
export function logSpacedDays(view: View, count: number): number[] {
  const start = Math.ceil(view.start);
  const end = Math.floor(view.end);
  const days: number[] = [];
  for (let i = 0; i <= count; i++) {
    const day = Math.round(dayAtFraction({ start, end }, i / count));
    if (day !== days[days.length - 1]) days.push(day);
  }
  return days;
}

// --- Time ticks ---

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/** Level of a calendar day as a tick, from 5-year marks (0) to days of the month (6-8). */
function tickLevel(date: Date): number | null {
  const day = date.getUTCDate();
  const month = date.getUTCMonth();
  if (day === 1 && month === 0) {
    const year = date.getUTCFullYear();
    return year % 5 === 0 ? 0 : year % 2 === 0 ? 1 : 2;
  }
  if (day === 1) return month === 6 ? 3 : month % 3 === 0 ? 4 : 5;
  if (day === 15) return 6;
  if (day === 8 || day === 22) return 7;
  return [4, 12, 19, 26].includes(day) ? 8 : null;
}

const GENESIS_MS = daysToDate(0).getTime();

/** Calendar days in view that could be ticks, by level. */
function tickCandidates(view: View): number[][] {
  const levels: number[][] = Array.from({ length: 9 }, () => []);
  const add = (date: Date) => {
    const day = Math.round((date.getTime() - GENESIS_MS) / 86_400_000);
    const level = tickLevel(date);
    if (level != null && day >= view.start && day <= view.end) levels[level].push(day);
  };
  if (view.end - view.start > 200) {
    const lastYear = daysToDate(view.end).getUTCFullYear();
    for (let y = daysToDate(view.start).getUTCFullYear(); y <= lastYear; y++) {
      for (let m = 0; m < 12; m++) add(new Date(Date.UTC(y, m, 1)));
    }
  } else {
    for (let day = Math.ceil(view.start); day <= view.end; day++) add(daysToDate(day));
  }
  return levels;
}

/**
 * Calendar ticks at least minGapPx apart. A level (every 2nd year, every year, half-years, …) is
 * added as a whole or not at all, which keeps the rhythm regular and steady while panning. Only on
 * long views, where the log axis spreads the early years far apart, do single years fill the gaps.
 */
export function getViewTicks(view: View, widthPx: number, minGapPx: number): number[] {
  const levels = tickCandidates(view);
  const px = (day: number) => fractionOfDay(view, day) * widthPx;
  const fits = (day: number, others: number[], gap: number) =>
    others.every((other) => other === day || Math.abs(px(other) - px(day)) >= gap);

  // 2-year marks (even years) replace the 5-year marks rather than joining them.
  const years = levels[0].concat(levels[1], levels[2]).sort((a, b) => a - b);
  const everySecond = years.filter((d) => daysToDate(d).getUTCFullYear() % 2 === 0);
  const regular = [years, everySecond, levels[0]].find((set) => set.every((d) => fits(d, set, minGapPx)));
  const ticks = [...(regular ?? [])];
  if (ticks.length < years.length) {
    for (const day of levels[0].concat(levels[1], levels[2])) {
      if (fits(day, ticks, minGapPx * 1.6) && !ticks.includes(day)) ticks.push(day);
    }
    return ticks.sort((a, b) => a - b);
  }

  for (const level of levels.slice(3)) {
    const merged = ticks.concat(level);
    if (!level.every((d) => fits(d, merged, minGapPx))) break;
    ticks.push(...level);
  }
  return ticks.sort((a, b) => a - b);
}

/** Label for a tick from getViewTicks(). Months carry the year when no January is on the axis. */
export function formatViewTick(day: number, ticks: number[]): string {
  const date = daysToDate(day);
  const month = date.getUTCMonth();
  const dayOfMonth = date.getUTCDate();
  if (dayOfMonth !== 1) return `${MONTHS[month]} ${dayOfMonth}`;
  if (month === 0) return String(date.getUTCFullYear());
  const yearShown = ticks.some((t) => {
    const d = daysToDate(t);
    return d.getUTCMonth() === 0 && d.getUTCDate() === 1;
  });
  return yearShown ? MONTHS[month] : `${MONTHS[month]} ’${String(date.getUTCFullYear()).slice(2)}`;
}
