#!/usr/bin/env python3
"""1m scalp strategy layer: signal on 1m, confirmation on 5m/15m.

Everything is config-driven (``config/scalp.yml``): the 1m engine and the
higher-TF confirmation engine are each ``uhlo`` or ``dmi``, with their own
parameters. This module owns the *rules only* — no network, no journal, no
orders — so the offline backtest and the live shadow runner execute exactly
the same function.

Contract
--------
``TFSeries``   — one timeframe as numpy arrays (+ lazy indicator caches).
``sides()``    — engine config → int8 array, 1 = Buy, -1 = Sell, 0 = none.
``signal_candidates()`` — 1m × higher-TF agreement + filters → signal indices.
``simulate_trade()``    — next-bar entry and TP/SL/timeout resolution.

No look-ahead: the higher-TF state is taken from the last bar that was already
closed at the close of the 1m signal bar, and entry is the *next* bar's open.
"""
from __future__ import annotations

import copy
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml

from tools.scalp_indicators import (
    dmi_adx,
    natr_series,
    uhlo_states,
    volume_ratio_series,
)

BAR_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000}

DEFAULTS: dict[str, Any] = {
    "scalp": {
        "tf_signal": "1m",
        "tf_confirm": "5m",
        "signal": {
            "engine": "uhlo",
            "uhlo": {
                "length": 15,
                "fast_min": 80.0,
                "fast_max": 20.0,
                "corner_guard": True,
                "extreme_guard": True,
                "slow_length": 0,
                "slow_min": 80.0,
                "slow_max": 20.0,
            },
            "dmi": {
                "period": 14,
                "adx_min": 20.0,
                "di_spread_min": 0.0,
                "adx_rising_lookback": 0,
                "di_cross_lookback": 0,
            },
        },
        "confirm": {
            "engine": "dmi",
            "uhlo": {
                "length": 20,
                "fast_min": 80.0,
                "fast_max": 20.0,
                "corner_guard": False,
                "extreme_guard": False,
                "slow_length": 0,
                "slow_min": 80.0,
                "slow_max": 20.0,
            },
            "dmi": {
                "period": 14,
                "adx_min": 18.0,
                "di_spread_min": 0.0,
                "adx_rising_lookback": 0,
                "di_cross_lookback": 0,
            },
        },
        "filters": {
            "natr_period": 14,
            "natr_min": 0.0,
            "natr_max": 100.0,
            "min_atr_pct": 0.25,
            "vol_lookback": 20,
            "vol_mult": 0.0,
            "cooldown_sec": 300,
        },
        "exit": {
            "tp_atr": 1.1,
            "sl_atr": 1.0,
            "hold_bars": 7,
            "fee_pct": 0.11,
            "stop_slip_pct": 0.0,
        },
    }
}


# ── config ───────────────────────────────────────────────────────────────────


def _deep_merge(base: dict, extra: dict | None) -> dict:
    if not extra:
        return base
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def load_config(path: str | Path | None = None) -> dict:
    """Load ``config/scalp.yml`` merged over ``DEFAULTS``.

    ``yaml.safe_load`` may return ``{"scalp": {...}}`` or the bare scalp block;
    both are accepted.
    """
    cfg = copy.deepcopy(DEFAULTS)
    if path is None:
        path = Path(__file__).resolve().parent.parent / "config" / "scalp.yml"
    path = Path(path)
    if path.exists():
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if "scalp" in data and isinstance(data["scalp"], dict):
            data = data["scalp"]
        _deep_merge(cfg["scalp"], data)
    return cfg


# ── data ─────────────────────────────────────────────────────────────────────


def _ts_ms(series: pd.Series) -> np.ndarray:
    """Timestamps → int64 milliseconds.

    Parquet keeps ``datetime64[ms]`` here, so ``astype("int64")`` already
    returns milliseconds — blindly dividing by 1e6 (the ns assumption) shifted
    every timestamp into the seconds range and broke HTF alignment. Normalise
    by magnitude instead of trusting a unit.
    """
    if pd.api.types.is_numeric_dtype(series):
        ts = series.to_numpy(dtype="int64")
    else:
        ts = pd.to_datetime(series, utc=True).astype("int64").to_numpy()
    if ts.size == 0:
        return ts.astype("int64")
    m = int(np.max(np.abs(ts)))
    if m >= 10**17:      # nanoseconds
        ts = ts // 10**6
    elif m >= 10**14:    # microseconds
        ts = ts // 10**3
    elif m >= 10**11:    # already milliseconds
        pass
    else:                # seconds
        ts = ts * 1000
    return ts.astype("int64")


