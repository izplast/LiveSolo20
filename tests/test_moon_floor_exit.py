"""ATR floor на стопе в moon scalp shadow (research only).

Проверяем ровно три вещи:
  * exit_dists: TP/SL в % цены, с полом и без, все три режима;
  * resolve_trade берёт дистанции, записанные в сделку (а не пересчитывает
    из текущих флагов процесса) — иначе рестарт с другими флагами испортил бы
    открытые сделки;
  * обратная совместимость: сделка без sl_pct/tp_pct считается по множителям.

Запуск:  python3 tests/test_moon_floor_exit.py   (код 0 = ок)
"""
import sys
from argparse import Namespace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import moon_scalp_live as m  # noqa: E402

FAILS = []


def check(name, cond, got=None):
    if cond:
        print(f"ok   {name}")
    else:
        print(f"FAIL {name} got={got}")
        FAILS.append(name)


def args(tp=2.0, sl=1.0, floor=0.0, mode="sl", fee=0.11):
    return Namespace(tp=tp, sl=sl, sl_floor=floor, floor_mode=mode, fee=fee)


# 1) без пола — точно как раньше
tp_d, sl_d = m.exit_dists(0.30, args())
check("no floor: tp=2*atr", abs(tp_d - 0.60) < 1e-12, tp_d)
check("no floor: sl=1*atr", abs(sl_d - 0.30) < 1e-12, sl_d)

# 2) mode=sl: TP не трогаем, стоп поднимаем до пола
tp_d, sl_d = m.exit_dists(0.30, args(floor=0.55))
check("floor sl: tp stays 2*atr", abs(tp_d - 0.60) < 1e-12, tp_d)
check("floor sl: sl = floor", abs(sl_d - 0.55) < 1e-12, sl_d)

# 3) пол ниже ATR — ничего не меняется
tp_d, sl_d = m.exit_dists(0.90, args(floor=0.55))
check("floor below atr: sl=1*atr", abs(sl_d - 0.90) < 1e-12, sl_d)

# 4) mode=both: пол масштабирует обе ноги
tp_d, sl_d = m.exit_dists(0.30, args(floor=0.55, mode="both"))
check("floor both: k=floor -> tp=", abs(tp_d - 1.10) < 1e-12, tp_d)
check("floor both: k=floor -> sl=", abs(sl_d - 0.55) < 1e-12, sl_d)

# 5) mode=skip: ниже пола сделки нет
check("skip: atr<floor -> None", m.exit_dists(0.30, args(floor=0.55, mode="skip")) is None)
tp_d, sl_d = m.exit_dists(0.80, args(floor=0.55, mode="skip"))
check("skip: atr>floor -> normal", abs(tp_d - 1.60) < 1e-12 and abs(sl_d - 0.80) < 1e-12, (tp_d, sl_d))

# 6) resolve_trade использует дистанции, записанные в сделку
BAR = m.BAR_MS
entry_ts = 1_700_000_000_000
trade = {
    "symbol": "XUSDT",
    "entry_ts": entry_ts,
    "entry": 1.0,
    "atr_pct": 0.30,
    "tp_pct": 0.60,   # exit_dists(floor=0.55, mode=sl)
    "sl_pct": 0.55,
    "fee_pct": 0.11,
}
rows = [[entry_ts + i * BAR, 1.0, 1.0, 1.0, 1.0, 0.0] for i in range(12)]
rows[0][3] = 0.994           # low пробивает 0.9945 -> SL по 0.55%
res = m.resolve_trade(trade, rows, tp=2.0, sl=1.0)
check("resolve: sl hit at stored sl_pct", res and res["reason"] == "sl", res)
if res:
    check("resolve: net = -(0.55+0.11)", abs(res["net_pct"] + 0.66) < 1e-9, res["net_pct"])
    check("resolve: exit_price = entry*(1-0.55%)", abs(res["exit_price"] - 0.9945) < 1e-12,
          res["exit_price"])

# 7) обратная совместимость: старая сделка без sl_pct/tp_pct
legacy = {"symbol": "XUSDT", "entry_ts": entry_ts, "entry": 1.0, "atr_pct": 0.50,
          "fee_pct": 0.11}
rows2 = [[entry_ts + i * BAR, 1.0, 1.0, 1.0, 1.0, 0.0] for i in range(12)]
rows2[0][2] = 1.011  # high > 1.01 -> TP 10 центов?
# tp = 2*0.5% = 1.0% -> 1.01
res = m.resolve_trade(legacy, rows2, tp=2.0, sl=1.0)
check("legacy: tp from multipliers", res and res["reason"] == "tp", res)
if res:
    check("legacy: net = 1.0-0.11", abs(res["net_pct"] - 0.89) < 1e-9, res["net_pct"])

# 8) стоп приоритетнее TP в одном баре
rows3 = [[entry_ts + i * BAR, 1.0, 1.0, 1.0, 1.0, 0.0] for i in range(12)]
rows3[0][2] = 1.02   # high пробивает TP 1.01
rows3[0][3] = 0.99   # low пробивает SL 0.995
res = m.resolve_trade(legacy, rows3, tp=2.0, sl=1.0)
check("same bar: stop wins", res and res["reason"] == "sl", res)

print()
if FAILS:
    print(f"FAILED: {len(FAILS)} -> {FAILS}")
    raise SystemExit(1)
print("all moon floor checks passed")
