import { state } from './state';
import { terminalUi as tu } from './theme';
import { activeRange } from './viewport';

// --- Loading Indicators (cold-start / slow backend) ---

const SLOW_LOAD_MS = 8000;
let slowLoadTimer: ReturnType<typeof setTimeout> | null = null;

export function loadingTableRow(colspan: number, message: string, cellClass = 'px-4 py-3'): string {
  return `<tr><td colspan="${colspan}" class="${cellClass} ${tu.textMuted}">
    <span class="inline-flex items-center gap-2">
      <span class="loading-spinner loading-spinner-xs" aria-hidden="true"></span>
      <span class="loading-pulse">${message}</span>
    </span>
  </td></tr>`;
}

const SKELETON_WIDTHS = ['52%', '68%', '44%', '72%', '58%', '63%'];

export function skeletonTableRows(
  colCount: number,
  rowCount = 4,
  cellClass = 'px-4 py-2',
): string {
  let html = '';
  for (let row = 0; row < rowCount; row++) {
    html += '<tr class="terminal-skeleton-row">';
    for (let col = 0; col < colCount; col++) {
      const align = col === 0 ? 'left' : 'right';
      const width = SKELETON_WIDTHS[(row + col) % SKELETON_WIDTHS.length];
      const blockClass =
        align === 'right' ? 'terminal-skeleton-block terminal-skeleton-block--right' : 'terminal-skeleton-block';
      html += `<td class="${cellClass} text-${align}">` +
        `<div class="${blockClass}" style="width:${width}" aria-hidden="true"></div>` +
        `</td>`;
    }
    html += '</tr>';
  }
  return html;
}

export function startSlowLoadHint() {
  if (slowLoadTimer) clearTimeout(slowLoadTimer);
  slowLoadTimer = setTimeout(() => {
    const hint = document.getElementById('app-loading-hint');
    hint?.classList.remove('hidden');
  }, SLOW_LOAD_MS);
}

export function clearSlowLoadHint() {
  if (slowLoadTimer) {
    clearTimeout(slowLoadTimer);
    slowLoadTimer = null;
  }
}

export function setAppLoadingMessage(message: string) {
  const el = document.getElementById('app-loading-message');
  if (el) el.textContent = message;
}

export function showAppLoading(message?: string) {
  const banner = document.getElementById('app-loading-banner');
  banner?.classList.remove('is-hidden', 'is-error');
  document.getElementById('app-retry-btn')?.classList.add('hidden');
  if (message) setAppLoadingMessage(message);
  startSlowLoadHint();
}

/** Turn the loading banner into an error with a Retry button; it stays until a load succeeds. */
export function showAppError(message: string, onRetry: () => void) {
  clearSlowLoadHint();
  document.getElementById('app-loading-hint')?.classList.add('hidden');
  document.getElementById('app-loading-banner')?.classList.remove('is-hidden');
  document.getElementById('app-loading-banner')?.classList.add('is-error');
  setAppLoadingMessage(message);
  const btn = document.getElementById('app-retry-btn');
  if (btn) {
    btn.classList.remove('hidden');
    btn.onclick = onRetry;
  }
}

export function hideAppLoading() {
  const banner = document.getElementById('app-loading-banner');
  banner?.classList.add('is-hidden');
  clearSlowLoadHint();
  document.getElementById('app-loading-hint')?.classList.add('hidden');
}

export function setChartLoading(overlayId: string, visible: boolean, message?: string) {
  const overlay = document.getElementById(overlayId);
  if (!overlay) return;
  if (message) {
    const msgEl = overlay.querySelector('.chart-loading-message');
    if (msgEl) msgEl.textContent = message;
  }
  overlay.classList.remove('is-error');
  overlay.classList.toggle('is-visible', visible);
  overlay.setAttribute('aria-hidden', visible ? 'false' : 'true');
}

/** Cover the chart with an error message (no spinner). Cleared by the next setChartLoading(). */
export function setChartError(overlayId: string, message: string) {
  setChartLoading(overlayId, true, message);
  document.getElementById(overlayId)?.classList.add('is-error');
}

// --- UI Helpers ---

/** Highlight the selected range; none is highlighted while the chart is panned or zoomed. */
export function updateRangeButtons() {
  const active = activeRange(state.currentRange, state.customView);
  document.querySelectorAll('.range-btn').forEach(btn => {
    const el = btn as HTMLElement;
    el.setAttribute('aria-pressed', String(el.dataset.range === active));
    if (el.dataset.range === active) {
      el.classList.add(tu.segActive);
      el.classList.remove(tu.segIdle);
    } else {
      el.classList.remove(tu.segActive);
      el.classList.add(tu.segIdle);
    }
  });
}

export function updateBandsToggle() {
  const btn = document.getElementById('bands-toggle')!;
  const indicator = document.getElementById('bands-indicator')!;
  btn.setAttribute('aria-pressed', String(state.showBands));

  if (state.showBands) {
    btn.classList.remove(tu.toggleOff);
    btn.classList.add(tu.toggleOn);
    indicator.classList.remove(tu.indicatorOff);
    indicator.classList.add(tu.indicatorOn);
  } else {
    btn.classList.remove(tu.toggleOn);
    btn.classList.add(tu.toggleOff);
    indicator.classList.add(tu.indicatorOff);
    indicator.classList.remove(tu.indicatorOn);
  }
}

export function updateOuterBandsToggle() {
  const btn = document.getElementById('outer-bands-toggle')!;
  const indicator = document.getElementById('outer-bands-indicator')!;
  btn.setAttribute('aria-pressed', String(state.showOuterBands));

  if (state.showOuterBands) {
    btn.classList.remove(tu.toggleOff);
    btn.classList.add(tu.toggleOn);
    indicator.classList.remove(tu.indicatorOff);
    indicator.classList.add(tu.indicatorOn);
  } else {
    btn.classList.remove(tu.toggleOn);
    btn.classList.add(tu.toggleOff);
    indicator.classList.add(tu.indicatorOff);
    indicator.classList.remove(tu.indicatorOn);
  }
}

export function updateFloorToggle() {
  const btn = document.getElementById('floor-toggle');
  const indicator = document.getElementById('floor-indicator');
  if (!btn || !indicator) return;
  btn.classList.toggle(tu.toggleOn, state.showFloor);
  btn.classList.toggle(tu.toggleOff, !state.showFloor);
  btn.setAttribute('aria-pressed', String(state.showFloor));
  indicator.classList.toggle(tu.indicatorOn, state.showFloor);
  indicator.classList.toggle(tu.indicatorOff, !state.showFloor);
}