def resample_ohlcv(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    """1m OHLCV → higher TF (``5min``/``15min``), UTC, closed bars only."""
    frame = df.copy()
    frame["ts"] = pd.to_datetime(frame["ts"], utc=True)
    frame = frame.set_index("ts").sort_index()
    out = (
        frame.resample(rule, label="left", closed="left")
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
        )
        .dropna(subset=["open", "high", "low", "close"])
        .reset_index()
    )
    return out


class TFSeries:
    """One timeframe: raw arrays + lazy indicator caches."""

    __slots__ = (
        "ts", "open", "high", "low", "close", "volume", "tf_ms",
        "_uhlo", "_dmi", "_natr", "_vr",
    )

    def __init__(self, ts, open_, high, low, close, volume, tf_ms: int):
        self.ts = np.asarray(ts, dtype=np.int64)
        self.open = np.asarray(open_, dtype=float)
        self.high = np.asarray(high, dtype=float)
        self.low = np.asarray(low, dtype=float)
        self.close = np.asarray(close, dtype=float)
        self.volume = np.asarray(volume, dtype=float)
        self.tf_ms = int(tf_ms)
        self._uhlo: dict[int, tuple[np.ndarray, np.ndarray]] = {}
        self._dmi: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
        self._natr: dict[int, np.ndarray] = {}
        self._vr: dict[int, np.ndarray] = {}

    @classmethod
    def from_df(cls, df: pd.DataFrame, tf_ms: int) -> "TFSeries":
        return cls(
            ts=_ts_ms(df["ts"]),
            open_=df["open"],
            high=df["high"],
            low=df["low"],
            close=df["close"],
            volume=df["volume"],
            tf_ms=tf_ms,
        )

    def __len__(self) -> int:
        return int(self.ts.size)

    def uhlo(self, length: int) -> tuple[np.ndarray, np.ndarray]:
        length = int(length)
        if length not in self._uhlo:
            self._uhlo[length] = uhlo_states(self.high, self.low, length)
        return self._uhlo[length]

    def dmi(self, period: int):
        period = int(period)
        if period not in self._dmi:
            self._dmi[period] = dmi_adx(self.high, self.low, self.close, period)
        return self._dmi[period]

    def natr(self, period: int) -> np.ndarray:
        period = int(period)
        if period not in self._natr:
            self._natr[period] = natr_series(
                self.high, self.low, self.close, period
            )
        return self._natr[period]

    def vol_ratio(self, lookback: int) -> np.ndarray:
        lookback = int(lookback)
        if lookback not in self._vr:
            self._vr[lookback] = volume_ratio_series(self.volume, lookback)
        return self._vr[lookback]


# ── engines ──────────────────────────────────────────────────────────────────


def _shift(values: np.ndarray, k: int) -> np.ndarray:
    values = np.asarray(values, dtype=float)
    out = np.full(values.size, np.nan)
    if k <= 0:
        return values.copy()
    out[k:] = values[:-k]
    return out


