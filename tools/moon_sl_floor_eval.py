#!/usr/bin/env python3
"""Moon v2 variant A: does a floor under the ATR stop help? (research only)

Question
--------
The scalp exit is TP = 2*ATR14(5m), SL = 1*ATR14(5m), 1h timeout, fee 0.11%
round trip. On calm symbols ATR14 prints 0.2-0.4%, so the stop sits a few ticks
away and the fixed fee eats most of the TP. This script asks whether forbidding
a too-small stop helps, and by how much, on identical signals and entries.

Modes (same signals/entries, only the exit rule differs):
  base          TP 2*ATR, SL 1*ATR                       (current shadow rule)
  floor_sl@f    TP 2*ATR, SL max(f, 1*ATR)               (floor on the stop only)
  floor_both@f  k=max(f, ATR); TP 2*k, SL k              (floor scales both legs)
  skip@f        TP 2*ATR, SL 1*ATR, drop trades with ATR < f   (pure filter)
  dyn_sl@xH1    TP 2*ATR, SL max(x*ATR14(H1), 1*ATR)
  dyn_both@xH1  k=max(x*ATR14(H1), ATR); TP 2*k, SL k

Floors are in percent of price (fee 0.11% -> 0.33% is 3x fee, 0.55% is 5x).
The H1 floor uses the last *completed* hourly bar, so there is no lookahead.

Pipeline is the same as moon_daily_pool_eval.py: point-in-time daily top-N
turnover pool (previous completed UTC day), entry at next 5m open, Wilder ATR14
on 5m at the signal bar, stop wins when TP and SL touch the same bar, fee
0.11%, no slippage. 70/30 chronological split. Paired diff vs base is reported
because every variant trades the same signal set.

Research only. No orders, no live path.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import moon_eval as base  # noqa: E402
import moon_eval_v2 as v2  # noqa: E402
from moon_daily_pool_eval import build_pools, daily_turnover_for, day_str  # noqa: E402

REPORT_JSON = base.ROOT / "logs" / "moon_sl_floor_report.json"
TP_MULT = 2.0
SL_MULT = 1.0
HOLD_HOURS = 1.0
DEFAULT_FLOORS = (0.33, 0.44, 0.55, 0.66, 0.75, 1.0)
DEFAULT_DYN_FRACTIONS = (0.2, 0.5, 1.0)
STOP_PRIORITY = True

_G: dict[str, Any] = {}


def hourly_atr_pct(raw: pd.DataFrame) -> pd.DataFrame:
    """ATR14 in % of price on 1h bars resampled from the same 5m rows."""
    h = raw.set_index(pd.to_datetime(raw["ts"], unit="ms", utc=True))
    h1 = h.resample("1h").agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
    ).dropna(subset=["close"])
    atr = base.wilder_atr(h1, base.ATR_LEN) / h1["close"] * 100.0
    h1 = h1.assign(atr_pct=atr)
    h1 = h1[atr.notna()]
    if h1.empty:
        return pd.DataFrame({"h1_end": [], "h1_atr_pct": []})
    h1_end = h1.index.astype("int64") // 1_000_000 + base.BAR_MS * 12
    return pd.DataFrame({"h1_end": h1_end, "h1_atr_pct": h1["atr_pct"].to_numpy()})


def map_h1_floor(ts: np.ndarray, h1: pd.DataFrame) -> np.ndarray:
    """ATR% of the last fully completed hourly bar for every 5m bar."""
    out = np.full(len(ts), np.nan)
    if h1 is None or h1.empty:
        return out
    ends = h1["h1_end"].to_numpy()
    idx = np.searchsorted(ends, ts, side="right") - 1
    ok = idx >= 0
    out[ok] = h1["h1_atr_pct"].to_numpy()[idx[ok]]
    return out


def simulate(
    o: np.ndarray,
    hi: np.ndarray,
    lo: np.ndarray,
    cl: np.ndarray,
    entry_idx: int,
    atr_pct: float,
    mode: str,
    level: float | None,
    fee: float,
    hold_bars: int,
) -> tuple[float, str] | None:
    """Returns (net_pct, reason) or None when the trade is filtered out."""
    end = entry_idx + hold_bars - 1
    if entry_idx < 0 or end >= len(o):
        return None
    entry = float(o[entry_idx])
    if entry <= 0 or not np.isfinite(atr_pct) or atr_pct <= 0:
        return None
    if mode == "skip":
        if level is None or atr_pct < level:
            return None
        sl_dist = SL_MULT * atr_pct
        tp_dist = TP_MULT * atr_pct
    elif mode == "base":
        sl_dist = SL_MULT * atr_pct
        tp_dist = TP_MULT * atr_pct
    elif mode == "floor_sl":
        sl_dist = max(float(level), SL_MULT * atr_pct)
        tp_dist = TP_MULT * atr_pct
    elif mode == "floor_both":
        k = max(float(level), atr_pct)
        sl_dist, tp_dist = SL_MULT * k, TP_MULT * k
    elif mode == "dyn_sl":
        sl_dist = max(float(level), SL_MULT * atr_pct)
        tp_dist = TP_MULT * atr_pct
    elif mode == "dyn_both":
        k = max(float(level), atr_pct)
        sl_dist, tp_dist = SL_MULT * k, TP_MULT * k
    else:
        raise ValueError(f"unknown mode {mode}")

    tp = entry * (1.0 + tp_dist / 100.0)
    sl = entry * (1.0 - sl_dist / 100.0)
    exit_price, reason = float(cl[end]), "timeout"
    for j in range(entry_idx, end + 1):
        if float(lo[j]) <= sl:
            exit_price, reason = sl, "sl"
            break
        if float(hi[j]) >= tp:
            exit_price, reason = tp, "tp"
            break
    return float((exit_price / entry - 1.0) * 100.0 - fee), reason


def symbol_signals(sym: str) -> list[dict[str, Any]]:
    start_ms = _G["start_ms"]
    split_ts = _G["split_ts"]
    hold_bars = _G["hold_bars"]
    fee = _G["fee"]
    configs = _G["configs"]
    pool_sets = _G["pool_sets"]

    rows = base.load_symbol_rows(sym, start_ms)
    if not rows or len(rows) < base.PCT_WINDOW + 120:
        return []
    raw = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    try:
        df = v2.prepare_symbol_v2(raw)
    except Exception as exc:  # noqa: BLE001
        base.log(f"prepare error {sym}: {exc}")
        return []
    if not np.isfinite(df["moon"].to_numpy(dtype=float)).any():
        return []

    ts = df["ts"].to_numpy(dtype=np.int64)
    o = df["open"].to_numpy(dtype=float)
    hi = df["high"].to_numpy(dtype=float)
    lo = df["low"].to_numpy(dtype=float)
    cl = df["close"].to_numpy(dtype=float)
    atr = df["atr_pct"].to_numpy(dtype=float)
    day_arr = pd.to_datetime(df["ts"], unit="ms", utc=True).dt.strftime("%Y-%m-%d").to_numpy()
    h1_atr = map_h1_floor(ts, hourly_atr_pct(raw))

    mask = v2.signal_masks_v2(df)["A"]
    eligible = np.zeros(len(df), dtype=bool)
    for i in np.flatnonzero(mask):
        e = i + 1
        if e >= len(df):
            continue
        if sym in pool_sets.get(day_arr[e], ()):
            eligible[i] = True

    out: list[dict[str, Any]] = []
    for i in base.dedup_indices(eligible, ts):
        e = i + 1
        if e >= len(df):
            continue
        a = float(atr[i])
        dyn = float(h1_atr[i])
        nets: dict[str, tuple[float, str]] = {}
        for name, mode, param in configs:
            if mode.startswith("dyn"):
                if not (np.isfinite(dyn) and dyn > 0):
                    continue
                level = dyn * float(param)
            else:
                level = param
            res = simulate(o, hi, lo, cl, e, a, mode, level, fee, hold_bars)
            if res is not None:
                nets[name] = res
        if not nets:
            continue
        out.append(
            {
                "sym": sym,
                "ts": int(ts[i]),
                "day": str(day_arr[e]),
                "split": "train" if int(ts[e]) < split_ts else "test",
                "atr": a,
                "dyn": dyn if np.isfinite(dyn) else None,
                "nets": nets,
            }
        )
    return out


def _init_worker(start_ms: int, split_ts: int, hold_bars: int, fee: float,
                 configs: list[tuple[str, str, float | None]],
                 pool_sets: dict[str, set[str]]) -> None:
    _G.update(
        start_ms=start_ms, split_ts=split_ts, hold_bars=hold_bars, fee=fee,
        configs=configs, pool_sets=pool_sets,
    )


def summarize(nets: list[float], reasons: dict[str, int], days: float) -> dict[str, Any]:
    if not nets:
        return {"n": 0}
    a = np.asarray(nets, dtype=float)
    n = len(a)
    gains = float(a[a > 0].sum())
    losses = float(-a[a < 0].sum())
    sd = float(a.std(ddof=1)) if n > 1 else float("nan")
    tstat = float(a.mean() / (sd / np.sqrt(n))) if n > 1 and sd > 0 else None
    return {
        "n": n,
        "per_day": round(n / days, 2) if days else None,
        "mean_net_pct": round(float(a.mean()), 4),
        "median_net_pct": round(float(np.median(a)), 4),
        "sum_net_pct": round(float(a.sum()), 3),
        "win_rate": round(float((a > 0).mean()), 4),
        "pf": round(gains / losses, 3) if losses > 0 else None,
        "t_stat": round(tstat, 2) if tstat is not None else None,
        "tp_rate": round(reasons.get("tp", 0) / n, 4),
        "sl_rate": round(reasons.get("sl", 0) / n, 4),
        "timeout_rate": round(reasons.get("timeout", 0) / n, 4),
    }


def paired_diff(base_nets: list[float], var_nets: list[float]) -> dict[str, Any]:
    """Variant minus base on the same signals (paired t-test)."""
    if not base_nets or len(base_nets) != len(var_nets):
        return {"n": 0}
    d = np.asarray(var_nets, dtype=float) - np.asarray(base_nets, dtype=float)
    n = len(d)
    sd = float(d.std(ddof=1)) if n > 1 else float("nan")
    tstat = float(d.mean() / (sd / np.sqrt(n))) if n > 1 and sd > 0 else None
    return {
        "n": n,
        "mean_diff_pct": round(float(d.mean()), 4),
        "t_stat": round(tstat, 2) if tstat is not None else None,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Moon A: ATR stop floor evaluation (research only)")
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--pool-size", type=int, default=100)
    ap.add_argument("--symbols", type=str, default=None)
    ap.add_argument("--crypto-only", action="store_true")
    ap.add_argument("--floors", type=str, default=",".join(str(f) for f in DEFAULT_FLOORS))
    ap.add_argument("--dyn-fractions", type=str,
                    default=",".join(str(f) for f in DEFAULT_DYN_FRACTIONS))
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--atr-dump", type=str, default=None,
                    help="write per-signal ATR%% (with symbol/ts/split) to this JSON file")
    ap.add_argument("--atr-only", action="store_true",
                    help="skip the exit matrix, only prepare signals (with --atr-dump)")
    ap.add_argument("--report", type=str, default=str(REPORT_JSON))
    args = ap.parse_args()

    now_ms = int(time.time() * 1000)
    start_ms = now_ms - args.days * base.DAY_MS
    split_ts = start_ms + int(0.7 * (now_ms - start_ms))
    warmup_bars = base.PCT_WINDOW + v2.DIP_BARS - base.BARS_PER_DAY
    eval_start_ms = start_ms + max(0, warmup_bars) * base.BAR_MS
    train_days = max(0.0, (split_ts - eval_start_ms) / base.DAY_MS)
    test_days = (now_ms - split_ts) / base.DAY_MS
    hold_bars = max(1, int(round(HOLD_HOURS * base.BARS_PER_HOUR)))
    floors = [float(x) for x in args.floors.split(",") if x.strip()]
    dyn_fractions = [float(x) for x in args.dyn_fractions.split(",") if x.strip()]

    universe = [str(s) for s in json.loads(base.UNIVERSE.read_text())["symbols"]]
    if args.symbols:
        wanted = {s.strip().upper() for s in args.symbols.split(",") if s.strip()}
        universe = [s for s in universe if s in wanted]

    excluded_noncrypto: list[str] = []
    if args.crypto_only:
        sys.path.insert(0, str(base.ROOT))
        import live_screener_midcap as ls

        instr = ls.fetch_bybit_instruments()
        bad = {"stock", "ETF", "commodity", "forex"}
        excluded_noncrypto = [s for s in universe if instr.get(s, {}).get("symbolType") in bad]
        universe = [s for s in universe if s not in set(excluded_noncrypto)]

    base.log(
        f"sl-floor eval universe={len(universe)} days={args.days} pool={args.pool_size} "
        f"start={base._fmt_ts(start_ms)} eval_start={base._fmt_ts(eval_start_ms)} "
        f"split={base._fmt_ts(split_ts)} end={base._fmt_ts(now_ms)}"
    )
    base.log(
        f"exit: TP {TP_MULT}xATR / SL {SL_MULT}xATR / {HOLD_HOURS}h / fee {base.FEE_PCT}% "
        f"| floors {floors} | dyn {dyn_fractions}xATR14(H1) | stop priority {STOP_PRIORITY}"
    )

    turnover: dict[str, dict[str, float]] = {}
    for k, sym in enumerate(universe, 1):
        rows = base.load_symbol_rows(sym, start_ms)
        if rows:
            turnover[sym] = daily_turnover_for(rows)
        if k % 100 == 0:
            base.log(f"turnover pass {k}/{len(universe)}")
    first_full_day = day_str(((start_ms + base.DAY_MS - 1) // base.DAY_MS) * base.DAY_MS)
    pools = build_pools(turnover, first_full_day, args.pool_size)
    pool_sets = {d: set(v) for d, v in pools.items()}
    base.log(f"pools built={len(pools)} first={min(pools) if pools else None} "
             f"last={max(pools) if pools else None}")
    del turnover

    configs: list[tuple[str, str, float | None]] = [("base", "base", None)]
    for f in (() if args.atr_only else floors):
        for mode in ("floor_sl", "floor_both", "skip"):
            configs.append((f"{mode}@{f:g}", mode, f))
    for frac in (() if args.atr_only else dyn_fractions):
        configs.append((f"dyn_sl@{frac:g}xH1", "dyn_sl", frac))
        configs.append((f"dyn_both@{frac:g}xH1", "dyn_both", frac))
    names = [c[0] for c in configs]
    cfg_map = {c[0]: (c[1], c[2]) for c in configs}

    if args.jobs > 1:
        base.log(f"parallel pass jobs={args.jobs}")
        with mp.Pool(
            args.jobs,
            initializer=_init_worker,
            initargs=(start_ms, split_ts, hold_bars, base.FEE_PCT, configs, pool_sets),
            maxtasksperchild=20,
        ) as pool:
            chunks = []
            for k, res in enumerate(pool.imap_unordered(symbol_signals, universe, chunksize=1), 1):
                if res:
                    chunks.extend(res)
                if k % 50 == 0:
                    base.log(f"signal pass {k}/{len(universe)} signals={len(chunks)}")
    else:
        _init_worker(start_ms, split_ts, hold_bars, base.FEE_PCT, configs, pool_sets)
        chunks = []
        for k, sym in enumerate(universe, 1):
            chunks.extend(symbol_signals(sym))
            if k % 50 == 0:
                base.log(f"signal pass {k}/{len(universe)} signals={len(chunks)}")

    base.log(f"signals with at least one exit: {len(chunks)}")

    nets: dict[tuple[str, str], list[float]] = defaultdict(list)
    reasons: dict[tuple[str, str], dict[str, int]] = defaultdict(lambda: defaultdict(int))
    atr_all: dict[str, list[float]] = defaultdict(list)
    floor_hit: dict[tuple[str, str], int] = defaultdict(int)
    keys: dict[tuple[str, str], list[tuple[str, int]]] = defaultdict(list)

    for rec in chunks:
        split = rec["split"]
        for name in names:
            got = rec["nets"].get(name)
            if got is None:
                continue
            net, reason = got
            nets[(name, split)].append(net)
            reasons[(name, split)][reason] += 1
            keys[(name, split)].append((rec["sym"], rec["ts"]))
            atr_all[name].append(rec["atr"])
            mode, param = cfg_map[name]
            level = None
            if mode.startswith("dyn"):
                level = (rec["dyn"] or 0.0) * float(param)
            elif param is not None:
                level = float(param)
            if level and rec["atr"] < level:
                floor_hit[(name, split)] += 1

    report: dict[str, Any] = {
        "generated_utc": base._utc(now_ms),
        "spec": "Moon v2 A, daily top-N pool, scalp exit, ATR floor study",
        "test_note": "70/30 split; test window already seen by earlier moon runs - exploratory",
        "caveat": "candidate set = current universe snapshot; delisted symbols absent",
        "days": args.days,
        "pool_size": args.pool_size,
        "universe": len(universe),
        "crypto_only": bool(args.crypto_only),
        "excluded_noncrypto": excluded_noncrypto,
        "signals": len(chunks),
        "start": base._fmt_ts(start_ms),
        "eval_start": base._fmt_ts(eval_start_ms),
        "split": base._fmt_ts(split_ts),
        "end": base._fmt_ts(now_ms),
        "train_days": round(train_days, 2),
        "test_days": round(test_days, 2),
        "fee_pct": base.FEE_PCT,
        "exit": {"tp_mult": TP_MULT, "sl_mult": SL_MULT, "hold_hours": HOLD_HOURS,
                 "stop_priority": STOP_PRIORITY, "dyn_h1_fractions": dyn_fractions},
        "floors": floors,
        "results": {},
    }

    base.log("\n=== mean net% by exit rule (same signals; floor% = share with ATR < floor) ===")
    base.log(f"{'config':<17}{'split':<7}{'n':>7}{'floor%':>8}{'mean%':>9}{'median%':>9}"
             f"{'win%':>7}{'tp/sl/to%':>20}{'sum%':>10}{'t':>7}")
    for name in names:
        report["results"][name] = {}
        for split, days in (("train", train_days), ("test", test_days)):
            b_nets = nets[(name, split)]
            b_reasons = reasons[(name, split)]
            s = summarize(b_nets, b_reasons, days)
            n = s.get("n", 0)
            s["floor_hit_share"] = round(floor_hit[(name, split)] / n, 4) if n else None
            report["results"][name][split] = s
            if not n:
                continue
            t_str = f"{s['t_stat']:.2f}" if s.get("t_stat") is not None else "n/a"
            base.log(
                f"{name:<17}{split:<7}{n:>7}{100*floor_hit[(name, split)]/n:>8.1f}"
                f"{s['mean_net_pct']:>9.4f}{s['median_net_pct']:>9.3f}"
                f"{100*s['win_rate']:>7.1f}"
                f"{100*s['tp_rate']:>7.1f}/{100*s['sl_rate']:.1f}/{100*s['timeout_rate']:.1f}%"
                f"{s['sum_net_pct']:>10.1f}{t_str:>7}"
            )

    base.log("\n=== paired diff vs base (only signals both rules traded) ===")
    for name in names:
        if name == "base":
            continue
        report["results"][name]["paired_vs_base"] = {}
        for split in ("train", "test"):
            b = dict(zip(keys[("base", split)], nets[("base", split)]))
            v = dict(zip(keys[(name, split)], nets[(name, split)]))
            common = [k for k in v if k in b]
            d = paired_diff([b[k] for k in common], [v[k] for k in common])
            report["results"][name]["paired_vs_base"][split] = d
            if d.get("n"):
                t_str = f"{d['t_stat']:.2f}" if d.get("t_stat") is not None else "n/a"
                base.log(f"{name:<17}{split:<7}{d['n']:>7} diff={d['mean_diff_pct']:+.4f}%/trade"
                         f" t={t_str}")

    if args.atr_dump:
        dump = [
            {
                "sym": r["sym"],
                "ts": r["ts"],
                "split": r["split"],
                "atr": round(r["atr"], 4),
                "base_net": (round(r["nets"]["base"][0], 4) if "base" in r["nets"] else None),
                "base_reason": (r["nets"]["base"][1] if "base" in r["nets"] else None),
            }
            for r in chunks
        ]
        dp = Path(args.atr_dump)
        dp.parent.mkdir(parents=True, exist_ok=True)
        dp.write_text(json.dumps(dump))
        base.log(f"atr dump -> {dp} ({len(dump)} signals)")

    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    base.log(f"\nreport -> {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
