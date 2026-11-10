#!/usr/bin/env python3
"""Сетки вокруг живого скринера: (б) vol_mult × длины UHLO, (в) факторы enforce.

Режим ``vol-uhlo``: правила живого ``live_screener_midcap.py`` (UHLO 1m + UHLO
15m, corner + extreme-guard по двум барам, NATR 0.9–1.5, cooldown 300 s) при
разных ``vol_mult`` и длинах UHLO на 1m и 15m.

Режим ``factors``: те же правила плюс минутные факторы F6/F4/F7/F1 из
``tools/indicators.minute_factor_gates`` — два прогона на вариант: сейчас в
живом контуре это shadow (``keep``), и как жёсткое вето (``enforce``).

Выходы те же, что в ``screener_compare.py``, комиссии вычитаются отдельно.

Запуск:
    python3 tools/screener_sweep.py vol-uhlo --json logs/sweep_vol_uhlo.json
    python3 tools/screener_sweep.py factors  --json logs/sweep_factors.json
"""
from __future__ import annotations

import argparse
import itertools
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.indicators import minute_factor_gates  # noqa: E402
from tools.scalp_backtest import _load_1m, _load_htf  # noqa: E402
from tools.scalp_strategy import BAR_MS, TFSeries, simulate_trade  # noqa: E402
from tools.screener_compare import (  # noqa: E402
    DMI5M,
    EXITS,
    U15,
    U20_LOOSE,
    _candidates,
    _summarize,
    _v,
)

FACTOR_CFG = {"vwap_max_std": 1.5, "hv_corr_max": 0.6,
              "body_range_max": 0.7, "f1_enabled": True}


def _factor_ok(ser1, i: int, side: int, lookback: int = 20) -> bool:
    """Те же F6/F4/F7/F1, что в живом скринере, на окне из ``lookback`` баров."""
    lo = max(0, i - lookback + 1)
    candles = [[int(ser1.ts[j]), float(ser1.open[j]), float(ser1.high[j]),
                float(ser1.low[j]), float(ser1.close[j]), float(ser1.volume[j])]
               for j in range(lo, i + 1)]
    passed, _reason, _vals = minute_factor_gates(
        candles, "Buy" if side > 0 else "Sell", **FACTOR_CFG)
    return passed


def _prod_variant(vol_mult: float, u1: int, u15: int) -> dict:
    sig = {"engine": "uhlo", "uhlo": {**U15, "length": u1}}
    conf = {"engine": "uhlo", "uhlo": {**U20_LOOSE, "length": u15}}
    return _v(f"vol{vol_mult:g}_u{u1}/u{u15}", sig, conf, "15m", (0.9, 1.5),
              vol_mult=vol_mult, corner_prev=2)


FACTOR_VARIANTS = [
    _v("prod_midcap", {"engine": "uhlo", "uhlo": U15},
       {"engine": "uhlo", "uhlo": U20_LOOSE}, "15m", (0.9, 1.5),
       vol_mult=1.5, corner_prev=2),
    _v("ref_screener", {"engine": "uhlo", "uhlo": U15},
       {"engine": "uhlo", "uhlo": {**U20_LOOSE, "length": 15}}, "15m",
       (0.9, 2.5), vol_mult=0.0, corner_prev=1),
    _v("uhlo_uhlo15", {"engine": "uhlo", "uhlo": U15},
       {"engine": "uhlo", "uhlo": U20_LOOSE}, "15m", (0.9, 1.5)),
    _v("uhlo_dmi5", {"engine": "uhlo", "uhlo": U15},
       {"engine": "dmi", "dmi": DMI5M}, "5m", (0.9, 1.5)),
]


