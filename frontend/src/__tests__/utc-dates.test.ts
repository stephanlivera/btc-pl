import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { buildFloorYearsNote, dateToDays, daysToDate, formatUtcDate } from '../utils';

describe('formatUtcDate', () => {
  const original = process.env.TZ;
  beforeAll(() => {
    process.env.TZ = 'America/New_York';
  });
  afterAll(() => {
    if (original === undefined) delete process.env.TZ;
    else process.env.TZ = original;
  });

  it('shows the UTC close date to visitors west of UTC', () => {
    const close = new Date('2026-12-29T00:00:00Z');
    expect(close.getDate()).toBe(28); // proves the test really runs in New York time
    expect(formatUtcDate(close)).toBe('Dec 29, 2026');
    expect(formatUtcDate(close, { month: 'short', day: 'numeric' })).toBe('Dec 29');
    expect(formatUtcDate(daysToDate(dateToDays('2026-01-01')))).toBe('Jan 1, 2026');
  });
});

describe('buildFloorYearsNote', () => {
  it('lists the years with closes under the floor', () => {
    expect(buildFloorYearsNote([{ year: 2010, closes: 33 }, { year: 2026, closes: 28 }])).toBe(
      'The closes under the line fell in 2010 (33) and 2026 (28). In 2010 Bitcoin traded near $0.06 on thin early exchanges. ',
    );
    expect(buildFloorYearsNote([{ year: 2026, closes: 1 }])).toBe('The closes under the line fell in 2026 (1). ');
  });

  it('says nothing when the API does not send the breakdown', () => {
    expect(buildFloorYearsNote(undefined)).toBe('');
    expect(buildFloorYearsNote([])).toBe('');
  });
});
