"""
Live BTC spot price with a shared server-side cache.

Only used to *place* the current price against the already-fitted daily model
(GET /live). It never writes to btc_daily.csv and never triggers a refit.

Every visitor shares one cached quote, so upstream calls are bounded by the TTL
(default 300 s, about 8.6k calls/month) regardless of traffic.
"""

from __future__ import annotations

import datetime as dt
import os
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

import requests

COINGECKO_SIMPLE_URL = "https://api.coingecko.com/api/v3/simple/price"
COINBASE_SPOT_URL = "https://api.coinbase.com/v2/prices/BTC-USD/spot"

DEFAULT_TTL_SECONDS = 300
# If every source fails, keep serving the last good quote for at most this long.
MAX_STALE_SECONDS = 1800
REQUEST_TIMEOUT = 8
# With no usable quote to serve meanwhile, callers wait at most this long for another thread's refresh.
NO_QUOTE_WAIT_SECONDS = 2.0


@dataclass(frozen=True)
class LiveQuote:
    price: float
    source: str
    fetched_at: dt.datetime  # UTC


def _fetch_coingecko(session: requests.Session) -> Tuple[float, str]:
    headers = {}
    api_key = (os.getenv("COINGECKO_API_KEY") or "").strip()
    if api_key:
        headers["x-cg-demo-api-key"] = api_key
    resp = session.get(
        COINGECKO_SIMPLE_URL,
        params={"ids": "bitcoin", "vs_currencies": "usd"},
        headers=headers,
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    return float(resp.json()["bitcoin"]["usd"]), "coingecko"


def _fetch_coinbase(session: requests.Session) -> Tuple[float, str]:
    resp = session.get(COINBASE_SPOT_URL, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    return float(resp.json()["data"]["amount"]), "coinbase"


DEFAULT_SOURCES: List[Callable[[requests.Session], Tuple[float, str]]] = [
    _fetch_coingecko,
    _fetch_coinbase,
]


class LivePriceCache:
    def __init__(
        self,
        ttl_seconds: Optional[int] = None,
        sources: Optional[List[Callable[[requests.Session], Tuple[float, str]]]] = None,
        clock: Callable[[], float] = time.monotonic,
        is_plausible: Optional[Callable[[float], bool]] = None,
    ) -> None:
        if ttl_seconds is None:
            ttl_seconds = int(os.getenv("LIVE_PRICE_TTL_SECONDS") or DEFAULT_TTL_SECONDS)
        self.ttl_seconds = max(30, ttl_seconds)
        self.sources = sources if sources is not None else DEFAULT_SOURCES
        self._clock = clock
        self._is_plausible = is_plausible or (lambda _price: True)
        self._refresh_lock = threading.Lock()  # held by the one thread talking to upstreams
        self._quote: Optional[LiveQuote] = None
        self._quote_at: float = 0.0  # monotonic time of last successful fetch
        self._last_attempt: float = float("-inf")
        self._session = requests.Session()
        self._session.headers["User-Agent"] = "btc-power-law-dashboard/1.0"

    def get(self) -> Optional[LiveQuote]:
        """Return a fresh-enough quote, refreshing at most once per TTL. None if unavailable.

        One thread refreshes; the others get the last quote straight away, so a slow
        provider cannot tie up the worker threads every other endpoint shares.
        """
        if self._is_younger_than(self.ttl_seconds):
            return self._quote
        wait = 0.0 if self._is_younger_than(MAX_STALE_SECONDS) else NO_QUOTE_WAIT_SECONDS
        if self._refresh_lock.acquire(timeout=wait):
            try:
                self._refresh_if_due()
            finally:
                self._refresh_lock.release()
        return self._quote if self._is_younger_than(MAX_STALE_SECONDS) else None

    def _is_younger_than(self, seconds: float) -> bool:
        return self._quote is not None and self._clock() - self._quote_at < seconds

    def _refresh_if_due(self) -> None:
        now = self._clock()
        # Back off after a failed round too, so a dead upstream isn't hammered per request.
        if self._is_younger_than(self.ttl_seconds) or now - self._last_attempt < min(60, self.ttl_seconds):
            return
        self._last_attempt = now
        for source in self.sources:
            try:
                price, name = source(self._session)
            except Exception as exc:  # network, HTTP, or parse errors
                print(f"live price source failed: {exc}")
                continue
            if not price > 0 or not self._is_plausible(price):
                print(f"live price source {name} returned an implausible price: {price}")
                continue
            # Time first: a reader that sees the new quote must not pair it with the old time.
            self._quote_at = now
            self._quote = LiveQuote(price, name, dt.datetime.now(dt.timezone.utc))
            return
