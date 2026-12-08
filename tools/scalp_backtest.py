#!/usr/bin/env python3
"""Offline backtest for the 1m scalp line (UHLO / DMI-ADX + HTF confirmation).

Reads ``data/<SYMBOL>_1m.parquet`` (+ ``_15m.parquet`` when present, otherwise
resamples), runs the full engine matrix, and prints one row per config:

    signal engine (uhlo|dmi) x confirm engine (uhlo|dmi) x confirm TF (5m|15m)

Rules come from ``tools/scalp_strategy.py`` — exactly the code the live shadow
runner will use, so history and live stay comparable.

Usage
-----
    python3 tools/scalp_backtest.py                      # all 8 combos, all data
    python3 tools/scalp_backtest.py --limit 10           # smoke test
    python3 tools/scalp_backtest.py --tf-confirm 15m --signal uhlo
    python3 tools/scalp_backtest.py --hold-bars 7 --json logs/scalp_bt.json
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.scalp_strategy import (  # noqa: E402
    BAR_MS,
    TFSeries,
    load_config,
    resample_ohlcv,
    signal_candidates,
    simulate_trade,
)

ENGINES = ("uhlo", "dmi")
CONFIRM_TFS = ("5m", "15m")


# ── stats ────────────────────────────────────────────────────────────────────


def _fmt_pf(pf: float) -> str:
    return "inf" if not np.isfinite(pf) else f"{pf:.2f}"


def summarize(trades: list[dict]) -> dict:
    if not trades:
        return {
            "n": 0, "per_day": 0.0, "mean": 0.0, "median": 0.0, "win": 0.0,
            "pf": float("nan"), "sum": 0.0, "tp": 0.0, "sl": 0.0, "to": 0.0,
            "buy": 0, "sell": 0, "span_days": 0.0,
        }
    net = np.array([float(t["net_pct"]) for t in trades], dtype=float)
    t0 = min(int(t["ts"]) for t in trades)
    t1 = max(int(t["exit_ts"]) for t in trades)
    span_days = max((t1 - t0) / 86_400_000.0, 1.0 / 1440.0)
    wins = net > 0
    gross_p = float(net[net > 0].sum())
    gross_l = float(-net[net < 0].sum())
    reasons = Counter(str(t["reason"]) for t in trades)
    n = len(trades)
    return {
        "n": n,
        "per_day": n / span_days,
        "mean": float(net.mean()),
        "median": float(np.median(net)),
        "win": 100.0 * float(wins.mean()),
        "pf": gross_p / gross_l if gross_l > 0 else float("inf"),
        "sum": float(net.sum()),
        "tp": 100.0 * reasons.get("tp", 0) / n,
        "sl": 100.0 * reasons.get("sl", 0) / n,
        "to": 100.0 * reasons.get("timeout", 0) / n,
        "buy": sum(1 for t in trades if t["side"] > 0),
        "sell": sum(1 for t in trades if t["side"] < 0),
        "span_days": span_days,
    }


def _eligible_indices(ser1, filters: dict) -> np.ndarray:
    """Bars that pass the entry filters, before any engine condition.

    Random baseline draws from this pool, so the control keeps the same ATR
    distribution as the real signals and the difference isolates the signal.
    """
    atr = ser1.natr(int(filters.get("natr_period", 14)))
    lo = max(
        float(filters.get("natr_min", 0.0)),
        float(filters.get("min_atr_pct", 0.0)),
    )
    hi = float(filters.get("natr_max", 100.0))
    return np.flatnonzero(np.isfinite(atr) & (atr >= lo) & (atr <= hi))


def _random_baseline(ser1, n_trades, side_seq, exit_cfg, rng, pool) -> dict:
    """Same count/sides, random timing from the filter-eligible pool."""
    if not n_trades or pool.size == 0:
        return {"n": 0, "mean": 0.0}
    hold = int(exit_cfg.get("hold_bars", 7))
    lo_i, hi_i = 40, len(ser1) - hold - 2
    pool = pool[(pool >= lo_i) & (pool <= hi_i)]
    if pool.size == 0:
        return {"n": 0, "mean": 0.0}
    picks = rng.choice(pool, size=n_trades, replace=True)
    nets = []
    for i, side in zip(picks, side_seq, strict=False):
        atr = ser1.natr(14)[i]
        if not np.isfinite(atr) or atr <= 0:
            continue
        tr = simulate_trade(ser1, int(i), int(side), float(atr), exit_cfg)
        if tr:
            nets.append(tr["net_pct"])
    return {"n": len(nets), "mean": float(np.mean(nets)) if nets else 0.0}


# ── data loading ─────────────────────────────────────────────────────────────


def _load_1m(path: Path) -> pd.DataFrame:
    df = pd.read_parquet(path)
    df = df.sort_values("ts").drop_duplicates(subset="ts", keep="last")
    return df.reset_index(drop=True)


def _load_htf(sym: str, tf: str, df1m: pd.DataFrame, data_dir: Path) -> TFSeries:
    tf_ms = BAR_MS[tf]
    if tf == "15m":
        path = data_dir / f"{sym}_15m.parquet"
        if path.exists():
            return TFSeries.from_df(_load_1m(path), tf_ms)
    rule = "5min" if tf == "5m" else "15min"
    return TFSeries.from_df(resample_ohlcv(df1m, rule), tf_ms)


# ── main ─────────────────────────────────────────────────────────────────────


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", default=str(ROOT / "data"))
    ap.add_argument("--config", default=str(ROOT / "config" / "scalp.yml"))
    ap.add_argument("--limit", type=int, default=0, help="first N symbols (0 = all)")
    ap.add_argument("--symbols", default="", help="comma-separated symbols")
    ap.add_argument("--signal", choices=("uhlo", "dmi", "both"), default="both")
    ap.add_argument("--confirm", choices=("uhlo", "dmi", "both"), default="both")
    ap.add_argument("--tf-confirm", choices=("5m", "15m", "both"), default="both")
    ap.add_argument("--tp-atr", type=float, default=None)
    ap.add_argument("--sl-atr", type=float, default=None)
    ap.add_argument("--hold-bars", type=int, default=None)
    ap.add_argument("--fee", type=float, default=None)
    ap.add_argument("--stop-slip", type=float, default=None)
    ap.add_argument("--cooldown-sec", type=int, default=None)
    ap.add_argument("--natr-min", type=float, default=None)
    ap.add_argument("--natr-max", type=float, default=None)
    ap.add_argument("--min-atr-pct", type=float, default=None)
    ap.add_argument("--vol-mult", type=float, default=None)
    ap.add_argument("--oos-days", type=int, default=30)
    ap.add_argument("--signal-param", action="append", default=[], metavar="K=V",
                    help="переопределить параметр движка сигнала (напр. adx_min=25)")
    ap.add_argument("--confirm-param", action="append", default=[], metavar="K=V",
                    help="переопределить параметр движка подтверждения")
    ap.add_argument("--random", action="store_true", help="add random-entry baseline")
    ap.add_argument("--json", default="")
    ap.add_argument("--quiet", action="store_true")
    return ap.parse_args(argv)


def build_combos(args) -> list[tuple[str, str, str]]:
    sigs = ENGINES if args.signal == "both" else (args.signal,)
    confs = ENGINES if args.confirm == "both" else (args.confirm,)
    tfs = CONFIRM_TFS if args.tf_confirm == "both" else (args.tf_confirm,)
    return [(s, c, t) for s in sigs for c in confs for t in tfs]


def _coerce(raw: str):
    low = raw.strip().lower()
    if low in ("true", "false"):
        return low == "true"
    for cast in (int, float):
        try:
            return cast(raw)
        except ValueError:
            pass
    return raw


def _set_engine_params(block: dict, items: list[str]) -> None:
    """Apply ``K=V`` overrides to whichever sub-engine already defines ``K``.

    Keeps one CLI form for both engines (``adx_min`` → dmi, ``length`` → uhlo),
    so ``--signal both`` sweeps stay honest.
    """
    for item in items:
        key, sep, raw = item.partition("=")
        if not sep:
            raise SystemExit(f"bad param {item!r}: expected K=V")
        value = _coerce(raw)
        placed = False
        for engine in ("uhlo", "dmi"):
            sub = block.get(engine)
            if isinstance(sub, dict) and key in sub:
                sub[key] = value
                placed = True
                break
        if not placed:
            raise SystemExit(f"unknown param {key!r} (not in uhlo/dmi blocks)")


def apply_overrides(cfg: dict, args) -> None:
    scalp = cfg["scalp"]
    exit_cfg = scalp["exit"]
    filters = scalp["filters"]
    for key, value in (
        ("tp_atr", args.tp_atr),
        ("sl_atr", args.sl_atr),
        ("hold_bars", args.hold_bars),
        ("fee_pct", args.fee),
        ("stop_slip_pct", args.stop_slip),
    ):
        if value is not None:
            exit_cfg[key] = value
    for key, value in (
        ("cooldown_sec", args.cooldown_sec),
        ("natr_min", args.natr_min),
        ("natr_max", args.natr_max),
        ("min_atr_pct", args.min_atr_pct),
        ("vol_mult", args.vol_mult),
    ):
        if value is not None:
            filters[key] = value
    _set_engine_params(scalp["signal"], args.signal_param)
    _set_engine_params(scalp["confirm"], args.confirm_param)


def main(argv=None) -> int:
    args = parse_args(argv)
    cfg_root = load_config(args.config)
    apply_overrides(cfg_root, args)

    data_dir = Path(args.data_dir)
    files = sorted(data_dir.glob("*_1m.parquet"))
    if args.symbols:
        wanted = {s.strip().upper() for s in args.symbols.split(",") if s.strip()}
        files = [f for f in files if f.name.split("_1m")[0].upper() in wanted]
    if args.limit:
        files = files[: args.limit]
    if not files:
        print("нет данных: *_1m.parquet не найдены", file=sys.stderr)
        return 2

    combos = build_combos(args)
    exit_cfg = cfg_root["scalp"]["exit"]
    cooldown_bars = max(1, int(round(cfg_root["scalp"]["filters"]["cooldown_sec"] / 60)))
    rng = np.random.default_rng(20261108)

    trades: dict[str, list[dict]] = {f"{s}/{c}@{t}": [] for s, c, t in combos}
    baseline: dict[str, list[float]] = {k: [] for k in trades}
    tfs_needed = {t for _, _, t in combos}

    print(
        f"symbols={len(files)} combos={len(combos)} "
        f"exit=tp{exit_cfg['tp_atr']}xATR/sl{exit_cfg['sl_atr']}xATR/"
        f"{exit_cfg['hold_bars']}bars fee={exit_cfg['fee_pct']}% "
        f"cooldown={cooldown_bars}bars",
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
        htf = {tf: _load_htf(sym, tf, df1m, data_dir) for tf in tfs_needed}
        eligible = (
            _eligible_indices(ser1, cfg_root["scalp"]["filters"])
            if args.random else None
        )

        for sig_engine, conf_engine, tf in combos:
            name = f"{sig_engine}/{conf_engine}@{tf}"
            cfg = {
                "signal": {**cfg_root["scalp"]["signal"], "engine": sig_engine},
                "confirm": {**cfg_root["scalp"]["confirm"], "engine": conf_engine},
                "filters": cfg_root["scalp"]["filters"],
            }
            idx, sds, atrs, _ = signal_candidates(ser1, htf[tf], cfg)

            last_sig = -10**9
            last_exit = -1
            accepted = []
            for j in range(len(idx)):
                i = int(idx[j])
                if i <= last_exit or i - last_sig < cooldown_bars:
                    continue
                tr = simulate_trade(ser1, i, int(sds[j]), float(atrs[j]), exit_cfg)
                if tr is None:
                    continue
                tr["symbol"] = sym
                trades[name].append(tr)
                accepted.append(tr)
                last_sig, last_exit = i, tr["exit_i"]

            if args.random and accepted:
                side_seq = [t["side"] for t in accepted]
                base = _random_baseline(
                    ser1, len(accepted), side_seq, exit_cfg, rng, eligible
                )
                baseline[name].append(base["mean"])

        if not args.quiet and k % 10 == 0:
            print(f"  {k}/{len(files)} {sym}", file=sys.stderr)

    max_ts = max(
        (max(int(t["exit_ts"]) for t in trs) for trs in trades.values() if trs),
        default=0,
    )
    oos_cut = max_ts - args.oos_days * 86_400_000 if max_ts else 0

    print()
    header = (
        f"{'combo':<16}{'n':>8}{'/day':>7}{'mean%':>8}{'med%':>8}{'win%':>7}"
        f"{'PF':>7}{'TP%':>6}{'SL%':>6}{'TO%':>6}{'sum%':>12}"
        f"{'Buy':>7}{'Sell':>7}{'OOSn':>7}{'OOSmean%':>10}{'dRand':>8}"
    )
    print(header)
    print("-" * len(header))

    report: dict[str, dict] = {}
    for name, trs in trades.items():
        st = summarize(trs)
        oos = [t for t in trs if int(t["ts"]) >= oos_cut]
        ost = summarize(oos)
        rnd = ""
        if args.random and baseline[name]:
            bm = float(np.mean(baseline[name]))
            st["random_mean"] = bm
            st["diff_vs_random"] = st["mean"] - bm
            rnd = f" {st['diff_vs_random']:+.3f}"
        st["oos"] = {kk: ost[kk] for kk in ("n", "mean", "win", "pf")}
        report[name] = st
        print(
            f"{name:<16}{st['n']:>8}{st['per_day']:>7.1f}{st['mean']:>8.3f}"
            f"{st['median']:>8.3f}{st['win']:>7.1f}{_fmt_pf(st['pf']):>7}"
            f"{st['tp']:>6.0f}{st['sl']:>6.0f}{st['to']:>6.0f}{st['sum']:>12.1f}"
            f"{st['buy']:>7}{st['sell']:>7}{ost['n']:>7}{ost['mean']:>10.3f}"
            f"{rnd:>8}"
        )

    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(
            json.dumps(
                {
                    "symbols": len(files),
                    "exit": exit_cfg,
                    "filters": cfg_root["scalp"]["filters"],
                    "combos": report,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"\nJSON: {args.json}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
