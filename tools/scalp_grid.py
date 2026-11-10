#!/usr/bin/env python3
"""TP/SL/hold grid for the 1m scalp line (UHLO signal + DMI/ADX confirm).

Signals are built once per symbol (same code as ``scalp_backtest.py``), then the
same candidates are re-played through every exit configuration. Entry rules do
not depend on the exit, so this is exact — not an approximation:

* cooldown and "no overlapping trades" are re-evaluated per exit config, since
  they depend on when the previous trade closed;
* fees are linear, so trades are simulated gross once and every fee level is
  ``gross_mean - fee``.

Usage
-----
    python3 tools/scalp_grid.py
    python3 tools/scalp_grid.py --limit 10 --fee 0.11 --json logs/x.json
"""
from __future__ import annotations

import argparse
import itertools
import json
import sys
from collections import Counter
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.scalp_backtest import (  # noqa: E402
    _load_1m,
    _load_htf,
    _set_engine_params,
)
from tools.scalp_strategy import (  # noqa: E402
    BAR_MS,
    TFSeries,
    load_config,
    signal_candidates,
    simulate_trade,
)

DEFAULT_TP = (1.0, 1.1, 1.3, 1.5, 2.0, 2.5)
DEFAULT_SL = (0.8, 1.0, 1.3, 1.6, 2.0)
DEFAULT_HOLD = (7, 15, 30, 60)


