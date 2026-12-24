"""Quota-aware Open-Meteo weather download for Grid Builder availability.

Open-Meteo's free tier allows 600 API calls per minute, 5 000 per hour and
10 000 per day, and a request longer than two weeks counts as several calls
(https://open-meteo.com/en/pricing): one location-year of hourly data costs
≈ 26 calls. Firing requests as fast as a thread pool allows therefore hits the
per-minute limit after ~23 locations, and a short retry backoff never outlasts
the one-minute window — every location after that came back empty.

This module paces requests to a per-minute call budget, waits out the window
when Open-Meteo still answers HTTP 429, stops cleanly (instead of hammering)
when the hourly / daily quota is exhausted, and caches every downloaded cell
on disk so a re-run only fetches what is missing.

One request per grid cell fetches the variables for both solar and wind (four
variables cost the same as one: the multiplier only starts above ten), and the
capacity factors are then computed locally with the models of ``solarex`` and
``windrex``. The data are Open-Meteo's best match (``open_meteo``) or ERA5
(``era5``).
"""

from __future__ import annotations

import logging
import os
import random
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable, Optional

import numpy as np

logger = logging.getLogger(__name__)

ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
VARIABLES = ("shortwave_radiation", "temperature_2m",
             "wind_speed_10m", "wind_speed_100m")

# Free tier: 600 calls/min. Keep headroom for other Open-Meteo users in the
# same session (e.g. the demand step's ERA5 temperature fetch).
CALLS_PER_MINUTE_BUDGET = 500.0

_MAX_ATTEMPTS = 6
# A full year of hourly data can take well over a minute to be served.
_TIMEOUT_S = 120
_MINUTE_S = 60.0


class OpenMeteoQuotaExhausted(RuntimeError):
    """The hourly or daily Open-Meteo quota is used up; retrying now is futile."""


def request_cost(n_days: int, n_variables: int) -> float:
    """API calls one single-location request is billed as (fractional):
    two weeks and ≤ 10 variables count as one call, scaling linearly."""
    return max(1.0, n_days / 14.0) * max(1.0, n_variables / 10.0)


def year_request_cost(year: int) -> float:
    days = 366 if (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)) else 365
    return request_cost(days, len(VARIABLES))


def default_cache_dir() -> Path:
    override = os.environ.get("ESFEX_WEATHER_CACHE")
    if override:
        return Path(override)
    return Path.home() / ".cache" / "esfex" / "weather" / "open_meteo"


class MinuteRateLimiter:
    """Thread-safe sliding-window limiter on billed API calls per minute.

    ``acquire(cost)`` blocks until the call fits in the last-60-s budget;
    ``pause(seconds)`` holds every caller back (used after a 429)."""

    def __init__(self, budget: float = CALLS_PER_MINUTE_BUDGET,
                 clock: Optional[Callable[[], float]] = None,
                 sleep: Optional[Callable[[float], None]] = None):
        self.budget = budget
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._lock = threading.Lock()
        self._events: deque[tuple[float, float]] = deque()
        self._paused_until = 0.0

    def acquire(self, cost: float) -> None:
        cost = min(cost, self.budget)
        while True:
            with self._lock:
                now = self._clock()
                while self._events and now - self._events[0][0] >= _MINUTE_S:
                    self._events.popleft()
                used = sum(c for _, c in self._events)
                if now >= self._paused_until and used + cost <= self.budget:
                    self._events.append((now, cost))
                    return
                wait = max(self._paused_until - now, 0.0)
                if used + cost > self.budget and self._events:
                    wait = max(wait, _MINUTE_S - (now - self._events[0][0]))
            self._sleep(max(wait, 0.05))

    def pause(self, seconds: float) -> None:
        with self._lock:
            self._paused_until = max(self._paused_until,
                                     self._clock() + seconds)


def _cache_path(cache_dir: Path, lat: float, lon: float, year: int,
                source: str = "open_meteo") -> Path:
    tag = "" if source == "open_meteo" else f"{source}_"
    return cache_dir / f"{tag}{year}_{lat:+08.3f}_{lon:+09.3f}.npz"


