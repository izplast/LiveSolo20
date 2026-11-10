#!/usr/bin/env python3
"""Pure numpy indicators for the 1m scalp research line.

UHLO must stay *bit-identical* to the production screener
(``live_screener_midcap.compute_uhlo``) — otherwise the shadow series and the
backtest are not comparable. ``tests/test_scalp_indicators.py`` checks that on
random series.

DMI/ADX use Wilder smoothing (RMA), the same definition TradingView shows.
NATR reproduces ``tools/indicators.compute_natr`` exactly.

No network, no files, no globals: every function takes arrays and returns
arrays so the same code runs in the offline backtest and in the live shadow.
"""
from __future__ import annotations

from collections import deque

import numpy as np
from scipy.signal import lfilter


def uhlo_states(high, low, length: int = 15) -> tuple[np.ndarray, np.ndarray]:
    """UHLO state series, identical to the production implementation.

    Returns ``(highs, lows)`` float arrays in 0..100. The state at bar ``i``
    describes the window of bars *before* ``i`` (prod computes the state and
    only then inserts the current bar).

    Prod recomputes the window from scratch on every call; here the same
    update rule is kept as two monotonic deques, so a full series costs O(n).

    Invariants used (they follow from the prod update order):
      * highs deque is ascending front→back (front = newest, smallest level);
      * lows deque is descending front→back (front = newest, largest level);
      * ``pop()`` from the back always drops the oldest level = FIFO.
    """
    high = np.asarray(high, dtype=float)
    low = np.asarray(low, dtype=float)
    if high.shape != low.shape:
        raise ValueError("high and low must have the same shape")
    n = high.size
    out_h = np.zeros(n, dtype=float)
    out_l = np.zeros(n, dtype=float)
    if n == 0 or length <= 0:
        return out_h, out_l

    dq_h: deque[float] = deque()
    dq_l: deque[float] = deque()
    for i in range(n):
        h = high[i]
        l = low[i]

        # keep only levels >= h (list is ascending → drop the prefix)
        while dq_h and dq_h[0] < h:
            dq_h.popleft()
        while len(dq_h) > length:
            dq_h.pop()
        out_h[i] = 100.0 - 100.0 * len(dq_h) / length
        dq_h.appendleft(h)

        # keep only levels <= l (list is descending → drop the prefix)
        while dq_l and dq_l[0] > l:
            dq_l.popleft()
        while len(dq_l) > length:
            dq_l.pop()
        out_l[i] = 100.0 - 100.0 * len(dq_l) / length
        dq_l.appendleft(l)

    return out_h, out_l


def _wilder(values: np.ndarray, period: int) -> np.ndarray:
    """Wilder RMA (average form): seed = mean(first period), then RMA.

    Exact version of ``avg = (avg*(p-1) + x[i]) / p`` — the same recursion
    ``tools/indicators.compute_natr`` uses. ``lfilter`` keeps it in C, so a
    90-day 1m series costs milliseconds instead of a Python loop.
    """
    values = np.asarray(values, dtype=float)
    n = values.size
    out = np.full(n, np.nan)
    if period <= 0 or n < period:
        return out
    seed = float(np.mean(values[:period]))
    out[period - 1] = seed
    a = 1.0 - 1.0 / period
    seg, _ = lfilter([1.0 / period], [1.0, -a], values[period:], zi=[a * seed])
    out[period:] = seg
    return out


def _wilder_from_valid(values: np.ndarray, period: int) -> np.ndarray:
    """Wilder over the contiguous non-NaN tail (leading warmup is NaN)."""
    values = np.asarray(values, dtype=float)
    out = np.full(values.size, np.nan)
    valid = np.isfinite(values)
    if not valid.any():
        return out
    i0 = int(np.argmax(valid))
    seg = values[i0:]
    if not np.isfinite(seg).all():
        return out
    out[i0:] = _wilder(seg, period)
    return out


def _pad_one(values: np.ndarray) -> np.ndarray:
    """Map a series defined from bar 1 back onto the full bar grid."""
    out = np.full(values.size + 1, np.nan)
    out[1:] = values
    return out


