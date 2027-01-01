/**
 * Touch, mouse, wheel and keyboard input for the main chart. Turns input into views (viewport.ts)
 * and hands them to the host; it knows nothing about Chart.js.
 *
 * Touch model (the canvas has `touch-action: pan-y`):
 *   vertical swipe   belongs to the browser, so the page scrolls
 *   horizontal drag  pans through time
 *   two fingers      zoom around their midpoint
 *   hold             crosshair, which follows the finger until it lifts and then stays
 *   tap              dismisses the crosshair, or shows it when there is none
 *   double tap       back to the selected range
 *
 * Touch events rather than pointer events: after a hold, a vertical drag must move the crosshair
 * and not scroll, and only preventDefault() on touchmove can claim a gesture that late. Pointer
 * events would be cancelled by the browser's pan-y scroll.
 */
import { dayAtFraction, panView, pinchView, zoomView, type View } from './viewport';

export const LONG_PRESS_MS = 350;
const TAP_SLOP_PX = 8;
const DOUBLE_TAP_MS = 300;
const DOUBLE_TAP_PX = 32;
const WHEEL_IDLE_MS = 180;

export interface PlotBox {
  left: number;
  right: number;
  top: number;
  bottom: number;
}

export interface GestureHost {
  /** Plot area in canvas pixels, or null while there is nothing to interact with. */
  plot(): PlotBox | null;
  view(): View;
  extent(): View;
  /** Show a custom view. `animate` is for single steps (keys), not for continuous gestures. */
  setView(view: View, animate?: boolean): void;
  resetView(): void;
  showCrosshair(canvasX: number): void;
  hideCrosshair(): void;
  crosshairVisible(): boolean;
  /** A mouse drag started or ended (hover effects should pause). */
  setDragging(active: boolean): void;
  /** True when the chart fills the screen, so there is no page to scroll. */
  isExpanded(): boolean;
}

export type DragIntent = 'undecided' | 'pan' | 'scroll';

/** What a one-finger movement means. Ties go to scrolling, so the page never feels stuck. */
export function classifyDrag(dx: number, dy: number, expanded: boolean, slop = TAP_SLOP_PX): DragIntent {
  if (Math.hypot(dx, dy) < slop) return 'undecided';
  return expanded || Math.abs(dx) > Math.abs(dy) ? 'pan' : 'scroll';
}

/** Zoom factor for a wheel event. Trackpad pinches send small deltas, mouse notches about 100. */
export function wheelZoomFactor(deltaY: number, deltaMode: number): number {
  const px = deltaMode === 1 ? deltaY * 33 : deltaMode === 2 ? deltaY * 400 : deltaY;
  return Math.exp(-Math.max(-0.2, Math.min(0.2, px * 0.01)));
}

type TouchMode = 'idle' | 'pending' | 'pan' | 'scroll' | 'crosshair' | 'pinch';