def _summarize(ts, net, reasons, sides, span_days: float) -> dict:
    net = np.asarray(net, dtype=float)
    n = net.size
    if n == 0:
        return {"n": 0}
    wins = net > 0
    gp = float(net[net > 0].sum())
    gl = float(-net[net < 0].sum())
    cnt = Counter(reasons)
    return {
        "n": n,
        "mean": float(net.mean()),
        "median": float(np.median(net)),
        "win": 100.0 * float(wins.mean()),
        "pf": gp / gl if gl > 0 else float("inf"),
        "tp": 100.0 * cnt.get("tp", 0) / n,
        "sl": 100.0 * cnt.get("sl", 0) / n,
        "to": 100.0 * cnt.get("timeout", 0) / n,
        "buy": int(np.sum(np.asarray(sides) > 0)),
        "sell": int(np.sum(np.asarray(sides) < 0)),
        "per_day": n / span_days if span_days > 0 else 0.0,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", default=str(ROOT / "data"))
    ap.add_argument("--config", default=str(ROOT / "config" / "scalp.yml"))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--tp", default=",".join(str(v) for v in DEFAULT_TP))
    ap.add_argument("--sl", default=",".join(str(v) for v in DEFAULT_SL))
    ap.add_argument("--hold", default=",".join(str(v) for v in DEFAULT_HOLD))
    ap.add_argument("--fee", type=float, default=0.11,
                    help="комиссия round-trip в процентах (для net-колонок)")
    ap.add_argument("--fee-alt", type=float, default=0.04,
                    help="альтернативная (мейкерская) комиссия в процентах")
    ap.add_argument("--fee-mid", type=float, default=0.07,
                    help="смешанная комиссия (мейкер-вход + тейкер-стоп) в процентах")
    ap.add_argument("--signal-param", action="append", default=[], metavar="K=V",
                    help="переопределить параметр движка сигнала (K=V)")
    ap.add_argument("--confirm-param", action="append", default=[], metavar="K=V",
                    help="переопределить параметр движка подтверждения (K=V)")
    ap.add_argument("--natr-min", type=float, default=None,
                    help="переопределить нижнюю границу NATR (0 = коридор выкл)")
    ap.add_argument("--natr-max", type=float, default=None,
                    help="переопределить верхнюю границу NATR")
    ap.add_argument("--oos-days", type=int, default=30)
    ap.add_argument("--top", type=int, default=12)
    ap.add_argument("--json", default="")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    tps = [float(v) for v in args.tp.split(",") if v.strip()]
    sls = [float(v) for v in args.sl.split(",") if v.strip()]
    holds = [int(v) for v in args.hold.split(",") if v.strip()]

    cfg_root = load_config(args.config)
    scalp = cfg_root["scalp"]
    if args.natr_min is not None:
        scalp["filters"]["natr_min"] = args.natr_min
    if args.natr_max is not None:
        scalp["filters"]["natr_max"] = args.natr_max
    cfg = {
        "signal": {**scalp["signal"], "engine": "uhlo"},
        "confirm": {**scalp["confirm"], "engine": "dmi"},
        "filters": scalp["filters"],
    }
    _set_engine_params(cfg["signal"], args.signal_param)
    _set_engine_params(cfg["confirm"], args.confirm_param)
    cooldown_bars = max(1, int(round(float(scalp["filters"]["cooldown_sec"]) / 60)))

    files = sorted(Path(args.data_dir).glob("*_1m.parquet"))
    if args.limit:
        files = files[: args.limit]
    if not files:
        print("нет данных: *_1m.parquet", file=sys.stderr)
        return 2

    grid = list(itertools.product(tps, sls, holds))
    # per config: list of (ts, net_gross, reason, side)
    buckets: dict[tuple, list[tuple]] = {g: [] for g in grid}
    print(
        f"symbols={len(files)} configs={len(grid)} "
        f"signal=uhlo@1m confirm=dmi@5m cooldown={cooldown_bars}bars "
        f"natr={scalp['filters']['natr_min']}-{scalp['filters']['natr_max']}",
        file=sys.stderr,
    )

    for k, path in enumerate(files, 1):
        sym = path.name.split("_1m")[0]
        try:
            df1m = _load_1m(path)
        except Exception as exc:  # noqa: BLE001
            print(f"{sym}: skip ({exc})", file=sys.stderr)
            continue
        if len(df1m) < 120:
            continue
        ser1 = TFSeries.from_df(df1m, BAR_MS["1m"])
        htf = _load_htf(sym, "5m", df1m, Path(args.data_dir))
        idx, sds, atrs, _ = signal_candidates(ser1, htf, cfg)
        if idx.size == 0:
            continue

        for tp, sl, hold in grid:
            exit_cfg = {"tp_atr": tp, "sl_atr": sl, "hold_bars": hold,
                        "fee_pct": 0.0, "stop_slip_pct": 0.0}
            last_sig, last_exit = -10**9, -1
            bucket = buckets[(tp, sl, hold)]
            for j in range(idx.size):
                i = int(idx[j])
                if i <= last_exit or i - last_sig < cooldown_bars:
                    continue
                tr = simulate_trade(ser1, i, int(sds[j]), float(atrs[j]), exit_cfg)
                if tr is None:
                    continue
                bucket.append((tr["ts"], tr["net_pct"], tr["reason"], tr["side"], sym))
                last_sig, last_exit = i, tr["exit_i"]

        if not args.quiet and k % 20 == 0:
            print(f"  {k}/{len(files)} {sym}", file=sys.stderr)

    all_ts = [row[0] for rows in buckets.values() for row in rows]
    span_days = (max(all_ts) - min(all_ts)) / 86_400_000.0 if all_ts else 0.0
    oos_cut = (max(all_ts) - args.oos_days * 86_400_000) if all_ts else 0

    rows = []
    for (tp, sl, hold), data in buckets.items():
        if not data:
            continue
        ts = [d[0] for d in data]
        net = [d[1] for d in data]
        reasons = [d[2] for d in data]
        sides = [d[3] for d in data]
        st = _summarize(ts, net, reasons, sides, span_days)
        oos = [d for d in data if d[0] >= oos_cut]
        ost = _summarize([o[0] for o in oos], [o[1] for o in oos],
                         [o[2] for o in oos], [o[3] for o in oos], args.oos_days)
        by_sym: dict[str, list[float]] = {}
        for d in data:
            by_sym.setdefault(d[4], []).append(d[1])
        sym_means = np.array([float(np.mean(v)) for v in by_sym.values()])
        sym_sums = np.array([float(np.sum(v)) for v in by_sym.values()])
        tot = float(sym_sums.sum())
        top5 = float(np.sort(sym_sums)[-5:].sum()) / tot * 100.0 if tot > 0 else float("nan")
        rec = {
            "tp_atr": tp, "sl_atr": sl, "hold_bars": hold,
            **{kk: st[kk] for kk in ("n", "mean", "median", "win", "pf",
                                     "tp", "sl", "to", "buy", "sell", "per_day")},
            "net_fee": st["mean"] - args.fee,
            "net_fee_alt": st["mean"] - args.fee_alt,
            "net_fee_mid": st["mean"] - args.fee_mid,
            "sym_pos_pct": 100.0 * float(np.mean(sym_means > 0)) if sym_means.size else 0.0,
            "sym_median": float(np.median(sym_means)) if sym_means.size else 0.0,
            "sym_n": int(sym_means.size),
            "pnl_share_top5": top5,
            "break_even_fee": st["mean"] if st["mean"] > 0 else 0.0,
            "oos": {
                "n": ost.get("n", 0),
                "mean": ost.get("mean", 0.0),
                "win": ost.get("win", 0.0),
                "pf": ost.get("pf", float("nan")),
                "net_fee": ost.get("mean", 0.0) - args.fee,
                "net_fee_alt": ost.get("mean", 0.0) - args.fee_alt,
                "net_fee_mid": ost.get("mean", 0.0) - args.fee_mid,
            },
        }
        rows.append(rec)

    def _pf(p: float) -> str:
        return "inf" if not np.isfinite(p) else f"{p:.2f}"

    def _show(title: str, key, n: int, fee_key: str = "net_fee") -> None:
        print(f"\n{title}")
        head = (f"{'tp/sl/hold':<14}{'n':>7}{'/day':>6}{'gross%':>8}{'med%':>7}"
                f"{'win%':>6}{'PF':>6}{'TP%':>5}{'SL%':>5}{'TO%':>5}"
                f"{'net%':>7}{'OOSn':>6}{'OOSgross%':>10}{'OOSnet%':>8}"
                f"{'sym+%':>7}{'symMed%':>8}")
        print(head)
        print("-" * len(head))
        for r in sorted(rows, key=key, reverse=True)[:n]:
            o = r["oos"]
            print(
                f"{r['tp_atr']}/{r['sl_atr']}/{r['hold_bars']:<7}"
                f"{r['n']:>7}{r['per_day']:>6.1f}{r['mean']:>8.3f}"
                f"{r['median']:>7.2f}{r['win']:>6.1f}{_pf(r['pf']):>6}"
                f"{r['tp']:>5.0f}{r['sl']:>5.0f}{r['to']:>5.0f}"
                f"{r[fee_key]:>7.3f}{o['n']:>6}{o['mean']:>10.3f}"
                f"{o[fee_key]:>8.3f}{r['sym_pos_pct']:>7.1f}{r['sym_median']:>8.3f}"
            )

    print(f"\nfee={args.fee}% (top по net) | alt fee={args.fee_alt}% | OOS={args.oos_days}d")
    _show(f"TOP по net @ {args.fee}%", lambda r: r["net_fee"], args.top)
    _show(f"TOP по OOS net @ {args.fee}%", lambda r: r["oos"]["net_fee"], args.top)
    _show(f"TOP по net @ {args.fee_mid}% (мейкер-вход + тейкер-стоп)",
          lambda r: r["net_fee_mid"], args.top, "net_fee_mid")
    _show(f"TOP по net @ {args.fee_alt}% (мейкер)",
          lambda r: r["net_fee_alt"], args.top, "net_fee_alt")

    positive = [r for r in rows if r["mean"] > 0]
    print(f"\nконфигов всего {len(rows)}, gross>0: {len(positive)}, "
          f"gross>fee({args.fee}%): {sum(1 for r in rows if r['net_fee'] > 0)}, "
          f"gross>fee_mid({args.fee_mid}%): {sum(1 for r in rows if r['net_fee_mid'] > 0)}, "
          f"gross>fee_alt({args.fee_alt}%): {sum(1 for r in rows if r['net_fee_alt'] > 0)}")

    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({
            "symbols": len(files),
            "signal": "uhlo@1m", "confirm": "dmi@5m",
            "filters": scalp["filters"],
            "confirm_dmi": cfg["confirm"]["dmi"],
            "signal_uhlo": cfg["signal"]["uhlo"],
            "fees": {"taker": args.fee, "maker": args.fee_alt,
                     "mixed": args.fee_mid},
            "oos_days": args.oos_days,
            "span_days": span_days,
            "configs": sorted(rows, key=lambda r: r["net_fee"], reverse=True),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
