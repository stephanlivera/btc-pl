/**
 * Expanded main chart. Uses the Fullscreen API where it works; iPhone Safari only supports it for
 * video, so there (or when the request is refused) the card becomes a fixed overlay instead.
 * Both look the same: the card carries `is-expanded` and shows its close button.
 */
import { state } from './state';

export function setupChartExpand(): void {
  const card = document.getElementById('main-chart-card');
  const openBtn = document.getElementById('chart-fullscreen-btn');
  const closeBtn = document.getElementById('chart-close-btn');
  if (!card || !openBtn || !closeBtn) return;

  let undoOverlay: (() => void) | null = null;

  const setExpanded = (on: boolean) => {
    if (card.classList.contains('is-expanded') === on) return;
    card.classList.toggle('is-expanded', on);
    openBtn.setAttribute('aria-expanded', String(on));
    state.chart?.resize();
    (on ? closeBtn : openBtn).focus({ preventScroll: true });
  };

  const openOverlay = () => {
    if (undoOverlay) return;
    // overflow: hidden alone does not stop iOS from scrolling the page behind a fixed element.
    const scrollY = window.scrollY;
    document.documentElement.classList.add('chart-overlay-open');
    document.body.style.top = `-${scrollY}px`;

    // Everything outside the card is out of reach for focus and screen readers.
    const inerted: Element[] = [];
    for (let node: Element = card; node.parentElement && node !== document.body; node = node.parentElement) {
      for (const sibling of node.parentElement.children) {
        if (sibling === node || sibling.hasAttribute('inert')) continue;
        sibling.setAttribute('inert', '');
        inerted.push(sibling);
      }
    }

    undoOverlay = () => {
      undoOverlay = null;
      inerted.forEach((el) => el.removeAttribute('inert'));
      document.documentElement.classList.remove('chart-overlay-open');
      document.body.style.top = '';
      setExpanded(false);
      window.scrollTo({ top: scrollY, behavior: 'instant' });
    };
    setExpanded(true);
  };

  const close = () => {
    if (undoOverlay) undoOverlay();
    else if (document.fullscreenElement === card) void document.exitFullscreen();
  };

  openBtn.addEventListener('click', async () => {
    if (!card.requestFullscreen || !document.fullscreenEnabled) return openOverlay();
    try {
      await card.requestFullscreen();
    } catch {
      openOverlay();
    }
  });
  closeBtn.addEventListener('click', close);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && undoOverlay) close(); // native fullscreen handles Esc itself
  });
  document.addEventListener('fullscreenchange', () => {
    if (!undoOverlay) setExpanded(document.fullscreenElement === card);
  });
}