def _run_variant(ser1, idx, sig, variant, metro: dict,
                 factor_mode: str, exits: dict | None = None) -> dict[str, list]:
    """Прогон готовых кандидатов варианта; возвращает сделки по выходам."""
    exits = exits or EXITS
    out = {name: [] for name in exits}
    if idx.size == 0:
        return out
    cooldown = max(1, int(round(variant["cooldown"] / 60)))
    atr = ser1.natr(14)
    for exit_name, exit_cfg in exits.items():
        last_sig, last_exit = -10**9, -1
        for i in idx:
            i = int(i)
            if i <= last_exit or i - last_sig < cooldown:
                continue
            side = 1 if sig[i] > 0 else -1
            if factor_mode == "enforce" and not _factor_ok(ser1, i, side):
                metro["vetoed"] = metro.get("vetoed", 0) + 1
                continue
            a = float(atr[i])
            if not np.isfinite(a) or a <= 0:
                continue
            tr = simulate_trade(ser1, i, side, a, exit_cfg)
            if tr is None:
                continue
            out[exit_name].append((tr["ts"], tr["net_pct"], tr["reason"], side))
            last_sig, last_exit = i, tr["exit_i"]
    return out


def _load(args):
    files = sorted(Path(args.data_dir).glob("*_1m.parquet"))
    if args.limit:
        files = files[: args.limit]
    if not files:
        print("нет данных: *_1m.parquet", file=sys.stderr)
        raise SystemExit(2)
    return files


def _fmt_pf(pf: float) -> str:
    return "inf" if not np.isfinite(pf) else f"{pf:.2f}"


