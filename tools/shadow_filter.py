"""Shadow-фильтр растяжения и силы DMI (только наблюдение).

Правило не блокирует вход: скринеры и бот пишут ``would_filter`` и детали
расчёта в журнал, чтобы на следующих сделках проверить гипотезу.

Условия (любое из двух):
  * цена ушла от EMA20 на 5m больше чем на ``ext_atr_max`` ATR(14);
  * DI spread на 5m в сторону сигнала больше ``di_spread_max``.

Порог DI намеренно высокий: это не подтверждение тренда, а поиск уже
перегретого движения, куда поздно входить.
"""
from __future__ import annotations

from typing import Any, Sequence

from tools.scalp_indicators import dmi_adx, natr_series

EXT_ATR_MAX = 3.5
DI_SPREAD_MAX = 50.0
EMA_PERIOD = 20
ATR_PERIOD = 14
DI_PERIOD = 7


def _ema_last(values: Sequence[float], period: int) -> float | None:
    """EMA по закрытым значениям; seed — SMA первых period значений."""
    if len(values) < period:
        return None
    k = 2.0 / (period + 1.0)
    ema = sum(float(x) for x in values[:period]) / period
    for x in values[period:]:
        ema = float(x) * k + ema * (1.0 - k)
    return ema


def evaluate_shadow_values(high: Sequence[float], low: Sequence[float],
                           close: Sequence[float], side: str, *,
                           ext_atr_max: float = EXT_ATR_MAX,
                           di_spread_max: float = DI_SPREAD_MAX,
                           ema_period: int = EMA_PERIOD,
                           atr_period: int = ATR_PERIOD,
                           di_period: int = DI_PERIOD) -> dict[str, Any]:
    """Посчитать shadow-флаг по массивам 5m-баров (без ордеров и блокировок).

    ``side`` — Buy/Sell; DI spread разворачивается в сторону сигнала.
    Если данных мало или индикаторы ещё не прогрелись, ``would_filter`` = None.
    """
    n = min(len(high), len(low), len(close))
    min_bars = max(ema_period + 1, atr_period + 2, di_period + 1)
    if n < min_bars:
        return {
            "would_filter": None,
            "shadow_filter": {
                "error": "insufficient_data",
                "bars": n,
                "min_bars": min_bars,
            },
        }

    h = [float(x) for x in high[-n:]]
    l = [float(x) for x in low[-n:]]
    c = [float(x) for x in close[-n:]]

    ema = _ema_last(c, ema_period)
    natr_arr = natr_series(h, l, c, atr_period)
    atr_pct = float(natr_arr[-1]) if natr_arr.size else float("nan")
    pdi, ndi, _adx = dmi_adx(h, l, c, di_period)
    pdi_last = float(pdi[-1]) if pdi.size else float("nan")
    ndi_last = float(ndi[-1]) if ndi.size else float("nan")

    ext_atr = None
    if ema and ema > 0 and atr_pct == atr_pct and atr_pct > 0:
        ext_atr = abs(c[-1] / ema - 1.0) * 100.0 / atr_pct

    di_spread = None
    if pdi_last == pdi_last and ndi_last == ndi_last:
        di_spread = (pdi_last - ndi_last) if side == "Buy" \
            else (ndi_last - pdi_last)

    reasons = []
    if ext_atr is not None and ext_atr > ext_atr_max:
        reasons.append("extension")
    if di_spread is not None and di_spread > di_spread_max:
        reasons.append("di_spread")

    metrics_present = ext_atr is not None or di_spread is not None
    return {
        "would_filter": bool(reasons) if metrics_present else None,
        "shadow_filter": {
            "reasons": reasons,
            "ext_atr": round(ext_atr, 4) if ext_atr is not None else None,
            "di_spread": round(di_spread, 4) if di_spread is not None else None,
            "ema": round(ema, 8) if ema is not None else None,
            "atr_pct": round(atr_pct, 4) if atr_pct == atr_pct else None,
            "thresholds": {
                "ext_atr": ext_atr_max,
                "di_spread": di_spread_max,
            },
            "bars": n,
        },
    }


def evaluate_shadow(bars: Sequence[Sequence[float]], side: str, **kwargs: Any) -> dict[str, Any]:
    """То же по списку баров Bybit: [ts, open, high, low, close, volume]."""
    if not bars:
        return {
            "would_filter": None,
            "shadow_filter": {"error": "no_bars", "bars": 0},
        }
    high = [float(r[2]) for r in bars]
    low = [float(r[3]) for r in bars]
    close = [float(r[4]) for r in bars]
    return evaluate_shadow_values(high, low, close, side, **kwargs)
