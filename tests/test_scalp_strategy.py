#!/usr/bin/env python3
"""Rule checks for tools/scalp_strategy.py (engine → side mapping).

Focus: the DMI spread gate — Buy requires ``+DI - -DI > di_spread_min``, Sell is
the mirror ``-DI - +DI > di_spread_min`` (strict: exactly the threshold is not
enough). ADX gate must still apply.

The stub exposes only what ``sides()`` touches (``__len__`` + ``dmi()``), so the
test does not need real price data.

Run:  python3 tests/test_scalp_strategy.py   (exit 0 = ok, else FAILED: N)
"""
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.scalp_strategy import load_config, sides  # noqa: E402

FAILS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAILS
    if not cond:
        FAILS += 1
        print(f"FAIL {name} {detail}")


class Stub:
    """Minimal TFSeries stand-in for engine tests."""

    def __init__(self, pdi, ndi, adx):
        self._d = (
            np.asarray(pdi, dtype=float),
            np.asarray(ndi, dtype=float),
            np.asarray(adx, dtype=float),
        )

    def __len__(self) -> int:
        return int(self._d[2].size)

    def dmi(self, period: int = 14):
        return self._d


def cfg(spread: float, adx_min: float = 20.0) -> dict:
    return {
        "engine": "dmi",
        "dmi": {"period": 14, "adx_min": adx_min, "di_spread_min": spread},
    }


# ── spread gate ─────────────────────────────────────────────────────────────
# bar0: pdi<ndi, spread 30  → below threshold
# bar1: pdi>ndi, spread 40  → Buy
# bar2: pdi>ndi, spread 50  → Buy
# bar3: pdi>ndi, spread 50  but ADX 10 < 20 → no signal
stub = Stub([10, 50, 60, 70], [40, 10, 10, 20], [30, 30, 30, 10])
got = sides(stub, cfg(35)).tolist()
check("spread35 sides", got == [0, 1, 1, 0], f"got={got}")

got0 = sides(stub, cfg(0)).tolist()
check("spread0 keeps mirror sell", got0 == [-1, 1, 1, 0], f"got={got0}")

# mirror: strong downside spread
mirror = Stub([40, 10, 10], [10, 50, 60], [30, 30, 30])
gotm = sides(mirror, cfg(35)).tolist()
check("spread35 mirror sells", gotm == [0, -1, -1], f"got={gotm}")

# threshold is strict: spread exactly 35 is not enough, 35.1 is
edge = Stub([45, 45.1], [10, 10], [30, 30])
check("spread35 strict", sides(edge, cfg(35)).tolist() == [0, 1])
# prod gate: 5m spread must exceed 30, mirror for sells
edge30 = Stub([40, 40.5, 10, 10], [10, 10, 40, 40.5], [30, 30, 30, 30])
check("spread30 strict buy", sides(edge30, cfg(30)).tolist() == [0, 1, 0, -1])
check("spread30 symmetric",
      sides(edge30, cfg(30)).tolist() == sides(edge30, cfg(30.0)).tolist())

# adx gate independent of spread
low_adx = Stub([90], [0], [5])
check("adx gate still applies", sides(low_adx, cfg(35)).tolist() == [0])

# ── config wiring ──────────────────────────────────────────────────────────
cfg_root = load_config(ROOT / "config" / "scalp.yml")
check(
    "config signal engine = uhlo",
    str(cfg_root["scalp"]["signal"]["engine"]) == "uhlo",
)
check(
    "config confirm spread=30",
    float(cfg_root["scalp"]["confirm"]["dmi"]["di_spread_min"]) == 30.0,
)
check(
    "config signal spread inert (0)",
    float(cfg_root["scalp"]["signal"]["dmi"]["di_spread_min"]) == 0.0,
)
check(
    "config adx 25 on both TFs",
    float(cfg_root["scalp"]["signal"]["dmi"]["adx_min"]) == 25.0
    and float(cfg_root["scalp"]["confirm"]["dmi"]["adx_min"]) == 25.0,
)
check(
    "config period 7 only on confirm",
    int(cfg_root["scalp"]["confirm"]["dmi"]["period"]) == 7
    and int(cfg_root["scalp"]["signal"]["dmi"]["period"]) == 14,
)

# UHLO engine must ignore the DMI-only parameter.
uhlo_cfg = {
    "engine": "uhlo",
    "uhlo": {"length": 3, "fast_min": 80, "fast_max": 20,
             "corner_guard": False, "extreme_guard": False},
    "dmi": {"di_spread_min": 40},
}


class UHLOStub(Stub):
    def uhlo(self, length: int):
        return np.array([90.0, 10.0]), np.array([10.0, 90.0])


check("uhlo ignores spread",
      sides(UHLOStub([1, 1], [1, 1], [1, 1]), uhlo_cfg).tolist() == [1, -1])

if FAILS:
    print(f"FAILED: {FAILS}")
    sys.exit(1)
print("SCALP_STRATEGY OK")
