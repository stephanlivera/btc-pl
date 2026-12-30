# Power Law Frontend

> **Note**: For the best instructions on running the full stack, see the project root [README.md](../README.md).

This is the production frontend (Vite + TypeScript + Chart.js). It fetches the fitted model from the Python backend and computes the curves in the browser.

## Running the Frontend

See the root [README.md](../README.md) for the best current instructions.

Quick version:

```bash
npm install
npm run dev
```

Vite runs on port 5173 and proxies `/api/*` → backend (port 8000).

## Tech Stack

- Vite + TypeScript
- Chart.js (log scales + custom ticks)
- Tailwind CSS plus one theme stylesheet (`src/terminal-bloomberg.css`)

## Current Implementation

| File | Contents |
|------|----------|
| `src/main.ts` | Start-up, Retry, chart controls, lazy loading of the lower cards |
| `src/api.ts` | API calls and shared caches; model URLs carry the data version from `/health` |
| `src/verdict.ts`, `src/live.ts` | Headline, four figures, position rail, live price |
| `src/mainChart.ts` | Main chart: price, trend, bands, Q1 floor, tooltips |
| `src/cards.ts` | Floor, year-end prices, At a glance, CAGR, correlations, fit over time, falsifiability |
| `src/monteCarloCard.ts`, `src/monteCarloModel.ts` | Monte Carlo futures, simulated in a web worker |
| `src/utils.ts` | Pure, tested helpers: curves, ranks, labels, UTC dates, axis ticks |

Quantile regression, the band offsets and the upside decay rate are fitted in the Python backend.