export function attachChartGestures(canvas: HTMLCanvasElement, keyTarget: HTMLElement, host: GestureHost): void {
  const local = (p: { clientX: number; clientY: number }) => {
    const box = canvas.getBoundingClientRect();
    return { x: p.clientX - box.left, y: p.clientY - box.top };
  };
  const inPlot = (p: { x: number; y: number }, plot: PlotBox) =>
    p.x >= plot.left && p.x <= plot.right && p.y >= plot.top && p.y <= plot.bottom;
  const fraction = (x: number, plot: PlotBox) =>
    Math.max(0, Math.min(1, (x - plot.left) / (plot.right - plot.left)));

  // --- Touch ---

  let mode: TouchMode = 'idle';
  let plot: PlotBox | null = null;
  let startView: View = host.view();
  let origin = { x: 0, y: 0 };
  let pinchDistance = 1;
  let holdTimer: ReturnType<typeof setTimeout> | undefined;
  let tapTimer: ReturnType<typeof setTimeout> | undefined;
  let lastTap = { time: -Infinity, x: 0, y: 0 };

  const beginPinch = (e: TouchEvent) => {
    clearTimeout(holdTimer);
    const [a, b] = [local(e.touches[0]), local(e.touches[1])];
    host.hideCrosshair();
    mode = 'pinch';
    startView = host.view();
    origin = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
    pinchDistance = Math.max(24, Math.hypot(a.x - b.x, a.y - b.y));
  };

  const beginPan = (x: number, y: number) => {
    mode = 'pan';
    startView = host.view();
    origin = { x, y };
  };

  canvas.addEventListener('touchstart', (e) => {
    plot = host.plot();
    if (!plot) return;
    // The page is already scrolling under the first finger; leave that gesture alone.
    if (mode === 'scroll' && e.touches.length > 1) return;
    if (e.touches.length >= 2) {
      if (e.cancelable) e.preventDefault(); // no page zoom
      clearTimeout(tapTimer);
      if (e.targetTouches.length >= 2) beginPinch(e);
      return;
    }
    const p = local(e.touches[0]);
    origin = p;
    mode = 'pending';
    clearTimeout(holdTimer);
    if (inPlot(p, plot)) {
      holdTimer = setTimeout(() => {
        if (mode !== 'pending') return;
        clearTimeout(tapTimer);
        mode = 'crosshair';
        host.showCrosshair(origin.x);
      }, LONG_PRESS_MS);
    }
  }, { passive: false });

  canvas.addEventListener('touchmove', (e) => {
    if (!plot || mode === 'idle' || mode === 'scroll') return;

    if (mode === 'pinch' && e.touches.length >= 2) {
      if (e.cancelable) e.preventDefault();
      const [a, b] = [local(e.touches[0]), local(e.touches[1])];
      const ratio = Math.hypot(a.x - b.x, a.y - b.y) / pinchDistance;
      host.setView(
        pinchView(startView, fraction(origin.x, plot), fraction((a.x + b.x) / 2, plot), ratio, host.extent()),
      );
      return;
    }

    const p = local(e.touches[0]);
    if (mode === 'pending') {
      const intent = classifyDrag(p.x - origin.x, p.y - origin.y, host.isExpanded());
      if (intent === 'undecided') return;
      clearTimeout(holdTimer);
      if (intent === 'scroll') {
        mode = 'scroll';
        return;
      }
      clearTimeout(tapTimer);
      beginPan(p.x, p.y);
    }
    if (e.cancelable) e.preventDefault();
    if (mode === 'crosshair') host.showCrosshair(p.x);
    else if (mode === 'pan') {
      host.setView(panView(startView, (p.x - origin.x) / (plot.right - plot.left), host.extent()));
    }
  }, { passive: false });

  const tap = (p: { x: number; y: number }, now: number) => {
    clearTimeout(tapTimer);
    if (now - lastTap.time < DOUBLE_TAP_MS && Math.hypot(p.x - lastTap.x, p.y - lastTap.y) < DOUBLE_TAP_PX) {
      lastTap.time = -Infinity;
      host.hideCrosshair();
      host.resetView();
      return;
    }
    lastTap = { time: now, ...p };
    if (host.crosshairVisible()) host.hideCrosshair();
    // Wait out the double-tap window, so a reset does not flash the readout first.
    else tapTimer = setTimeout(() => host.showCrosshair(p.x), DOUBLE_TAP_MS);
  };

  canvas.addEventListener('touchend', (e) => {
    clearTimeout(holdTimer);
    if (!plot) return;
    if (e.touches.length > 0) {
      // One finger of a pinch lifted: carry on panning with the other.
      if (mode === 'pinch' && e.touches.length === 1) {
        const p = local(e.touches[0]);
        beginPan(p.x, p.y);
      }
      return;
    }
    const ended = mode;
    mode = 'idle';
    if (ended === 'scroll' || ended === 'idle') return;
    // Taps on the legend go through to Chart.js as ordinary clicks.
    if (ended === 'pending' && !inPlot(origin, plot)) return;
    if (e.cancelable) e.preventDefault(); // no emulated mouse events, so no hover tooltip on touch
    if (ended === 'pending') tap(origin, e.timeStamp);
  }, { passive: false });

  canvas.addEventListener('touchcancel', () => {
    clearTimeout(holdTimer);
    mode = 'idle';
  });

  // Android fires contextmenu on a long press; older iOS zooms the page through gesturestart.
  canvas.addEventListener('contextmenu', (e) => {
    if (mode !== 'idle') e.preventDefault();
  });
  canvas.addEventListener('gesturestart', (e) => e.preventDefault());

  // --- Mouse ---

  canvas.addEventListener('pointerdown', (e) => {
    const box = host.plot();
    if (e.pointerType !== 'mouse' || e.button !== 0 || !box || !inPlot(local(e), box)) return;
    const from = e.clientX;
    let view = host.view();
    let dragging = false;

    const move = (ev: PointerEvent) => {
      if (!dragging) {
        if (Math.abs(ev.clientX - from) < 4) return;
        dragging = true;
        view = host.view();
        host.setDragging(true);
      }
      host.setView(panView(view, (ev.clientX - from) / (box.right - box.left), host.extent()));
    };
    const end = () => {
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', end);
      window.removeEventListener('pointercancel', end);
      if (dragging) host.setDragging(false);
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', end);
    window.addEventListener('pointercancel', end);
  });

  canvas.addEventListener('dblclick', (e) => {
    const box = host.plot();
    if (box && inPlot(local(e), box)) host.resetView();
  });

  // A page scroll that drifts over the chart must stay a page scroll, even if Ctrl is pressed late.
  let lastPlainWheel = -Infinity;
  canvas.addEventListener('wheel', (e) => {
    const box = host.plot();
    if (!box) return;
    const sideways = Math.abs(e.deltaX) > Math.abs(e.deltaY);
    const zoom = !sideways && (e.ctrlKey || e.metaKey || host.isExpanded());
    if (!sideways && !zoom) {
      lastPlainWheel = e.timeStamp;
      return;
    }
    e.preventDefault(); // also stops browser zoom and back-swipe
    if (!host.isExpanded() && e.timeStamp - lastPlainWheel < WHEEL_IDLE_MS) return;
    const view = host.view();
    host.setView(
      sideways
        ? panView(view, -e.deltaX / (box.right - box.left), host.extent())
        : zoomView(
            view,
            dayAtFraction(view, fraction(local(e).x, box)),
            wheelZoomFactor(e.deltaY, e.deltaMode),
            host.extent(),
          ),
    );
  }, { passive: false });

  // --- Keyboard ---

  keyTarget.addEventListener('keydown', (e) => {
    if (e.target !== keyTarget || e.ctrlKey || e.metaKey || e.altKey || !host.plot()) return;
    const view = host.view();
    const zoomBy = (factor: number) =>
      host.setView(zoomView(view, dayAtFraction(view, 0.5), factor, host.extent()), true);
    switch (e.key) {
      case 'ArrowLeft': host.setView(panView(view, 0.15, host.extent()), true); break;
      case 'ArrowRight': host.setView(panView(view, -0.15, host.extent()), true); break;
      case '+':
      case '=': zoomBy(1.4); break;
      case '-': zoomBy(1 / 1.4); break;
      case '0': host.resetView(); break;
      default: return;
    }
    e.preventDefault();
  });
}
