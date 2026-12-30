import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

/** Just enough DOM for these modules; the suite runs in plain Node. */
class FakeElement {
  id = '';
  textContent = '';
  className = '';
  dataset: Record<string, string> = {};
  attributes: Record<string, string> = {};
  children: FakeElement[] = [];
  onclick: (() => void) | null = null;
  private classes = new Set<string>();
  private listeners: Array<() => void> = [];
  private html = '';
  classList = {
    add: (...names: string[]) => names.forEach((n) => this.classes.add(n)),
    remove: (...names: string[]) => names.forEach((n) => this.classes.delete(n)),
    contains: (name: string) => this.classes.has(name),
    toggle: (name: string, on = !this.classes.has(name)) => (on ? this.classes.add(name) : this.classes.delete(name)),
  };
  get innerHTML() {
    return this.html;
  }
  set innerHTML(value: string) {
    this.html = value;
    this.children = [];
  }
  setAttribute(name: string, value: string) {
    this.attributes[name] = value;
  }
  appendChild(child: FakeElement) {
    this.children.push(child);
  }
  addEventListener(_type: string, fn: () => void) {
    this.listeners.push(fn);
  }
  click() {
    this.listeners.forEach((fn) => fn());
  }
  querySelector() {
    return null;
  }
  querySelectorAll() {
    return this.children;
  }
}

let elements: Map<string, FakeElement>;
const el = (id: string) => {
  if (!elements.has(id)) elements.set(id, new FakeElement());
  return elements.get(id)!;
};
const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

