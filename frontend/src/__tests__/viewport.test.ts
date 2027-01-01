import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  MIN_SPAN_DAYS,
  activeRange,
  clampView,
  dayAtFraction,
  decimateMinMax,
  formatViewTick,
  fractionOfDay,
  getViewTicks,
  isSameView,
  lerpView,
  logSpacedDays,
  padPriceRange,
  panView,
  pinchView,
  priceExtent,
  zoomView,
  type View,
} from '../viewport';
import { classifyDrag, wheelZoomFactor } from '../chartGestures';
import { dateToDays, END_OF_2035_DAYS } from '../utils';

const EXTENT: View = { start: 561, end: END_OF_2035_DAYS };
const FIVE_YEARS: View = { start: 4745, end: 8397 };
const ratio = (v: View) => v.end / v.start;

describe('clampView', () => {
  it('leaves a valid view alone', () => {
    expect(clampView(FIVE_YEARS, EXTENT)).toEqual(FIVE_YEARS);
  });

  it('slides an overshooting view back without changing its zoom', () => {
    const left = clampView({ start: 400, end: 800 }, EXTENT);
    expect(left.start).toBe(EXTENT.start);
    expect(ratio(left)).toBeCloseTo(2, 10);
    const right = clampView({ start: 8000, end: 12000 }, EXTENT);
    expect(right.end).toBe(EXTENT.end);
    expect(ratio(right)).toBeCloseTo(1.5, 10);
  });

  it('never exceeds the extent and never drops under the minimum span', () => {
    expect(clampView({ start: 10, end: 99999 }, EXTENT)).toEqual(EXTENT);
    for (const view of [{ start: 6000, end: 6001 }, { start: 561, end: 562 }, { start: 12000, end: 12001 }]) {
      const v = clampView(view, EXTENT);
      expect(v.end - v.start).toBeGreaterThanOrEqual(MIN_SPAN_DAYS - 1e-6);
      expect(v.start).toBeGreaterThanOrEqual(EXTENT.start);
      expect(v.end).toBeLessThanOrEqual(EXTENT.end);
    }
  });

  it('falls back to the extent for nonsense input', () => {
    expect(clampView({ start: NaN, end: 5 }, EXTENT)).toEqual(EXTENT);
    expect(clampView({ start: 100, end: Infinity }, EXTENT)).toEqual(EXTENT);
  });
});

describe('panView', () => {
  it('keeps the grabbed day under the finger', () => {
    const grabbed = dayAtFraction(FIVE_YEARS, 0.3);
    const v = panView(FIVE_YEARS, 0.25, EXTENT);
    expect(fractionOfDay(v, grabbed)).toBeCloseTo(0.55, 10);
    expect(v.start).toBeLessThan(FIVE_YEARS.start);
  });

  it('is undone by the opposite drag', () => {
    const v = panView(panView(FIVE_YEARS, 0.1, EXTENT), -0.1, EXTENT);
    expect(isSameView(v, FIVE_YEARS)).toBe(true);
  });

  it('stops at both ends of the data', () => {
    expect(panView(FIVE_YEARS, 50, EXTENT).start).toBe(EXTENT.start);
    expect(panView(FIVE_YEARS, -50, EXTENT).end).toBe(EXTENT.end);
  });

  it('holds the minimum span far back in time, where a log axis shrinks it', () => {
    const v = panView({ start: 6500, end: 6530 }, 400, EXTENT);
    expect(v.end - v.start).toBeCloseTo(MIN_SPAN_DAYS, 6);
  });
});

describe('zoomView', () => {
  it.each([0, 0.2, 0.5, 1])('keeps the focal day in place (at %f)', (at) => {
    const focal = dayAtFraction(FIVE_YEARS, at);
    const v = zoomView(FIVE_YEARS, focal, 2, EXTENT);
    expect(fractionOfDay(v, focal)).toBeCloseTo(at, 10);
    expect(Math.log(ratio(v))).toBeCloseTo(Math.log(ratio(FIVE_YEARS)) / 2, 10);
  });

  it('stops at the minimum span with the focal day still in place', () => {
    const focal = dayAtFraction(FIVE_YEARS, 0.25);
    const v = zoomView(FIVE_YEARS, focal, 1e6, EXTENT);
    expect(v.end - v.start).toBeCloseTo(MIN_SPAN_DAYS, 3);
    expect(fractionOfDay(v, focal)).toBeCloseTo(0.25, 3);
    expect(zoomView(v, v.end, 3, EXTENT)).toEqual(v); // no drift once at the limit
  });

  it('zooms out to the full extent at most', () => {
    expect(zoomView(FIVE_YEARS, 6000, 0.001, EXTENT)).toEqual(EXTENT);
  });

  it('ignores an invalid factor', () => {
    expect(zoomView(FIVE_YEARS, 6000, 0, EXTENT)).toEqual(FIVE_YEARS);
    expect(zoomView(FIVE_YEARS, 6000, NaN, EXTENT)).toEqual(FIVE_YEARS);
  });
});