def sides(series: TFSeries, engine_cfg: dict) -> np.ndarray:
    """Engine config → int8 side array (1 Buy, -1 Sell, 0 none)."""
    engine = str(engine_cfg.get("engine", "uhlo")).lower()
    n = len(series)

    if engine == "uhlo":
        p = engine_cfg.get("uhlo") or {}
        length = int(p.get("length", 15))
        fast_min = float(p.get("fast_min", 80.0))
        fast_max = float(p.get("fast_max", 20.0))
        highs, lows = series.uhlo(length)
        buy = (highs >= fast_min) & (lows <= fast_max)
        sell = (lows >= fast_min) & (highs <= fast_max)

        slow_length = int(p.get("slow_length", 0) or 0)
        if slow_length > 1:
            slow_min = float(p.get("slow_min", 80.0))
            slow_max = float(p.get("slow_max", 20.0))
            h2, l2 = series.uhlo(slow_length)
            buy &= (h2 >= slow_min) & (l2 <= slow_max)
            sell &= (l2 >= slow_min) & (h2 <= slow_max)

        if p.get("corner_guard", True):
            eps = 1e-9
            corner = (
                ((highs <= eps) & (lows >= 100.0 - eps))
                | ((lows <= eps) & (highs >= 100.0 - eps))
            )
            buy &= ~corner
            sell &= ~corner

        if p.get("extreme_guard", True):
            prev_h = _shift(highs, 1)
            prev_l = _shift(lows, 1)
            extreme = (
                ((prev_h >= 99.9) & (prev_l <= 0.1))
                | ((prev_l >= 99.9) & (prev_h <= 0.1))
            )
            buy &= ~np.nan_to_num(extreme, nan=0.0).astype(bool)
            sell &= ~np.nan_to_num(extreme, nan=0.0).astype(bool)

        out = np.zeros(n, dtype=np.int8)
        out[buy] = 1
        out[sell] = -1
        return out

    if engine == "dmi":
        p = engine_cfg.get("dmi") or {}
        period = int(p.get("period", 14))
        adx_min = float(p.get("adx_min", 20.0))
        pdi, ndi, adx = series.dmi(period)
        buy = (pdi > ndi) & (adx >= adx_min)
        sell = (ndi > pdi) & (adx >= adx_min)

        # «+DI выше -DI больше чем на N единиц» — сила направленного перевеса,
        # а не просто факт пересечения. 0 = выключено. Порог строгий (>), как
        # в постановке «разница больше 40»; при 40.0 ровно сигнала нет.
        # Sell — зеркало того же условия на -DI.
        spread_min = float(p.get("di_spread_min", 0.0) or 0.0)
        if spread_min > 0:
            buy &= (pdi - ndi) > spread_min
            sell &= (ndi - pdi) > spread_min

        rising_lb = int(p.get("adx_rising_lookback", 0) or 0)
        if rising_lb > 0:
            rising = adx > _shift(adx, rising_lb)
            buy &= rising
            sell &= rising

        cross_lb = int(p.get("di_cross_lookback", 0) or 0)
        if cross_lb > 0:
            prev_p = _shift(pdi, cross_lb)
            prev_n = _shift(ndi, cross_lb)
            buy &= prev_p <= prev_n
            sell &= prev_n <= prev_p

        out = np.zeros(n, dtype=np.int8)
        out[buy] = 1
        out[sell] = -1
        return out

    raise ValueError(f"unknown engine: {engine!r} (expected 'uhlo' or 'dmi')")


# ── signal assembly ──────────────────────────────────────────────────────────


def confirm_sides(ser1: TFSeries, ser_htf: TFSeries, engine_cfg: dict) -> np.ndarray:
    """Higher-TF side aligned to 1m bars, using the last *closed* HTF bar.

    For a 1m bar starting at ``t`` we know everything up to ``t + 60s``. The
    last HTF bar closed by then is the one with ``start + tf_ms <= t + 60s``.
    A stale alignment (data gap) is treated as "no confirmation", never as the
    previous side.
    """
    sh = sides(ser_htf, engine_cfg)
    n1 = len(ser1)
    out = np.zeros(n1, dtype=np.int8)
    if len(ser_htf) == 0:
        return out
    # Everything up to the close of the 1m bar is known at t + 60s.
    known_at = ser1.ts + 60_000
    target = known_at - ser_htf.tf_ms
    j = np.searchsorted(ser_htf.ts, target, side="right") - 1
    ok = j >= 0
    if not ok.any():
        return out
    jj = np.clip(j, 0, len(ser_htf) - 1)
    closed_at = ser_htf.ts[jj] + ser_htf.tf_ms
    # searchsorted guarantees closed_at <= known_at; a gap larger than one HTF
    # bar means the series is stale there → no confirmation (never the old side).
    fresh = (known_at - closed_at) <= ser_htf.tf_ms
    ok &= fresh
    out[ok] = sh[jj[ok]]
    return out


