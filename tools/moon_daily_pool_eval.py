#!/usr/bin/env python3
"""Moon v2 evaluation with a point-in-time daily top-N turnover pool.

Research only. No live code changes.

Pool rule (fixed before the run):
  For each UTC day D, the tradable pool is the top 100 symbols by quote
  turnover (sum of 5m volume*close) over the previous completed UTC day
  (D-1 00:00..23:55 UTC). Turnover for day D-1 is known at D 00:00, so the
  pool uses no future data. Candidate set is the current 518-symbol
  data/midcap_universe.json snapshot.

Signals: Moon v2 A-D from moon_eval_v2.py, dedup 6h after pool filtering.
Entry: next 5m open.
Exits evaluated on the same signals:
  trend: TP 3*ATR14, SL 2*ATR14, timeout 8h
  scalp: TP 2*ATR14, SL 1*ATR14, timeout 1h
ATR14 is Wilder ATR on 5m at the signal bar. Stop wins if TP and SL are
touched in the same 5m bar. Fee 0.11% per round trip, no slippage.
Random baseline: 3 entries per signal within +/-1 day on the same symbol,
each with its own ATR14.

Caveat: the candidate set is today's 518-symbol snapshot. Delisted symbols
are absent, so survivorship bias is reduced (daily membership changes) but
not eliminated.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import moon_eval as base  # noqa: E402
import moon_eval_v2 as v2  # noqa: E402
from moon_exit_eval import simulate, summarize  # noqa: E402

REPORT_JSON = base.ROOT / "logs" / "moon_daily_pool_report.json"
EXITS = {
    "trend_3x2x8h": {"tp": 3.0, "sl": 2.0, "hold_hours": 8.0},
    "scalp_2x1x1h": {"tp": 2.0, "sl": 1.0, "hold_hours": 1.0},
}


def day_str(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def prev_day(day: str) -> str:
    return (date.fromisoformat(day) - timedelta(days=1)).isoformat()


def daily_turnover_for(rows: list[list[Any]]) -> dict[str, float]:
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    df["day"] = pd.to_datetime(df["ts"], unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    turnover = (df["volume"] * df["close"]).groupby(df["day"]).sum()
    return {str(k): float(v) for k, v in turnover.items()}


def build_pools(
    turnover: dict[str, dict[str, float]],
    first_full_day: str,
    pool_size: int,
) -> dict[str, list[str]]:
    all_days = sorted({d for per_sym in turnover.values() for d in per_sym})
    pools: dict[str, list[str]] = {}
    for day in all_days:
        pd_ = prev_day(day)
        if pd_ < first_full_day:
            continue
        items = [(sym, per_sym.get(pd_, 0.0)) for sym, per_sym in turnover.items()]
        items = [(sym, v) for sym, v in items if v > 0.0]
        items.sort(key=lambda x: (-x[1], x[0]))
        pools[day] = [sym for sym, _ in items[:pool_size]]
    return pools


def pool_stats(pools: dict[str, list[str]]) -> dict[str, Any]:
    days = sorted(pools)
    if not days:
        return {"days": 0}
    sets = {d: set(pools[d]) for d in days}
    ever = set().union(*sets.values())
    appearances = Counter(s for d in days for s in sets[d])
    sizes = [len(sets[d]) for d in days]
    churn = []
    for a, b in zip(days, days[1:], strict=False):
        union = sets[a] | sets[b]
        if union:
            churn.append(1.0 - len(sets[a] & sets[b]) / len(union))
    return {
        "days": len(days),
        "first_day": days[0],
        "last_day": days[-1],
        "avg_size": round(float(np.mean(sizes)), 2),
        "min_size": int(min(sizes)),
        "max_size": int(max(sizes)),
        "unique_symbols": len(ever),
        "avg_daily_churn": round(float(np.mean(churn)), 4) if churn else None,
        "top_appearance": [
            {"symbol": s, "days": n} for s, n in appearances.most_common(20)
        ],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Moon v2 daily top-N turnover pool evaluation")
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--pool-size", type=int, default=100)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--symbols", type=str, default=None)
    ap.add_argument("--crypto-only", action="store_true",
                    help="exclude Bybit stock/ETF/commodity/forex instruments")
    ap.add_argument("--report", type=str, default=str(REPORT_JSON))
    args = ap.parse_args()

    now_ms = int(time.time() * 1000)
    start_ms = now_ms - args.days * base.DAY_MS
    split_ts = start_ms + int(0.7 * (now_ms - start_ms))
    warmup_bars = base.PCT_WINDOW + v2.DIP_BARS - base.BARS_PER_DAY
    eval_start_ms = start_ms + max(0, warmup_bars) * base.BAR_MS
    train_days = max(0.0, (split_ts - eval_start_ms) / base.DAY_MS)
    test_days = (now_ms - split_ts) / base.DAY_MS

    universe = [str(s) for s in json.loads(base.UNIVERSE.read_text())["symbols"]]
    if args.symbols:
        wanted = {s.strip().upper() for s in args.symbols.split(",") if s.strip()}
        universe = [s for s in universe if s in wanted]

    excluded_noncrypto: list[str] = []
    if args.crypto_only:
        sys.path.insert(0, str(base.ROOT))
        import live_screener_midcap as ls
        instr = ls.fetch_bybit_instruments()
        bad_types = {"stock", "ETF", "commodity", "forex"}
        excluded_noncrypto = [
            s for s in universe
            if instr.get(s, {}).get("symbolType") in bad_types
        ]
        universe = [s for s in universe if s not in set(excluded_noncrypto)]
        base.log(
            f"crypto-only: excluded {len(excluded_noncrypto)} stock/ETF/commodity/forex "
            f"symbols, candidates={len(universe)}"
        )

    base.log(
        f"daily-pool eval universe={len(universe)} pool={args.pool_size} "
        f"days={args.days} start={base._fmt_ts(start_ms)} "
        f"eval_start={base._fmt_ts(eval_start_ms)} split={base._fmt_ts(split_ts)} "
        f"end={base._fmt_ts(now_ms)}"
    )
    base.log(
        "pool rule: top-N by previous completed UTC day turnover (volume*close), "
        "entry next 5m open, fee 0.11%"
    )

    turnover: dict[str, dict[str, float]] = {}
    pass1_used = 0
    for k, sym in enumerate(universe, 1):
        rows = base.load_symbol_rows(sym, start_ms)
        if not rows:
            continue
        turnover[sym] = daily_turnover_for(rows)
        pass1_used += 1
        if k % 50 == 0:
            base.log(f"turnover pass {k}/{len(universe)} (used={pass1_used})")

    first_full_ms = ((start_ms + base.DAY_MS - 1) // base.DAY_MS) * base.DAY_MS
    first_full_day = day_str(first_full_ms)
    pools = build_pools(turnover, first_full_day, args.pool_size)
    stats = pool_stats(pools)
    base.log(
        f"pools built={stats.get('days', 0)} first={stats.get('first_day')} "
        f"last={stats.get('last_day')} avg_size={stats.get('avg_size')} "
        f"unique={stats.get('unique_symbols')} churn={stats.get('avg_daily_churn')}"
    )
    if stats.get("top_appearance"):
        base.log(
            "most frequent: "
            + ", ".join(f"{x['symbol']}={x['days']}" for x in stats["top_appearance"][:10])
        )

    pool_sets = {d: set(syms) for d, syms in pools.items()}
    variants = ("A", "B", "C", "D")
    rng = np.random.default_rng(args.seed)
    buckets: dict[tuple[str, str, str], dict[str, Any]] = {}
    for exit_name in EXITS:
        for variant in variants:
            for split in ("train", "test"):
                buckets[(exit_name, variant, split)] = {
                    "nets": [],
                    "base_nets": [],
                    "reasons": defaultdict(int),
                }
    counts: dict[str, dict[str, int]] = {
        variant: {f"{kind}_{split}": 0 for kind in ("raw", "kept") for split in ("train", "test")}
        for variant in variants
    }

    used = 0
    skipped = 0
    for k, sym in enumerate(universe, 1):
        rows = base.load_symbol_rows(sym, start_ms)
        if not rows or len(rows) < base.PCT_WINDOW + 120:
            skipped += 1
            continue
        raw = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
        if len(raw) < base.PCT_WINDOW + 120:
            skipped += 1
            continue
        try:
            df = v2.prepare_symbol_v2(raw)
        except Exception as exc:  # noqa: BLE001
            base.log(f"prepare error {sym}: {exc}")
            skipped += 1
            continue
        if not np.isfinite(df["moon"].to_numpy(dtype=float)).any():
            skipped += 1
            continue
        used += 1
        ts = df["ts"].to_numpy(dtype=np.int64)
        o = df["open"].to_numpy(dtype=float)
        hi = df["high"].to_numpy(dtype=float)
        lo = df["low"].to_numpy(dtype=float)
        cl = df["close"].to_numpy(dtype=float)
        atr = df["atr_pct"].to_numpy(dtype=float)
        day_arr = pd.to_datetime(df["ts"], unit="ms", utc=True).dt.strftime("%Y-%m-%d").to_numpy()
        n = len(df)
        masks = v2.signal_masks_v2(df)

        for variant in variants:
            mask = masks[variant]
            raw_idx = base.dedup_indices(mask, ts)
            for i in raw_idx:
                e = i + 1
                if e >= n:
                    continue
                split = "train" if int(ts[e]) < split_ts else "test"
                counts[variant][f"raw_{split}"] += 1

            eligible = np.zeros(n, dtype=bool)
            for i in np.flatnonzero(mask):
                e = i + 1
                if e >= n:
                    continue
                if sym in pool_sets.get(day_arr[e], ()):
                    eligible[i] = True
            kept = base.dedup_indices(eligible, ts)

            for i in kept:
                e = i + 1
                if e >= n:
                    continue
                split = "train" if int(ts[e]) < split_ts else "test"
                counts[variant][f"kept_{split}"] += 1
                for exit_name, cfg in EXITS.items():
                    hold_bars = max(1, int(round(cfg["hold_hours"] * base.BARS_PER_HOUR)))
                    res = simulate(
                        o, hi, lo, cl, e, float(atr[i]),
                        cfg["tp"], cfg["sl"], hold_bars, base.FEE_PCT,
                    )
                    if res is None:
                        continue
                    net, reason = res
                    bucket = buckets[(exit_name, variant, split)]
                    bucket["nets"].append(net)
                    bucket["reasons"][reason] += 1

                    rand_nets: list[float] = []
                    jlo = max(0, e - base.RANDOM_SPAN_BARS)
                    jhi = min(n - hold_bars, e + base.RANDOM_SPAN_BARS)
                    if jhi >= jlo:
                        for j in rng.integers(jlo, jhi + 1, size=base.RANDOM_TRIES):
                            jj = int(j)
                            rr = simulate(
                                o, hi, lo, cl, jj, float(atr[max(0, jj - 1)]),
                                cfg["tp"], cfg["sl"], hold_bars, base.FEE_PCT,
                            )
                            if rr is not None:
                                rand_nets.append(rr[0])
                    bucket["base_nets"].append(
                        float(np.mean(rand_nets)) if rand_nets else float("nan")
                    )

        if k % 50 == 0:
            base.log(f"signal pass {k}/{len(universe)} (used={used} skipped={skipped})")

    base.log(f"symbols used={used} skipped={skipped}")

    report: dict[str, Any] = {
        "generated_utc": base._utc(now_ms),
        "spec": "Moon v2 A-D with daily top-N turnover pool; pool uses previous completed UTC day",
        "test_note": "same 70/30 test window idea as moon_eval.py; exploratory/reused out-of-sample",
        "caveat": "candidate set = current 518-symbol snapshot; delisted symbols absent",
        "days": args.days,
        "pool_size": args.pool_size,
        "universe": len(universe),
        "crypto_only": bool(args.crypto_only),
        "excluded_noncrypto": excluded_noncrypto,
        "symbols_used": used,
        "symbols_skipped": skipped,
        "start": base._fmt_ts(start_ms),
        "eval_start": base._fmt_ts(eval_start_ms),
        "split": base._fmt_ts(split_ts),
        "end": base._fmt_ts(now_ms),
        "train_days": round(train_days, 2),
        "test_days": round(test_days, 2),
        "fee_pct": base.FEE_PCT,
        "exits": EXITS,
        "pool": stats,
        "pool_members": pools,
        "counts": counts,
        "results": {},
    }

    for exit_name, cfg in EXITS.items():
        report["results"][exit_name] = {}
        base.log(
            f"\n=== {exit_name}: TP {cfg['tp']}xATR / SL {cfg['sl']}xATR / "
            f"{cfg['hold_hours']}h ==="
        )
        for variant in variants:
            report["results"][exit_name][variant] = {}
            for split, days in (("train", train_days), ("test", test_days)):
                s = summarize(buckets[(exit_name, variant, split)], days)
                report["results"][exit_name][variant][split] = s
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

    base.log("\n=== pool filter counts ===")
    for variant in variants:
        c = counts[variant]
        raw = c["raw_train"] + c["raw_test"]
        kept = c["kept_train"] + c["kept_test"]
        drop = (1.0 - kept / raw) * 100.0 if raw else 0.0
        base.log(
            f"{variant}: raw={raw} kept={kept} dropped={raw - kept} ({drop:.1f}%) | "
            f"train {c['raw_train']}->{c['kept_train']} test {c['raw_test']}->{c['kept_test']}"
        )

    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    base.log(f"\nreport -> {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
