#!/usr/bin/env python3
"""Parity checks for tools/scalp_indicators.py.

The scalp backtest is only useful if its indicators are the *same* indicators
the live screener uses. This test pins:

  * UHLO state series == live_screener_midcap.compute_uhlo (bit-identical);
  * UHLO last-3 == live_screener_midcap.compute_uhlo_last3;
  * NATR series last value == tools.indicators.compute_natr;
  * DMI/ADX sanity (bounds, warmup NaN, uptrend direction, flat market).

Run:  python3 tests/test_scalp_indicators.py   (exit 0 = ok, else FAILED: N)
"""
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT, ROOT / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from scalp_indicators import dmi_adx, natr_series, uhlo_states  # noqa: E402

from live_screener_midcap import (  # noqa: E402
    compute_uhlo,
    compute_uhlo_last3,
)
from tools.indicators import compute_natr  # noqa: E402

FAILS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAILS
    if not cond:
        FAILS += 1
        print(f"FAIL {name} {detail}")


def random_bars(rng, n: int):
    close = 100.0 * np.cumprod(1.0 + rng.normal(0.0, 0.002, n))
    span = np.abs(rng.normal(0.0, 0.003, n))
    high = close * (1.0 + span)
    low = close * (1.0 - span)
    vol = rng.integers(1, 10_000, n).astype(float)
    return high, low, close, vol


def as_klines(high, low, close, vol):
    return [
        [i * 60_000, close[i], high[i], low[i], close[i], vol[i]]
        for i in range(len(close))
    ]


# ── 1. UHLO parity ───────────────────────────────────────────────────────────
rng = np.random.default_rng(12345)
for trial in range(60):
    n = int(rng.integers(25, 400))
    high, low, close, vol = random_bars(rng, n)
    klines = as_klines(high, low, close, vol)
    for length in (5, 10, 15, 20, 30):
        hs, ls = uhlo_states(high, low, length)
        prod = compute_uhlo(klines, length)
        check(
            f"uhlo parity trial={trial} len={length} highs",
            abs(hs[-1] - prod["highs"]) < 1e-9,
            f"ours={hs[-1]} prod={prod['highs']}",
        )
        check(
            f"uhlo parity trial={trial} len={length} lows",
            abs(ls[-1] - prod["lows"]) < 1e-9,
            f"ours={ls[-1]} prod={prod['lows']}",
        )

# ── 2. UHLO last-3 parity ────────────────────────────────────────────────────
for trial in range(20):
    n = int(rng.integers(40, 300))
    high, low, close, vol = random_bars(rng, n)
    klines = as_klines(high, low, close, vol)
    length = 15
    hs, ls = uhlo_states(high, low, length)
    p2, p1, cur = compute_uhlo_last3(klines, length)
    for offset, prod in ((-3, p2), (-2, p1), (-1, cur)):
        check(
            f"uhlo last3 trial={trial} off={offset}",
            abs(hs[offset] - prod["highs"]) < 1e-9
            and abs(ls[offset] - prod["lows"]) < 1e-9,
            f"ours=({hs[offset]},{ls[offset]}) prod=({prod['highs']},{prod['lows']})",
        )

# ── 3. NATR parity ──────────────────────────────────────────────────────────
for trial in range(20):
    n = int(rng.integers(80, 300))
    high, low, close, vol = random_bars(rng, n)
    ours = natr_series(high, low, close, 14)[-1]
    prod = compute_natr(as_klines(high, low, close, vol), 14)
    check(
        f"natr parity trial={trial}",
        abs(ours - prod) < 1e-9,
        f"ours={ours} prod={prod}",
    )

# ── 4. DMI/ADX sanity ───────────────────────────────────────────────────────
n = 200
up_close = np.linspace(100.0, 130.0, n)
up_high = up_close + 0.2
up_low = up_close - 0.2
pdi, ndi, adx = dmi_adx(up_high, up_low, up_close, 14)
check("dmi warmup NaN", np.isnan(pdi[5]) and np.isnan(adx[10]))
check("dmi uptrend pdi>ndi", float(pdi[-1]) > float(ndi[-1]),
      f"pdi={pdi[-1]:.2f} ndi={ndi[-1]:.2f}")
check("adx finite in uptrend", np.isfinite(adx[-1]) and adx[-1] > 0,
      f"adx={adx[-1]}")
check("di bounds", np.nanmin(pdi) >= 0 and np.nanmax(pdi) <= 100
      and np.nanmin(ndi) >= 0 and np.nanmax(ndi) <= 100)
check("adx bounds", np.nanmin(adx) >= 0 and np.nanmax(adx) <= 100)

flat = np.full(n, 100.0)
fpdi, fndi, fadx = dmi_adx(flat, flat, flat, 14)
check("flat market adx ~ 0", abs(float(fadx[-1])) < 1e-9, f"adx={fadx[-1]}")
check("flat market di 0", abs(float(fpdi[-1])) < 1e-9 and abs(float(fndi[-1])) < 1e-9)

down_close = np.linspace(130.0, 100.0, n)
dpdi, dndi, dadx = dmi_adx(down_close + 0.2, down_close - 0.2, down_close, 14)
check("dmi downtrend ndi>pdi", float(dndi[-1]) > float(dpdi[-1]),
      f"pdi={dpdi[-1]:.2f} ndi={dndi[-1]:.2f}")

# ── 5. Edge cases ───────────────────────────────────────────────────────────
eh, el = uhlo_states(np.array([]), np.array([]), 15)
check("uhlo empty", eh.size == 0 and el.size == 0)
sh, sl = uhlo_states(np.array([1.0, 2.0]), np.array([0.5, 1.5]), 15)
check("uhlo short series", sh.size == 2 and np.isfinite(sh).all())
p, q, a = dmi_adx(np.array([1.0]), np.array([1.0]), np.array([1.0]), 14)
check("dmi short series", np.isnan(p).all() and np.isnan(a).all())
nt = natr_series(np.array([1.0]), np.array([1.0]), np.array([1.0]), 14)
check("natr short series", np.isnan(nt).all())

if FAILS:
    print(f"FAILED: {FAILS}")
    sys.exit(1)
print("SCALP_INDICATORS OK")