def signal_candidates(ser1: TFSeries, ser_htf: TFSeries, cfg: dict):
    """All 1m bars where signal and confirmation agree, after filters.

    Returns ``(indices, sides, atr_pct, confirm_sides)`` — numpy arrays of
    equal length, sorted by index.
    """
    s1 = sides(ser1, cfg["signal"])
    conf = confirm_sides(ser1, ser_htf, cfg["confirm"])
    ok = (s1 != 0) & (s1 == conf)

    filters = cfg.get("filters") or {}
    atr = ser1.natr(int(filters.get("natr_period", 14)))
    lo = max(
        float(filters.get("natr_min", 0.0)),
        float(filters.get("min_atr_pct", 0.0)),
    )
    hi = float(filters.get("natr_max", 100.0))
    ok &= np.isfinite(atr) & (atr >= lo) & (atr <= hi)

    vol_mult = float(filters.get("vol_mult", 0.0) or 0.0)
    if vol_mult > 0:
        vr = ser1.vol_ratio(int(filters.get("vol_lookback", 20)))
        ok &= np.isfinite(vr) & (vr >= vol_mult)

    idx = np.flatnonzero(ok)
    return idx, s1[idx], atr[idx], conf[idx]


# ── exit simulation ──────────────────────────────────────────────────────────


def simulate_trade(
    series: TFSeries,
    i: int,
    side: int,
    atr_pct: float,
    exit_cfg: dict,
) -> dict | None:
    """Enter at the open of bar ``i+1``; resolve TP/SL/timeout conservatively.

    * TP/SL distances are multiples of the ATR% at the signal bar;
    * stop wins when TP and SL are both touched inside one bar;
    * a stop exit pays ``stop_slip_pct`` extra;
    * a trade that would run past the data end is skipped, not truncated.
    """
    if side not in (-1, 1) or not math.isfinite(atr_pct) or atr_pct <= 0:
        return None
    n = len(series)
    tp_atr = float(exit_cfg.get("tp_atr", 1.1))
    sl_atr = float(exit_cfg.get("sl_atr", 1.0))
    hold = int(exit_cfg.get("hold_bars", 7))
    fee = float(exit_cfg.get("fee_pct", 0.11))
    slip = float(exit_cfg.get("stop_slip_pct", 0.0) or 0.0)
    if hold <= 0 or i + 1 >= n:
        return None
    if i + hold > n - 1:
        return None

    entry_i = i + 1
    entry = float(series.open[entry_i])
    if not math.isfinite(entry) or entry <= 0:
        return None

    tp_dist = atr_pct * tp_atr / 100.0
    sl_dist = atr_pct * sl_atr / 100.0
    if side > 0:
        tp_px = entry * (1.0 + tp_dist)
        sl_px = entry * (1.0 - sl_dist)
    else:
        tp_px = entry * (1.0 - tp_dist)
        sl_px = entry * (1.0 + sl_dist)

    end_i = entry_i + hold  # exclusive
    exit_i = end_i - 1
    exit_px = float(series.close[exit_i])
    reason = "timeout"

    for k in range(entry_i, end_i):
        hi = float(series.high[k])
        lo = float(series.low[k])
        if side > 0:
            if lo <= sl_px:
                exit_px = sl_px * (1.0 - slip / 100.0)
                exit_i, reason = k, "sl"
                break
            if hi >= tp_px:
                exit_px, exit_i, reason = tp_px, k, "tp"
                break
        else:
            if hi >= sl_px:
                exit_px = sl_px * (1.0 + slip / 100.0)
                exit_i, reason = k, "sl"
                break
            if lo <= tp_px:
                exit_px, exit_i, reason = tp_px, k, "tp"
                break

    if side > 0:
        net = (exit_px / entry - 1.0) * 100.0 - fee
    else:
        net = (1.0 - exit_px / entry) * 100.0 - fee

    return {
        "signal_i": int(i),
        "entry_i": int(entry_i),
        "exit_i": int(exit_i),
        "side": int(side),
        "ts": int(series.ts[i]),
        "entry_ts": int(series.ts[entry_i]),
        "exit_ts": int(series.ts[exit_i]),
        "entry": entry,
        "exit": exit_px,
        "atr_pct": float(atr_pct),
        "net_pct": float(net),
        "reason": reason,
    }