beforeEach(() => {
  vi.resetModules();
  elements = new Map();
  vi.stubGlobal('document', {
    // No canvases, so chart drawing is skipped.
    getElementById: (id: string) => (id.endsWith('-chart') || id === 'chart' ? null : el(id)),
    createElement: () => new FakeElement(),
    querySelectorAll: () => [],
  });
  vi.spyOn(console, 'error').mockImplementation(() => {});
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('correlation window race', () => {
  type Pending = { url: string; resolve: (res: unknown) => void; reject: (err: Error) => void };
  let pending: Pending[];

  const payload = (value: number) => ({
    ok: true,
    json: async () => ({ meta: { data_end_date: '2026-12-29' }, series: {}, current: [{ label: 'Stocks', windows: { 90: value } }] }),
  });
  const windowButton = (label: string) => el('corr-window-controls').children.find((b) => b.textContent === label)!;

  beforeEach(async () => {
    pending = [];
    vi.stubGlobal('fetch', (url: string) => new Promise((resolve, reject) => pending.push({ url, resolve, reject })));
    const { loadAssetCorrelationsCard } = await import('../cards');
    void loadAssetCorrelationsCard();
  });

  it('ignores a slow response for a window that is no longer selected', async () => {
    expect(pending[0].url).toContain('window=90');
    windowButton('30d').click();
    expect(pending[1].url).toContain('window=30');

    pending[1].resolve(payload(0.3));
    await flush();
    pending[0].resolve(payload(0.9));
    await flush();

    const { state } = await import('../state');
    expect(state.corrWindow).toBe(30);
    expect(state.corrDataCache.current[0].windows[90]).toBe(0.3);
    expect(el('asset-correlations-table').innerHTML).toContain('+0.30');
    expect(el('corr-chart-loading').classList.contains('is-visible')).toBe(false);
  });

  it('ignores a late failure of an old window but shows one for the current window', async () => {
    windowButton('30d').click();
    pending[1].resolve(payload(0.3));
    await flush();
    pending[0].reject(new Error('late'));
    await flush();
    expect(el('corr-chart-loading').classList.contains('is-error')).toBe(false);

    windowButton('180d').click();
    pending[2].reject(new Error('down'));
    await flush();
    expect(el('corr-chart-loading').classList.contains('is-error')).toBe(true);
    expect(el('asset-correlations-table').innerHTML).toContain('+0.30'); // rows that loaded stay
  });
});

describe('main chart failure', () => {
  it('reports the failure and shows it without a spinner', async () => {
    vi.stubGlobal('fetch', async () => ({ ok: false, status: 503 }));
    const { loadAndRender } = await import('../mainChart');
    expect(await loadAndRender('5y')).toBe(false);
    expect(el('main-chart-loading').classList.contains('is-error')).toBe(true);
  });

  it('keeps the banner with a Retry button until the next load starts', async () => {
    const { showAppError, showAppLoading, clearSlowLoadHint } = await import('../ui');
    const retry = vi.fn();
    el('app-retry-btn').classList.add('hidden');
    showAppError('Not responding', retry);
    expect(el('app-loading-banner').classList.contains('is-hidden')).toBe(false);
    expect(el('app-loading-message').textContent).toBe('Not responding');
    expect(el('app-retry-btn').classList.contains('hidden')).toBe(false);
    el('app-retry-btn').onclick!();
    expect(retry).toHaveBeenCalledOnce();

    showAppLoading('Connecting…');
    clearSlowLoadHint();
    expect(el('app-retry-btn').classList.contains('hidden')).toBe(true);
    expect(el('app-loading-banner').classList.contains('is-error')).toBe(false);
  });
});

describe('model URLs', () => {
  it('carry the data version once /health has answered', async () => {
    const urls: string[] = [];
    vi.stubGlobal('fetch', async (url: string) => {
      urls.push(url);
      return { ok: true, json: async () => ({ data_end_date: '2026-12-29', last_fit_date: '2026-12-30' }) };
    });
    const api = await import('../api');
    expect(api.versionedUrl('/api/current')).toBe('/api/current');
    await api.fetchLatestDataDay();
    await api.fetchModelParameters();
    await api.fetchMonteCarloCalibration();
    expect(urls).toEqual([
      '/api/health',
      '/api/parameters?v=2026-12-29_2026-12-30',
      '/api/monte-carlo/calibration?include_residuals=false&include_history=false&v=2026-12-29_2026-12-30',
    ]);
  });
});

describe('shared price history', () => {
  it('never hands out the previous version while a new one is loading', async () => {
    const replies: Array<(closes: number[]) => void> = [];
    vi.stubGlobal('fetch', () => new Promise((resolve) => {
      replies.push((closes) => resolve({ ok: true, json: async () => ({ days: closes.map((_, i) => i + 1), closes }) }));
    }));
    const { fetchFullHistoricalShared } = await import('../api');
    const { state } = await import('../state');

    const old = fetchFullHistoricalShared();
    replies[0]([1, 2]);
    expect(await old).toHaveLength(2);

    state.currentDataEndDate = '2026-12-29'; // /health now names a newer data version
    const first = fetchFullHistoricalShared();
    const second = fetchFullHistoricalShared(); // e.g. another card, before the reply
    replies[1]([1, 2, 3]);
    expect(await first).toHaveLength(3);
    expect(await second).toHaveLength(3);
    expect(replies).toHaveLength(2);
  });
});

describe('tooltip price line', () => {
  it('says "below Q1" from the exact floor, not Q0', async () => {
    const { buildTooltipPriceLine } = await import('../mainChart');
    const { state } = await import('../state');
    const { buildLogResiduals } = await import('../utils');
    state.q50Model = { intercept: 0, slope: 1 };
    state.curveParams = { q50: { a: 0, b: 1 }, residualQuantiles: { '0.01': -0.5 } };
    state.fullLogResiduals = buildLogResiduals(
      Array.from({ length: 200 }, (_, i) => ({ x: 1000, y: 1000 * 10 ** (i / 200) })),
      state.q50Model,
    );
    const floor = 1000 * 10 ** -0.5;
    expect(buildTooltipPriceLine({ x: 1000, y: floor * 0.9 })).toContain('· below Q1');
    expect(buildTooltipPriceLine({ x: 1000, y: floor * 1.1 })).toContain('· Q1');
  });
});