def _report(rows: list[dict], label: str, args, span_days: float) -> None:
    print(f"\n=== {label} | gross (fee 0), net@{args.fee}% / @{args.odd}%")
    head = (f"{'вариант':<26}{'сдел/дн':>8}{'n':>7}{'gross%':>8}{'win%':>6}"
            f"{'PF':>6}{'TP%':>5}{'SL%':>5}{'TO%':>5}{'net%':>7}"
            f"{'netodd%':>8}{'OOS':>7}{'OOSnet':>8}")
    print(head)
    print("-" * len(head))
    for r in rows:
        print(f"{r['name']:<26}{r['per_day']:>8.1f}{r['n']:>7}{r['mean']:>8.3f}"
              f"{r['win']:>6.1f}{_fmt_pf(r['pf']):>6}{r['tp']:>5.0f}"
              f"{r['sl']:>5.0f}{r['to']:>5.0f}{r['net']:>7.3f}"
              f"{r['net_odd']:>8.3f}{r['oos_mean']:>+7.3f}{r['oos_net']:>8.3f}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("mode", choices=("vol-uhlo", "factors", "full"))
    ap.add_argument("--data-dir", default=str(ROOT / "data"))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--vol", default="1.0,1.5,2.0")
    ap.add_argument("--u1", default="10,15,20")
    ap.add_argument("--u15", default="15,20,30")
    ap.add_argument("--natr", default="0.9-1.5,0.9-2.5,1.2-2.5,1.5-3.0,0-100",
                    help="коридоры NATR через запятую (min-max)")
    ap.add_argument("--tpsl", default="1.1/1.0/7,1.5/1.5/30,2.0/2.0/60,2.5/2.5/60",
                    help="выходы tp_atr/sl_atr/hold_bars через запятую")
    ap.add_argument("--fee", type=float, default=0.11)
    ap.add_argument("--odd", type=float, default=0.04)
    ap.add_argument("--oos-days", type=int, default=30)
    ap.add_argument("--json", default="")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    files = _load(args)

    if args.mode == "vol-uhlo":
        variants = [_prod_variant(float(v), int(a), int(b))
                    for v, a, b in itertools.product(
                        args.vol.split(","), args.u1.split(","), args.u15.split(","))]
        modes = ("keep",)
        exits_cfg = EXITS
    elif args.mode == "full":
        # Оси: коридор NATR x выход, движок — лучшая ячейка сетки (б).
        exits_cfg = {}
        for item in args.tpsl.split(","):
            tp, sl, hold = item.split("/")
            exits_cfg[item] = {"tp_atr": float(tp), "sl_atr": float(sl),
                               "hold_bars": int(hold), "fee_pct": 0.0,
                               "stop_slip_pct": 0.0}
        # Вариант = только коридор NATR; выходы — отдельная ось (exits_cfg).
        variants = [
            _v(f"natr{natr}",
               {"engine": "uhlo", "uhlo": {**U15, "length": 10}},
               {"engine": "uhlo", "uhlo": {**U20_LOOSE, "length": 30}},
               "15m", (float(natr.split("-")[0]), float(natr.split("-")[1])),
               vol_mult=2.0, corner_prev=2)
            for natr in args.natr.split(",")
        ]
        modes = ("keep",)
    else:
        variants = FACTOR_VARIANTS
        modes = ("keep", "enforce")
        exits_cfg = EXITS

    buckets = {(v["name"], m, ex): [] for v in variants
               for m in modes for ex in exits_cfg}
    vetoed = {m: 0 for m in modes}
    print(f"символов {len(files)}, вариантов {len(variants)}, режимов {modes}",
          file=sys.stderr)

    for k, path in enumerate(files, 1):
        sym = path.name.split("_1m")[0]
        try:
            df = _load_1m(path)
        except Exception as exc:  # noqa: BLE001
            print(f"{sym}: skip ({exc})", file=sys.stderr)
            continue
        if len(df) < 200:
            continue
        ser1 = TFSeries.from_df(df, BAR_MS["1m"])
        htf = {tf: _load_htf(sym, tf, df, Path(args.data_dir))
               for tf in ("5m", "15m")}
        for variant in variants:
            idx, sig = _candidates(ser1, htf[variant["tf"]], variant)
            for mode in modes:
                metro: dict = {}
                res = _run_variant(ser1, idx, sig, variant, metro, mode, exits_cfg)
                vetoed[mode] += metro.get("vetoed", 0)
                for ex, rows in res.items():
                    buckets[(variant["name"], mode, ex)].extend(rows)
        if not args.quiet and k % 20 == 0:
            print(f"  {k}/{len(files)} {sym}", file=sys.stderr)

    all_ts = [r[0] for b in buckets.values() for r in b]
    if not all_ts:
        print("сделок нет", file=sys.stderr)
        return 1
    span_days = (max(all_ts) - min(all_ts)) / 86_400_000.0
    oos_cut = max(all_ts) - args.oos_days * 86_400_000

    report: dict[str, list] = {}
    for ex in exits_cfg:
        rows = []
        for variant in variants:
            for mode in modes:
                data = buckets[(variant["name"], mode, ex)]
                st = _summarize(data, span_days)
                if not st["n"]:
                    continue
                oos = [r for r in data if r[0] >= oos_cut]
                ost = _summarize(oos, args.oos_days)
                name = variant["name"] if mode == "keep" else variant["name"] + "+F"
                rows.append({"name": name, "mode": mode, **st,
                             "net": st["mean"] - args.fee,
                             "net_odd": st["mean"] - args.odd,
                             "oos_n": ost.get("n", 0),
                             "oos_mean": ost.get("mean", 0.0),
                             "oos_net": ost.get("mean", 0.0) - args.fee})
        rows.sort(key=lambda r: r["mean"], reverse=True)
        report[ex] = rows
        _report(rows, ex, args, span_days)

    if args.mode == "factors":
        print(f"\nвето факторов: keep={vetoed['keep']} (не считалось), "
              f"enforce={vetoed['enforce']} кандидатов")

    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({
            "mode": args.mode,
            "symbols": len(files),
            "span_days": span_days,
            "fees": {"taker": args.fee, "maker": args.odd},
            "oos_days": args.oos_days,
            "factor_cfg": FACTOR_CFG,
            "exits": exits_cfg,
            "vetoed": vetoed,
            "results": report,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