describe('pinchView', () => {
  it('keeps both fingers on their days', () => {
    // Fingers from 0.4/0.6 to 0.3/0.8: twice and a half the distance, midpoint 0.5 to 0.55.
    const v = pinchView(FIVE_YEARS, 0.5, 0.55, 2.5, EXTENT);
    expect(fractionOfDay(v, dayAtFraction(FIVE_YEARS, 0.4))).toBeCloseTo(0.3, 10);
    expect(fractionOfDay(v, dayAtFraction(FIVE_YEARS, 0.6))).toBeCloseTo(0.8, 10);
  });

  it('moves with two parallel fingers without zooming', () => {
    expect(pinchView(FIVE_YEARS, 0.5, 0.6, 1, EXTENT)).toEqual(panView(FIVE_YEARS, 0.1, EXTENT));
  });
});

describe('range sync', () => {
  it('highlights the selected range only while the view is not custom', () => {
    expect(activeRange('3y', null)).toBe('3y');
    expect(activeRange('3y', FIVE_YEARS)).toBeNull();
  });

  afterEach(() => vi.unstubAllGlobals());

  it('sets aria-pressed on the buttons accordingly', async () => {
    const button = (range: string) => ({
      dataset: { range },
      pressed: '',
      setAttribute(_name: string, value: string) { this.pressed = value; },
      classList: { add() {}, remove() {} },
    });
    const buttons = ['all', '5y', '3y', '1y'].map(button);
    vi.stubGlobal('document', { querySelectorAll: () => buttons });
    const { updateRangeButtons } = await import('../ui');
    const { state } = await import('../state');
    const pressed = () => buttons.filter((b) => b.pressed === 'true').map((b) => b.dataset.range);

    state.currentRange = '3y';
    updateRangeButtons();
    expect(pressed()).toEqual(['3y']);
    state.customView = FIVE_YEARS;
    updateRangeButtons();
    expect(pressed()).toEqual([]);
    state.customView = null; // reset: the last selected range comes back
    updateRangeButtons();
    expect(pressed()).toEqual(['3y']);
  });
});

describe('lerpView', () => {
  it('starts and ends on the given views', () => {
    expect(isSameView(lerpView(FIVE_YEARS, EXTENT, 0), FIVE_YEARS)).toBe(true);
    expect(isSameView(lerpView(FIVE_YEARS, EXTENT, 1), EXTENT)).toBe(true);
  });
});

describe('price fit', () => {
  const series = [1, 2, 3, 4, 5].map((i) => ({ x: i * 1000, y: 10 ** i }));

  it('uses only what is in view', () => {
    expect(priceExtent([series, undefined, [{ x: 2500, y: 50 }]], { start: 1500, end: 4000 })).toEqual({ min: 50, max: 10000 });
    expect(priceExtent([series], { start: 1100, end: 1900 })).toBeNull();
  });

  it('pads in log space, with a floor for flat ranges', () => {
    const wide = padPriceRange({ min: 1, max: 10000 });
    expect(wide.max / 10000).toBeCloseTo(1 / wide.min, 10);
    const flat = padPriceRange({ min: 100, max: 100 });
    expect(flat.min).toBeLessThan(96);
    expect(flat.max).toBeGreaterThan(104);
  });
});

describe('decimateMinMax', () => {
  const points = Array.from({ length: 6000 }, (_, i) => ({ x: 561 + i, y: 100 + 50 * Math.sin(i / 7) + (i === 3210 ? 900 : 0) }));

  it('keeps extremes, order and the latest close', () => {
    const out = decimateMinMax(points, 0.005);
    expect(out.length).toBeLessThan(points.length / 4);
    expect(Math.max(...out.map((p) => p.y))).toBe(Math.max(...points.map((p) => p.y)));
    expect(out.every((p, i) => i === 0 || p.x > out[i - 1].x)).toBe(true);
    expect(out[out.length - 1]).toBe(points[points.length - 1]);
  });

  it('leaves sparse data untouched', () => {
    expect(decimateMinMax(points.slice(0, 50), 0.0001)).toEqual(points.slice(0, 50));
  });
});