def paced_get(
    url: str,
    params: dict,
    cost: float,
    limiter: MinuteRateLimiter,
    stop: Optional[threading.Event] = None,
    sleep: Optional[Callable[[float], None]] = None,
) -> Optional[dict]:
    """The JSON body of one Open-Meteo request billed as ``cost`` calls, under
    the limiter's budget. Returns None if ``stop`` is set before it succeeds.

    A per-minute 429 pauses every caller until the window rolls over; a 5xx,
    a timeout or an unreadable body is retried with backoff. Raises
    :class:`OpenMeteoQuotaExhausted` on an hourly / daily limit, and the last
    error when every attempt fails.
    """
    import requests

    sleep = sleep or time.sleep
    last_exc: Optional[Exception] = None
    for attempt in range(_MAX_ATTEMPTS):
        if stop is not None and stop.is_set():
            return None
        limiter.acquire(cost)
        if stop is not None and stop.is_set():
            return None
        try:
            resp = requests.get(url, params=params, timeout=_TIMEOUT_S)
        except Exception as exc:  # timeout / connection reset
            last_exc = exc
            sleep(2.0 * (2 ** attempt) * (0.5 + random.random()))
            continue

        if resp.status_code == 429:
            reason = _error_reason(resp)
            low = reason.lower()
            if "hour" in low or "daily" in low or "day" in low:
                raise OpenMeteoQuotaExhausted(reason or "Open-Meteo quota exhausted")
            # Per-minute limit: everyone waits for the window to roll over.
            wait = _retry_after(resp) or _MINUTE_S
            logger.info("Open-Meteo minute limit hit — pausing %.0f s", wait)
            limiter.pause(wait + random.uniform(0.0, 3.0))
            last_exc = RuntimeError(reason or "HTTP 429")
            continue
        if resp.status_code >= 500:
            last_exc = RuntimeError(f"HTTP {resp.status_code}")
            sleep(2.0 * (2 ** attempt) * (0.5 + random.random()))
            continue
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}: {_error_reason(resp)}")

        # A 200 can still carry a truncated / non-JSON body under load:
        # treat it as transient, like a 5xx.
        try:
            return resp.json() or {}
        except ValueError as exc:
            last_exc = RuntimeError(f"unreadable Open-Meteo response: {exc}")
            sleep(2.0 * (2 ** attempt) * (0.5 + random.random()))
            continue

    assert last_exc is not None
    raise last_exc


def fetch_cell_weather(
    lat: float,
    lon: float,
    year: int,
    limiter: MinuteRateLimiter,
    cache_dir: Optional[Path] = None,
    stop: Optional[threading.Event] = None,
    sleep: Optional[Callable[[float], None]] = None,
    source: str = "open_meteo",
) -> Optional[dict[str, np.ndarray]]:
    """Hourly ``VARIABLES`` of *source* (``open_meteo`` or ``era5``) for one
    location-year, from the disk cache or Open-Meteo. Returns None if ``stop``
    is set before a download succeeds.

    Raises :class:`OpenMeteoQuotaExhausted` on an hourly / daily limit, and
    the last error when every attempt fails.
    """
    cache_dir = cache_dir or default_cache_dir()
    path = _cache_path(cache_dir, lat, lon, year, source)
    if path.exists():
        try:
            with np.load(path) as z:
                return {k: z[k] for k in VARIABLES}
        except Exception:
            logger.debug("Unreadable weather cache %s — re-downloading", path)

    params = {
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "start_date": f"{year}-01-01",
        "end_date": f"{year}-12-31",
        "hourly": ",".join(VARIABLES),
        "wind_speed_unit": "ms",
        "timezone": "UTC",
    }
    if source == "era5":
        params["models"] = "era5"
    body = paced_get(ARCHIVE_URL, params, year_request_cost(year), limiter, stop, sleep)
    if body is None:
        return None
    hourly = body.get("hourly", {})
    data = {k: np.asarray([np.nan if v is None else v
                           for v in hourly.get(k, [])], dtype=np.float32)
            for k in VARIABLES}
    if data["shortwave_radiation"].size == 0 or data["wind_speed_100m"].size == 0:
        raise RuntimeError("Open-Meteo returned no hourly data")
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp.npz")
        np.savez_compressed(tmp, **data)
        os.replace(tmp, path)
    except Exception as exc:
        logger.debug("Could not cache weather at %s: %s", path, exc)
    return data


def _error_reason(resp) -> str:
    try:
        return str((resp.json() or {}).get("reason", ""))
    except Exception:
        return ""


def _retry_after(resp) -> Optional[float]:
    try:
        v = float(resp.headers.get("Retry-After", ""))
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


# ── Capacity factors ────────────────────────────────────────────────


def solar_cf(weather: dict[str, np.ndarray], lat: float, lon: float,
             year: int) -> np.ndarray:
    """Hourly PV capacity factor of a cell for solarex's default module and
    orientation."""
    from solarex.core.panel import panel_cf

    return panel_cf(weather["shortwave_radiation"], weather["temperature_2m"],
                    lat, lon, year, "open_meteo")


def wind_cf(weather: dict[str, np.ndarray], hub_height: int = 80) -> np.ndarray:
    """Hourly wind capacity factor of a cell for windrex's default turbine."""
    from windrex.core.capacity_factor import (
        _resolve_power_curve,
        _wind_speed_to_hourly_cf,
        normalize_to_8760,
    )
    from windrex.core.shear import hourly_shear, speed_at_height

    ws100 = np.nan_to_num(weather["wind_speed_100m"].astype(float))
    ws10 = np.nan_to_num(weather["wind_speed_10m"].astype(float))
    if ws10.size:
        ws100 = speed_at_height(ws100, hourly_shear(ws10, ws100, 10.0, 100.0),
                                100.0, hub_height)
    curve = _resolve_power_curve(None, None, 3.0, None)
    return normalize_to_8760(_wind_speed_to_hourly_cf(ws100, *curve))
