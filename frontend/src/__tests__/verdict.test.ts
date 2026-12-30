import { describe, it, expect } from 'vitest';
import { buildRailHtml, buildVerdictHeadline, describeGap } from '../verdict';
import { buildLiveStripHtml } from '../live';
import { positionLabel } from '../utils';

describe('verdict headline', () => {
  it('describes a cheap reading by the share of days that were richer', () => {
    const { label, rest } = buildVerdictHeadline(0.0335, 3.3);
    expect(label).toBe('Q3');
    expect(rest).toContain('cheaper against its trend than on 96.7% of days');
  });

  it('describes a rich reading by the share of days that were cheaper', () => {
    const { label, rest } = buildVerdictHeadline(0.92, 92.0);
    expect(label).toBe('Q92');
    expect(rest).toContain('richer against its trend than on 92.0% of days');
  });

  it('never shows Q0 or Q100', () => {
    expect(positionLabel(0.001, false)).toBe('Q1');
    expect(positionLabel(0.999, false)).toBe('Q99');
  });

  it('says how far a price is below the floor instead of "at Q1"', () => {
    expect(positionLabel(0.005, true)).toBe('below Q1');
    const { lead, label, rest } = buildVerdictHeadline(0.005, 0.5, -18.73);
    expect(lead + label + rest).toBe(
      'Bitcoin is 18.7% below its Q1 floor, cheaper against its trend than on 99.5% of days.',
    );
    expect(buildVerdictHeadline(0.01, 1.0, -0.02).label).toBe('just below');
  });

  it('uses the same wording for the live price', () => {
    const live = {
      actual_price: 49_000, floor_q1: 60_277, floor_gap_pct: -18.7, deviation_pct: -65.6, model_q50: 142_413,
      days: 6569, as_of: '2026-12-30T12:00:00Z', quantile: 0.005, quantile_label: 'below Q1', time_below_pct: 0.5,
    };
    expect(buildLiveStripHtml(live)).toContain('</b> is <em>below Q1</em>, cheaper than 99.5%');
    expect(buildLiveStripHtml({ ...live, actual_price: 62_000, quantile: 0.014 })).toContain('</b> is at <em>Q1</em>');
  });

  it('words gaps without a double negative', () => {
    expect(describeGap(6.24)).toBe('Price is 6.2% above it');
    expect(describeGap(-48.17, 0)).toBe('Price is 48% below it');
  });
});

describe('buildRailHtml', () => {
  const levels = [
    { quantile: 0.01, price: 67_672 },
    { quantile: 0.1, price: 82_637 },
    { quantile: 0.25, price: 97_071 },
    { quantile: 0.5, price: 138_608 },
    { quantile: 0.75, price: 252_889 },
    { quantile: 0.9, price: 465_507 },
    { quantile: 0.99, price: 1_361_000 },
  ];
  const leftOf = (html: string, cls: string) =>
    Number(new RegExp(`class="${cls}[^"]*" style="left:([0-9.]+)%`).exec(html)?.[1]);

  it('places today between the floor and the trend, to scale', () => {
    const html = buildRailHtml(levels, 71_840);
    const floor = leftOf(html, 'rail-tick rail-tick--floor');
    const trend = leftOf(html, 'rail-tick rail-tick--trend');
    const today = leftOf(html, 'rail-now');
    expect(floor).toBeGreaterThan(0);
    expect(today).toBeGreaterThan(floor);
    expect(today).toBeLessThan(trend);
    expect(html).toContain('Today $72k');
    expect((html.match(/class="rail-tick/g) ?? []).length).toBe(levels.length);
  });

  it('labels the live price and keeps the close as a reference tick', () => {
    const html = buildRailHtml(levels, 71_840, 62_000);
    expect(html).toContain('Live $62k');
    expect(html).not.toContain('Today $');
    const close = leftOf(html, 'rail-close');
    const live = leftOf(html, 'rail-now');
    expect(live).toBeLessThan(leftOf(html, 'rail-tick rail-tick--floor'));
    expect(close).toBeGreaterThan(live);
  });

  it('keeps a close under the floor on the scale', () => {
    const html = buildRailHtml(levels, 60_000);
    expect(leftOf(html, 'rail-now')).toBeLessThan(leftOf(html, 'rail-tick rail-tick--floor'));
  });

  it('returns nothing without a floor level or a price', () => {
    expect(buildRailHtml(levels.slice(1), 71_840)).toBe('');
    expect(buildRailHtml(levels, 0)).toBe('');
  });
});