def _shift(values: np.ndarray, k: int) -> np.ndarray:
    values = np.asarray(values, dtype=float)
    out = np.full(values.size, np.nan)
    if k <= 0:
        return values.copy()
    out[k:] = values[:-k]
    return out


def natr_series(high, low, close, period: int = 14) -> np.ndarray:
    """NATR (%) at every bar — parity with ``tools/indicators.compute_natr``."""
    high = np.asarray(high, dtype=float)
    low = np.asarray(low, dtype=float)
    close = np.asarray(close, dtype=float)
    n = close.size
    out = np.full(n, np.nan)
    if n < period + 2:
        return out
    prev_close = _shift(close, 1)
    prev_close[0] = close[0]
    tr = np.maximum(
        high - low,
        np.maximum(np.abs(high - prev_close), np.abs(low - prev_close)),
    )
    atr = _pad_one(_wilder(tr[1:], period))
    with np.errstate(divide="ignore", invalid="ignore"):
        out = atr / close * 100.0
    return out


def volume_ratio_series(volume, lookback: int = 20) -> np.ndarray:
    """vol[i] / mean(vol[i-lookback:i]); NaN until enough history."""
    vol = np.asarray(volume, dtype=float)
    n = vol.size
    out = np.full(n, np.nan)
    if lookback <= 0 or n <= lookback:
        return out
    cum = np.concatenate(([0.0], np.cumsum(vol)))
    idx = np.arange(lookback, n)
    # sum(vol[i-lookback:i]) == cum[i] - cum[i-lookback]
    avg = (cum[idx] - cum[idx - lookback]) / lookback
    with np.errstate(divide="ignore", invalid="ignore"):
        out[idx] = np.where(avg > 0, vol[idx] / avg, np.nan)
    return out


def dmi_adx(high, low, close, period: int = 14):
    """Wilder DMI/ADX.

    Returns ``(+DI, -DI, ADX)`` arrays. DI is in 0..100, ADX in 0..100.
    Warmup is NaN: DI from bar ``period``, ADX roughly from ``2*period``.
    """
    high = np.asarray(high, dtype=float)
    low = np.asarray(low, dtype=float)
    close = np.asarray(close, dtype=float)
    n = close.size
    pdi = np.full(n, np.nan)
    ndi = np.full(n, np.nan)
    adx = np.full(n, np.nan)
    if n < period + 2:
        return pdi, ndi, adx

    prev_high = _shift(high, 1)
    prev_low = _shift(low, 1)
    prev_close = _shift(close, 1)
    prev_high[0] = high[0]
    prev_low[0] = low[0]
    prev_close[0] = close[0]

    up = high - prev_high
    dn = prev_low - low
    up[0] = 0.0
    dn[0] = 0.0
    plus_dm = np.where((up > dn) & (up > 0.0), up, 0.0)
    minus_dm = np.where((dn > up) & (dn > 0.0), dn, 0.0)

    tr = np.maximum(
        high - low,
        np.maximum(np.abs(high - prev_close), np.abs(low - prev_close)),
    )
    # DI/DM start at bar 1 (bar 0 has no previous close).
    atr = _pad_one(_wilder(tr[1:], period))
    pdm = _pad_one(_wilder(plus_dm[1:], period))
    ndm = _pad_one(_wilder(minus_dm[1:], period))

    with np.errstate(divide="ignore", invalid="ignore"):
        pdi = np.where(atr > 0, 100.0 * pdm / atr, 0.0)
        ndi = np.where(atr > 0, 100.0 * ndm / atr, 0.0)
        # NaN warmup must survive: bar 0..period are still unknown.
        warm = ~np.isfinite(atr)
        pdi[warm] = np.nan
        ndi[warm] = np.nan
        dx = np.where(
            (pdi + ndi) > 0,
            100.0 * np.abs(pdi - ndi) / (pdi + ndi),
            0.0,
        )
    dx[warm] = np.nan
    adx = _wilder_from_valid(dx, period)
    return pdi, ndi, adx
