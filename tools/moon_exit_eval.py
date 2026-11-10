#!/usr/bin/env python3
"""Recalculate Moon signals with a custom exit (research only).

Fixed exit for this run: TP = 2*ATR14, SL = 1*ATR14, timeout 1 hour.
ATR14 is Wilder ATR on 5m at the signal bar. Entry is the open of the next
5m candle. Stop wins if TP and SL are touched inside the same 5m bar.
Fee is 0.11% per round trip; no slippage. Random entries are 3 per signal
within +/-1 day on the same symbol and use their own ATR14.

Evaluates v1 signals V0-V3 and v2 signals A-D on the same 70/30 split.
No parameter search, no live code changes.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import moon_eval as base  # noqa: E402
import moon_eval_v2 as v2  # noqa: E402

try:
    from scipy import stats as scipy_stats
except Exception:  # pragma: no cover
    scipy_stats = None

REPORT_JSON = base.ROOT / "logs" / "moon_exit_2x1_1h.json"


def simulate(
    o: np.ndarray,
    hi: np.ndarray,
    lo: np.ndarray,
    cl: np.ndarray,
    entry_idx: int,
    atr_pct: float,
    tp_mult: float,
    sl_mult: float,
    hold_bars: int,
    fee_pct: float,
) -> tuple[float, str] | None:
    end = entry_idx + hold_bars - 1
    if entry_idx < 0 or end >= len(o):
        return None
    entry = float(o[entry_idx])
    if entry <= 0 or not np.isfinite(atr_pct) or atr_pct <= 0:
        return None
    tp = entry * (1.0 + tp_mult * atr_pct / 100.0)
    sl = entry * (1.0 - sl_mult * atr_pct / 100.0)
    exit_price = float(cl[end])
    reason = "timeout"
    for j in range(entry_idx, end + 1):
        if float(lo[j]) <= sl:
            exit_price = sl
            reason = "sl"
            break
        if float(hi[j]) >= tp:
            exit_price = tp
            reason = "tp"
            break
    gross = (exit_price / entry - 1.0) * 100.0
    return gross - fee_pct, reason


def new_bucket() -> dict[str, Any]:
    return {"nets": [], "base_nets": [], "reasons": defaultdict(int)}


def summarize(bucket: dict[str, Any], days: float) -> dict[str, Any]:
    nets = np.array(bucket["nets"], dtype=float)
    base_nets = np.array(bucket["base_nets"], dtype=float)
    n = len(nets)
    if n == 0:
        return {"n": 0, "per_day": 0.0}
    wins = nets[nets > 0]
    losses = -nets[nets < 0]
    pf = float(wins.sum() / losses.sum()) if losses.sum() > 0 else None
    reasons = bucket["reasons"]
    diff = nets - base_nets
    mask = np.isfinite(diff)
    p = None
    if mask.sum() >= 8 and scipy_stats is not None:
        try:
            p = float(scipy_stats.wilcoxon(diff[mask], zero_method="wilcox").pvalue)
        except Exception:  # noqa: BLE001
            p = None
    return {
        "n": n,
        "per_day": round(n / days, 3) if days else None,
        "mean_net_pct": float(nets.mean()),
        "median_net_pct": float(np.median(nets)),
        "win_rate": float((nets > 0).mean()),
        "sum_net_pct": float(nets.sum()),
        "pf": pf,
        "tp_rate": float(reasons["tp"] / n),
        "sl_rate": float(reasons["sl"] / n),
        "timeout_rate": float(reasons["timeout"] / n),
        "base_mean_net_pct": float(np.nanmean(base_nets)),
        "diff_net_pct": float(np.nanmean(diff)),
        "p_value": p,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Moon custom exit evaluation (research only)")
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--tp", type=float, default=2.0)
    ap.add_argument("--sl", type=float, default=1.0)
    ap.add_argument("--hold-hours", type=float, default=1.0)
    ap.add_argument("--fee", type=float, default=base.FEE_PCT)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--symbols", type=str, default=None)
    args = ap.parse_args()

    hold_bars = max(1, int(round(args.hold_hours * base.BARS_PER_HOUR)))
    universe = [str(s) for s in json.loads(base.UNIVERSE.read_text())["symbols"]]
    if args.symbols:
        wanted = {s.strip().upper() for s in args.symbols.split(",") if s.strip()}
        universe = [s for s in universe if s in wanted]
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - args.days * base.DAY_MS
    split_ts = start_ms + int(0.7 * (now_ms - start_ms))
    train_days = (split_ts - start_ms) / base.DAY_MS
    test_days = (now_ms - split_ts) / base.DAY_MS
    rng = np.random.default_rng(args.seed)
    base.log(
        f"exit eval universe={len(universe)} TP={args.tp}xATR SL={args.sl}xATR "
        f"hold={args.hold_hours}h fee={args.fee}% split={base._fmt_ts(split_ts)}"
    )

    buckets: dict[tuple[str, str, str], dict[str, Any]] = {}
    for family, variants in (("v1", ("V0", "V1", "V2", "V3")), ("v2", ("A", "B", "C", "D"))):
        for variant in variants:
            for split in ("train", "test"):
                buckets[(family, variant, split)] = new_bucket()

    used = 0
    skipped = 0
    for k, sym in enumerate(universe, 1):
        rows = base.load_symbol_rows(sym, start_ms)
        if not rows or len(rows) < base.PCT_WINDOW + 120:
            skipped += 1
            continue
        raw = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
        raw = raw[raw["ts"] >= start_ms - base.DAY_MS].reset_index(drop=True)
        if len(raw) < base.PCT_WINDOW + 120:
            skipped += 1
            continue
        try:
            df1 = base.prepare_symbol(raw)
            df2 = v2.prepare_symbol_v2(raw)
        except Exception as exc:  # noqa: BLE001
            base.log(f"prepare error {sym}: {exc}")
            skipped += 1
            continue
        used += 1
        for family, df, masks in (
            ("v1", df1, base.signal_mask(df1)),
            ("v2", df2, v2.signal_masks_v2(df2)),
        ):
            ts = df["ts"].to_numpy(dtype=np.int64)
            o = df["open"].to_numpy(dtype=float)
            hi = df["high"].to_numpy(dtype=float)
            lo = df["low"].to_numpy(dtype=float)
            cl = df["close"].to_numpy(dtype=float)
            atr = df["atr_pct"].to_numpy(dtype=float)
            n = len(df)
            for variant, mask in masks.items():
                if variant not in ("V0", "V1", "V2", "V3", "A", "B", "C", "D"):
                    continue
                for i in base.dedup_indices(mask, ts):
                    e = i + 1
                    res = simulate(o, hi, lo, cl, e, float(atr[i]), args.tp, args.sl, hold_bars, args.fee)
                    if res is None:
                        continue
                    net, reason = res
                    split = "train" if int(ts[e]) < split_ts else "test"
                    bucket = buckets[(family, variant, split)]
                    bucket["nets"].append(net)
                    bucket["reasons"][reason] += 1
                    rand_nets: list[float] = []
                    jlo = max(0, e - base.RANDOM_SPAN_BARS)
                    jhi = min(n - hold_bars, e + base.RANDOM_SPAN_BARS)
                    if jhi >= jlo:
                        for j in rng.integers(jlo, jhi + 1, size=base.RANDOM_TRIES):
                            rr = simulate(
                                o, hi, lo, cl, int(j), float(atr[max(0, int(j) - 1)]),
                                args.tp, args.sl, hold_bars, args.fee,
                            )
                            if rr is not None:
                                rand_nets.append(rr[0])
                    bucket["base_nets"].append(float(np.mean(rand_nets)) if rand_nets else float("nan"))
        if k % 50 == 0:
            base.log(f"processed {k}/{len(universe)} symbols (used={used} skipped={skipped})")

    base.log(f"symbols used={used} skipped={skipped}")
    report: dict[str, Any] = {
        "generated_utc": base._utc(now_ms),
        "params": {
            "tp_mult_atr": args.tp,
            "sl_mult_atr": args.sl,
            "hold_hours": args.hold_hours,
            "fee_pct": args.fee,
            "entry": "next 5m open",
            "stop_priority": True,
        },
        "split": base._fmt_ts(split_ts),
        "train_days": round(train_days, 2),
        "test_days": round(test_days, 2),
        "results": {},
    }
    for family in ("v1", "v2"):
        report["results"][family] = {}
        base.log(f"\n=== {family}: TP {args.tp}xATR / SL {args.sl}xATR / {args.hold_hours}h ===")
        for variant in (("V0", "V1", "V2", "V3") if family == "v1" else ("A", "B", "C", "D")):
            report["results"][family][variant] = {}
            for split, days in (("train", train_days), ("test", test_days)):
                s = summarize(buckets[(family, variant, split)], days)
                report["results"][family][variant][split] = s
                base.log(
                    f"{variant} {split:<5} n={s.get('n', 0):<6} /day={s.get('per_day')} "
                    f"mean={s.get('mean_net_pct', float('nan')):+.3f}% "
                    f"base={s.get('base_mean_net_pct', float('nan')):+.3f}% "
                    f"diff={s.get('diff_net_pct', float('nan')):+.3f}% "
                    f"p={s.get('p_value') if s.get('p_value') is not None else 'nan'} "
                    f"win={s.get('win_rate', float('nan'))*100:.1f}% "
                    f"TP/SL/TO={s.get('tp_rate', 0)*100:.1f}/{s.get('sl_rate', 0)*100:.1f}/"
                    f"{s.get('timeout_rate', 0)*100:.1f}%"
                )
    REPORT_JSON.parent.mkdir(parents=True, exist_ok=True)
    REPORT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    base.log(f"\nreport -> {REPORT_JSON}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