describe('logSpacedDays', () => {
  it('returns increasing whole days including both ends', () => {
    const days = logSpacedDays({ start: 561, end: 9858 }, 200);
    expect(days[0]).toBe(561);
    expect(days[days.length - 1]).toBe(9858);
    expect(days.every((d, i) => Number.isInteger(d) && (i === 0 || d > days[i - 1]))).toBe(true);
  });
});

describe('getViewTicks', () => {
  const labels = (start: string, end: string, width: number, gap: number) => {
    const view = { start: dateToDays(start), end: dateToDays(end) };
    const ticks = getViewTicks(view, width, gap);
    return ticks.map((t) => formatViewTick(t, ticks));
  };

  it('thins years evenly on a phone', () => {
    expect(labels('2021-12-31', '2031-12-31', 292, 34)).toEqual(['2022', '2024', '2026', '2028', '2030']);
  });

  it('goes down to months and days as the view narrows', () => {
    expect(labels('2025-12-31', '2026-12-31', 292, 34)).toEqual(['2026', 'Apr', 'Jul', 'Oct']);
    expect(labels('2026-03-10', '2026-04-10', 292, 50)).toEqual(['Mar 15', 'Mar 22', 'Apr ’26', 'Apr 8']);
  });

  it('names the year when no January is in view', () => {
    expect(labels('2024-02-10', '2024-08-10', 292, 50)).toEqual(['Apr ’24', 'Jul ’24']);
  });

  it('never overlaps and never repeats a label, at any zoom', () => {
    for (let span = 30; span < 9000; span *= 1.37) {
      for (let start = 561; start + span <= EXTENT.end; start += 611) {
        const view = { start, end: start + span };
        const ticks = getViewTicks(view, 300, 50);
        const text = ticks.map((t) => formatViewTick(t, ticks));
        for (let i = 1; i < ticks.length; i++) {
          expect((fractionOfDay(view, ticks[i]) - fractionOfDay(view, ticks[i - 1])) * 300).toBeGreaterThanOrEqual(49.99);
          expect(text[i]).not.toBe(text[i - 1]);
        }
        expect(ticks.length).toBeGreaterThan(0);
      }
    }
  });
});

describe('gesture decisions', () => {
  it('pans on horizontal drags and leaves vertical and diagonal ones to the page', () => {
    expect(classifyDrag(3, 3, false)).toBe('undecided');
    expect(classifyDrag(-20, 6, false)).toBe('pan');
    expect(classifyDrag(6, 20, false)).toBe('scroll');
    expect(classifyDrag(12, 12, false)).toBe('scroll');
    expect(classifyDrag(6, 20, true)).toBe('pan'); // expanded: nothing to scroll
  });

  it('zooms in on wheel up, symmetrically, and caps one step', () => {
    expect(wheelZoomFactor(-5, 0)).toBeGreaterThan(1);
    expect(wheelZoomFactor(-5, 0) * wheelZoomFactor(5, 0)).toBeCloseTo(1, 10);
    expect(wheelZoomFactor(-120, 0)).toBe(wheelZoomFactor(-3, 1));
    expect(wheelZoomFactor(-10000, 0)).toBeCloseTo(Math.exp(0.2), 10);
  });
});

describe('crosshair readout', () => {
  it('gives close, position, trend, floor and gaps, and no close in the projection', async () => {
    const { buildChartReadout, compactPriceTick } = await import('../mainChart');
    const { state } = await import('../state');
    state.curveParams = { q50: { a: 0, b: 1 }, residualQuantiles: { '0.5': 0, '0.01': -1, '0.25': -0.1, '0.75': 0.1 } };
    state.q50Model = { intercept: 0, slope: 1 };
    state.fullLogResiduals = Array.from({ length: 100 }, (_, i) => (i - 50) / 100);
    state.lastHistoricalPoints = [{ x: 999, y: 800 }, { x: 1000, y: 500 }];

    const past = buildChartReadout(1000.3);
    expect(past).toMatchObject({ day: 1000, close: 500, trend: 1000, floor: 100, trendGap: -50 });
    expect(past.floorGap).toBeCloseTo(400, 6);
    expect(past.position).toBe('Q20');
    expect(past.band?.label).toBe('Q25–Q75');
    expect(buildChartReadout(1001)).toMatchObject({ close: null, position: null, trendGap: null, trend: 1001 });

    expect([1_000_000, 1_500_000, 500_000, 5000, 1, 0.5].map(compactPriceTick)).toEqual(['$1M', '$1.5M', '$500k', '$5k', '$1', '$0.50']);
  });
});
