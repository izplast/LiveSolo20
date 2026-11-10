#!/usr/bin/env python3
"""Сравнение всех скринеров проекта на одной истории.

Одна и та же 1m-история прогоняется через правила каждого скринера, затем
одинаковые выходы, чтобы сравнивать именно качество входа, а не TP/SL:

* ``prod_midcap``     — текущий живой ``live_screener_midcap.py``:
  UHLO(15) 1m + UHLO(20) 15m, corner+extreme guard (extreme = 2 предыдущих
  бара), NATR 0.9–1.5, volume_ratio >= 1.5, cooldown 300s;
* ``prod_novol``      — то же без объёмного фильтра (вклад vol_mult);
* ``ref_screener``    — ``specs/.../reference/screener.py``: UHLO(15) на обоих
  ТФ, NATR 0.9–2.5, без объёмного гейта;
* ``research_*``      — линия ``config/scalp.yml``: UHLO(15) 1m и матрица
  подтверждений (uhlo20 15m, dmi 5m/15m), спред DI > 30, NATR 0.9–1.5;
* ``research_uhlo_only`` — контроль: UHLO 1m без подтверждения.

Все варианты входят на следующем баре и режутся одинаково (cooldown +
неперекрывающиеся сделки), поэтому «сделок/день» — честная мера частоты.

Запуск:
    python3 tools/screener_compare.py
    python3 tools/screener_compare.py --limit 20 --json logs/screener_compare.json
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.scalp_backtest import _load_1m, _load_htf  # noqa: E402
from tools.scalp_strategy import (  # noqa: E402
    BAR_MS,
    TFSeries,
    confirm_sides,
    load_config,
    sides,
    simulate_trade,
)

EXITS = {
    "scalp 1.1/1.0/7": {"tp_atr": 1.1, "sl_atr": 1.0, "hold_bars": 7,
                        "fee_pct": 0.0, "stop_slip_pct": 0.0},
    "swing 2.0/2.0/60": {"tp_atr": 2.0, "sl_atr": 2.0, "hold_bars": 60,
                         "fee_pct": 0.0, "stop_slip_pct": 0.0},
}

U15 = {"length": 15, "fast_min": 80.0, "fast_max": 20.0,
       "corner_guard": True, "extreme_guard": True,
       "slow_length": 0, "slow_min": 80.0, "slow_max": 20.0}
U15_LOOSE = {**U15, "corner_guard": False, "extreme_guard": False}
U20_LOOSE = {**U15_LOOSE, "length": 20}
DMI1M = {"period": 14, "adx_min": 25.0, "di_spread_min": 0.0,
         "adx_rising_lookback": 0, "di_cross_lookback": 0}
DMI5M = {"period": 7, "adx_min": 25.0, "di_spread_min": 30.0,
         "adx_rising_lookback": 0, "di_cross_lookback": 0}
DMI15M = {"period": 14, "adx_min": 25.0, "di_spread_min": 30.0,
          "adx_rising_lookback": 0, "di_cross_lookback": 0}


def _v(name, signal, confirm, tf, natr, vol_mult=0.0, cooldown=300,
       corner_prev=1, long_lows=100.0, short_highs=100.0, note=""):
    return {
        "name": name,
        "signal": signal,
        "confirm": confirm,
        "tf": tf,
        "natr": natr,
        "vol_mult": vol_mult,
        "cooldown": cooldown,
        "corner_prev": corner_prev,
        "long_lows": long_lows,
        "short_highs": short_highs,
        "note": note,
    }


VARIANTS = [
    _v("prod_midcap", {"engine": "uhlo", "uhlo": U15},
       {"engine": "uhlo", "uhlo": U20_LOOSE}, "15m", (0.9, 1.5),
       vol_mult=1.5, corner_prev=2, note="живой live_screener_midcap.py"),
    _v("prod_novol", {"engine": "uhlo", "uhlo": U15},
       {"engine": "uhlo", "uhlo": U20_LOOSE}, "15m", (0.9, 1.5),
       vol_mult=0.0, corner_prev=2, note="живой без volume_ratio>=1.5"),
    _v("ref_screener", {"engine": "uhlo", "uhlo": U15},
       {"engine": "uhlo", "uhlo": U15_LOOSE}, "15m", (0.9, 2.5),
       vol_mult=0.0, corner_prev=1, note="specs reference/screener.py"),
    _v("research_uhlo_uhlo15", {"engine": "uhlo", "uhlo": U15},
       {"engine": "uhlo", "uhlo": U20_LOOSE}, "15m", (0.9, 1.5),
       note="scalp.yml: UHLO1m + UHLO15m"),
    _v("research_uhlo_dmi5", {"engine": "uhlo", "uhlo": U15},
       {"engine": "dmi", "dmi": DMI5M}, "5m", (0.9, 1.5),
       note="scalp.yml: UHLO1m + DMI5m (спред >30)"),
    _v("research_uhlo_dmi15", {"engine": "uhlo", "uhlo": U15},
       {"engine": "dmi", "dmi": DMI15M}, "15m", (0.9, 1.5),
       note="UHLO1m + DMI15m"),
    _v("research_dmi_dmi5", {"engine": "dmi", "dmi": DMI1M},
       {"engine": "dmi", "dmi": DMI5M}, "5m", (0.9, 1.5),
       note="DMI1m + DMI5m"),
    _v("research_dmi_dmi15", {"engine": "dmi", "dmi": DMI1M},
       {"engine": "dmi", "dmi": DMI15M}, "15m", (0.9, 1.5),
       note="DMI1m + DMI15m"),
    _v("research_dmi_uhlo5", {"engine": "dmi", "dmi": DMI1M},
       {"engine": "uhlo", "uhlo": U20_LOOSE}, "5m", (0.9, 1.5),
       note="DMI1m + UHLO5m"),
    _v("research_uhlo_only", {"engine": "uhlo", "uhlo": U15},
       None, "15m", (0.9, 1.5), note="контроль: UHLO1m без подтверждения"),
]


def _summarize(rows: list[tuple], span_days: float) -> dict:
    if not rows:
        return {"n": 0}
    net = np.array([r[1] for r in rows], dtype=float)
    reasons = Counter(r[2] for r in rows)
    sides_arr = np.array([r[3] for r in rows])
    n = int(net.size)
    gp = float(net[net > 0].sum())
    gl = float(-net[net < 0].sum())
    return {
        "n": n,
        "per_day": n / span_days if span_days > 0 else 0.0,
        "mean": float(net.mean()),
        "median": float(np.median(net)),
        "win": 100.0 * float((net > 0).mean()),
        "pf": gp / gl if gl > 0 else float("inf"),
        "tp": 100.0 * reasons.get("tp", 0) / n,
        "sl": 100.0 * reasons.get("sl", 0) / n,
        "to": 100.0 * reasons.get("timeout", 0) / n,
        "buy": int((sides_arr > 0).sum()),
        "sell": int((sides_arr < 0).sum()),
    }


def _candidates(ser1, htf, variant: dict) -> tuple[np.ndarray, np.ndarray]:
    """Индексы 1m-баров, где все правила варианта выполнены (+ массив сторон)."""
    sig = sides(ser1, variant["signal"])
    ok = sig != 0
    if variant["confirm"] is not None:
        ok &= sig == confirm_sides(ser1, htf, variant["confirm"])

    lo, hi = variant["natr"]
    atr = ser1.natr(14)
    ok &= np.isfinite(atr) & (atr >= lo) & (atr <= hi)

    if variant["vol_mult"] > 0:
        vr = ser1.vol_ratio(20)
        ok &= np.isfinite(vr) & (vr >= variant["vol_mult"])

    uhlo_params = (variant["signal"] or {}).get("uhlo")
    if uhlo_params and variant["corner_prev"] > 1:
        highs, lows = ser1.uhlo(int(uhlo_params["length"]))
        corner = ((highs <= 1e-9) & (lows >= 100.0 - 1e-9)) | (
            (lows <= 1e-9) & (highs >= 100.0 - 1e-9))
        prev = np.zeros(ok.size, dtype=bool)
        for k in range(1, variant["corner_prev"] + 1):
            shifted = np.zeros(ok.size, dtype=bool)
            shifted[k:] = corner[:-k]
            prev |= shifted
        ok &= ~prev

    if uhlo_params:
        highs, lows = ser1.uhlo(int(uhlo_params["length"]))
        # long_lows_min / short_highs_max: 100 = выключено (как в конфигах).
        if variant["long_lows"] < 100.0:
            ok &= ~((sig > 0) & (lows > variant["long_lows"]))
        if variant["short_highs"] < 100.0:
            ok &= ~((sig < 0) & (highs > variant["short_highs"]))

    return np.flatnonzero(ok), sig


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", default=str(ROOT / "data"))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--fee", type=float, default=0.11,
                    help="тейкерская комиссия round-trip, %%")
    ap.add_argument("--odd", type=float, default=0.04,
                    help="мейкерская комиссия round-trip, %%")
    ap.add_argument("--oos-days", type=int, default=30)
    ap.add_argument("--json", default="")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    files = sorted(Path(args.data_dir).glob("*_1m.parquet"))
    if args.limit:
        files = files[: args.limit]
    if not files:
        print("нет данных: *_1m.parquet", file=sys.stderr)
        return 2

    # выходы: (вариант, имя выхода) -> [(ts, net, reason, side)]
    trades: dict[tuple[str, str], list[tuple]] = {
        (v["name"], ex): [] for v in VARIANTS for ex in EXITS
    }
    print(f"символов {len(files)}, вариантов {len(VARIANTS)}, выходов {len(EXITS)}",
          file=sys.stderr)

    for k, path in enumerate(files, 1):
        sym = path.name.split("_1m")[0]
        try:
            df1m = _load_1m(path)
        except Exception as exc:  # noqa: BLE001
            print(f"{sym}: skip ({exc})", file=sys.stderr)
            continue
        if len(df1m) < 200:
            continue
        ser1 = TFSeries.from_df(df1m, BAR_MS["1m"])
        htf = {tf: _load_htf(sym, tf, df1m, Path(args.data_dir))
               for tf in ("5m", "15m")}

        for variant in VARIANTS:
            idx, sig = _candidates(ser1, htf[variant["tf"]], variant)
            if idx.size == 0:
                continue
            cooldown = max(1, int(round(variant["cooldown"] / 60)))
            for exit_name, exit_cfg in EXITS.items():
                last_sig, last_exit = -10**9, -1
                bucket = trades[(variant["name"], exit_name)]
                for i in idx:
                    i = int(i)
                    if i <= last_exit or i - last_sig < cooldown:
                        continue
                    atr = ser1.natr(14)[i]
                    if not np.isfinite(atr) or atr <= 0:
                        continue
                    side = 1 if sig[i] > 0 else -1
                    tr = simulate_trade(ser1, i, side, float(atr), exit_cfg)
                    if tr is None:
                        continue
                    bucket.append((tr["ts"], tr["net_pct"], tr["reason"], side))
                    last_sig, last_exit = i, tr["exit_i"]

        if not args.quiet and k % 20 == 0:
            print(f"  {k}/{len(files)} {sym}", file=sys.stderr)

    all_ts = [r[0] for bucket in trades.values() for r in bucket]
    if not all_ts:
        print("сделок нет", file=sys.stderr)
        return 1
    span_days = (max(all_ts) - min(all_ts)) / 86_400_000.0
    oos_cut = max(all_ts) - args.oos_days * 86_400_000

    report: dict[str, dict] = {}
    for exit_name in EXITS:
        rows = []
        for variant in VARIANTS:
            data = trades[(variant["name"], exit_name)]
            st = _summarize(data, span_days)
            if not st["n"]:
                continue
            oos = [r for r in data if r[0] >= oos_cut]
            ost = _summarize(oos, args.oos_days)
            rows.append({
                "name": variant["name"],
                "note": variant["note"],
                **st,
                "net": st["mean"] - args.fee,
                "net_odd": st["mean"] - args.odd,
                "oos_n": ost.get("n", 0),
                "oos_mean": ost.get("mean", 0.0),
                "oos_net": ost.get("mean", 0.0) - args.fee,
            })
        rows.sort(key=lambda r: r["mean"], reverse=True)
        report[exit_name] = rows

        print(f"\n=== {exit_name} | gross (fee 0), net@{args.fee}% / @{args.odd}%")
        head = (f"{'скринер':<22}{'сдел/дн':>8}{'n':>7}{'gross%':>8}{'med%':>7}"
                f"{'win%':>6}{'PF':>6}{'TP%':>5}{'SL%':>5}{'TO%':>5}"
                f"{'net%':>7}{'netodd%':>8}{'OOS':>7}{'OOSnet':>8}")
        print(head)
        print("-" * len(head))
        for r in rows:
            pf = "inf" if not np.isfinite(r["pf"]) else f"{r['pf']:.2f}"
            print(f"{r['name']:<22}{r['per_day']:>8.1f}{r['n']:>7}{r['mean']:>8.3f}"
                  f"{r['median']:>7.2f}{r['win']:>6.1f}{pf:>6}{r['tp']:>5.0f}"
                  f"{r['sl']:>5.0f}{r['to']:>5.0f}{r['net']:>7.3f}"
                  f"{r['net_odd']:>8.3f}{r['oos_mean']:>+7.3f}{r['oos_net']:>8.3f}")

    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({
            "symbols": len(files),
            "span_days": span_days,
            "fees": {"taker": args.fee, "maker": args.odd},
            "oos_days": args.oos_days,
            "exits": EXITS,
            "variants": {v["name"]: {kk: v[kk] for kk in
                        ("note", "tf", "natr", "vol_mult", "cooldown")}
                         for v in VARIANTS},
            "results": report,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nJSON: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
