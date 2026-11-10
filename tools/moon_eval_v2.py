#!/usr/bin/env python3
"""Moon Score v2 historical evaluation (research only).

Pre-registered specification (fixed before the run):
  P  = EMA12(buy_vol) / (EMA12(buy_vol) + EMA48(sell_vol)), 0..1
       buy_vol = volume*(close-low)/(high-low), high==low -> 0.5*volume
       sell_vol = volume - buy_vol
  R  = volume / EMA20(volume)
  S  = (max(high,24)-min(low,24)) / close * 100
  pP, pR, pS_inv = percentiles over the symbol's previous 7 days,
       pS_inv = 100 - percentile(S); current bar excluded from history.
  MoonScore = (pP + pR + pS_inv) / 3

Signals (long only, entry at next 5m open, dedup 6h):
  A: MoonScore >= 75 and min(MoonScore over prior 36 bars) <= 40
  B: A + R >= 3 (3-5x volume spike)
  C: A + pS_inv >= 70 (still compressed)
  D: A + corr(volume, close, 24) < 0.5 (volume without an already trending price)

Flat-filter test:
  price-rise event = 1h return in the top 10% of the symbol's prior 7d
  distribution. Compare forward returns when MoonScore >= 75 (FlatHigh)
  against MoonScore < 40 (FlatLow). A working filter means FlatLow is
  significantly worse.

The 70/30 chronological split is the same as in moon_eval.py, so the test
window has already been opened once. This is a second look and is reported
as exploratory/reused out-of-sample. No parameter search is performed.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import moon_eval as base  # noqa: E402

try:
    from scipy import stats as scipy_stats
except Exception:  # pragma: no cover
    scipy_stats = None

ANCHOR_LEVEL = 75.0
DIP_LEVEL = 40.0
DIP_BARS = 36
SPIKE_R = 3.0
SQUEEZE_LEVEL = 70.0
CORR_MAX = 0.5
FLAT_RET_PCT = 90.0
REPORT_JSON = base.ROOT / "logs" / "moon_eval_v2_report.json"
VARIANTS = ("A", "B", "C", "D")


def prepare_symbol_v2(df: pd.DataFrame) -> pd.DataFrame:
    close = df["close"]
    high = df["high"]
    low = df["low"]
    volume = df["volume"]
    rng = high - low
    buy_vol = pd.Series(
        np.where(rng > 0, volume * (close - low) / rng, 0.5 * volume),
        index=df.index,
    )
    sell_vol = volume - buy_vol
    fast_buy = base.ema(buy_vol, 12)
    slow_sell = base.ema(sell_vol, 48)
    denom = fast_buy + slow_sell
    pressure = (fast_buy / denom.where(denom > 0)).clip(0.0, 1.0)

    vol_ema20 = base.ema(volume, 20)
    burst = (volume / vol_ema20.where(vol_ema20 > 0)).replace([np.inf, -np.inf], np.nan)
    compression = (
        high.rolling(24, min_periods=24).max()
        - low.rolling(24, min_periods=24).min()
    ) / close * 100.0

    p_p = base.pct_rank(pressure, base.PCT_WINDOW)
    p_r = base.pct_rank(burst, base.PCT_WINDOW)
    p_s_inv = 100.0 - base.pct_rank(compression, base.PCT_WINDOW)
    moon = (p_p + p_r + p_s_inv) / 3.0

    corr24 = volume.rolling(24, min_periods=24).corr(close)
    atr_pct = base.wilder_atr(df, base.ATR_LEN) / close * 100.0
    ret1h = close.pct_change(12) * 100.0
    ret1h_rank = base.pct_rank(ret1h, base.PCT_WINDOW)

    df = df.copy()
    df["pressure"] = pressure
    df["burst"] = burst
    df["compression"] = compression
    df["p_p"] = p_p
    df["p_r"] = p_r
    df["p_s_inv"] = p_s_inv
    df["moon"] = moon
    df["corr24"] = corr24
    df["atr_pct"] = atr_pct
    df["ret1h"] = ret1h
    df["ret1h_rank"] = ret1h_rank
    return df


def signal_masks_v2(df: pd.DataFrame) -> dict[str, np.ndarray]:
    score = df["moon"]
    prior_min = score.rolling(DIP_BARS, min_periods=DIP_BARS).min().shift(1)
    a = ((score >= ANCHOR_LEVEL) & (prior_min <= DIP_LEVEL)).fillna(False)
    a_arr = a.to_numpy(dtype=bool)
    burst = df["burst"].to_numpy(dtype=float)
    p_s = df["p_s_inv"].to_numpy(dtype=float)
    corr = df["corr24"].to_numpy(dtype=float)
    flat_rank = df["ret1h_rank"].to_numpy(dtype=float)
    score_arr = score.to_numpy(dtype=float)

    flat = np.isfinite(flat_rank) & (flat_rank >= FLAT_RET_PCT)
    masks = {
        "A": a_arr,
        "B": a_arr & np.isfinite(burst) & (burst >= SPIKE_R),
        "C": a_arr & np.isfinite(p_s) & (p_s >= SQUEEZE_LEVEL),
        "D": a_arr & np.isfinite(corr) & (corr < CORR_MAX),
        "FlatHigh": flat & np.isfinite(score_arr) & (score_arr >= ANCHOR_LEVEL),
        "FlatLow": flat & np.isfinite(score_arr) & (score_arr < DIP_LEVEL),
    }
    return masks


def collect_v2(
    sym: str,
    df: pd.DataFrame,
    split_ts: int,
    rng: np.random.Generator,
) -> dict[str, list[dict[str, Any]]]:
    masks = signal_masks_v2(df)
    ts = df["ts"].to_numpy(dtype=np.int64)
    o = df["open"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    atr = df["atr_pct"].to_numpy(dtype=float)
    moon = df["moon"].to_numpy(dtype=float)
    n = len(df)
    out: dict[str, list[dict[str, Any]]] = {k: [] for k in masks}
    for variant, mask in masks.items():
        for i in base.dedup_indices(mask, ts):
            rec = base.forward_record(i, o, h, l, c, atr, n)
            if rec is None:
                continue
            e = i + 1
            base_vals: dict[str, list[float]] = {f"ret{hrs}": [] for hrs in base.HORIZONS}
            for hrs in base.HORIZONS:
                base_vals[f"ret{hrs}_atr"] = []
            for key in ("mfe", "mae", "mfe_atr", "mae_atr"):
                base_vals[key] = []
            for j in base.random_indices(rng, e, n):
                br = base.forward_record(j - 1, o, h, l, c, atr, n)
                if br is None:
                    continue
                for key in base_vals:
                    base_vals[key].append(br[key])
            item: dict[str, Any] = {
                "symbol": sym,
                "variant": variant,
                "signal_ts": int(ts[i]),
                "signal_close_ts": int(ts[i]) + base.BAR_MS,
                "entry_ts": int(ts[e]),
                "entry_price": rec["entry_price"],
                "atr_pct": rec["atr_pct"],
                "split": "train" if int(ts[e]) < split_ts else "test",
                "moon": float(moon[i]),
                "n_base": len(base_vals.get("ret8", [])),
            }
            for key in (
                "ret1", "ret2", "ret4", "ret8",
                "ret1_atr", "ret2_atr", "ret4_atr", "ret8_atr",
                "mfe", "mae", "mfe_atr", "mae_atr",
            ):
                item[key] = rec[key]
                item[f"base_{key}"] = (
                    float(np.mean(base_vals[key])) if base_vals[key] else float("nan")
                )
            out[variant].append(item)
    return out


def mann_whitney(a: list[dict[str, Any]], b: list[dict[str, Any]], key: str = "ret8") -> dict[str, Any]:
    va = np.array([r[key] for r in a], dtype=float)
    vb = np.array([r[key] for r in b], dtype=float)
    va = va[np.isfinite(va)]
    vb = vb[np.isfinite(vb)]
    if len(va) < 8 or len(vb) < 8 or scipy_stats is None:
        return {"n_high": len(va), "n_low": len(vb), "p_value": None, "diff_mean_pct": None}
    p = float(scipy_stats.mannwhitneyu(va, vb, alternative="two-sided").pvalue)
    return {
        "n_high": len(va),
        "n_low": len(vb),
        "high_mean_pct": float(va.mean()),
        "low_mean_pct": float(vb.mean()),
        "high_median_pct": float(np.median(va)),
        "low_median_pct": float(np.median(vb)),
        "diff_mean_pct": float(va.mean() - vb.mean()),
        "p_value": p,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Moon Score v2 evaluation (research only)")
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--symbols", type=str, default=None)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    universe = [str(s) for s in json.loads(base.UNIVERSE.read_text())["symbols"]]
    if args.symbols:
        wanted = {s.strip().upper() for s in args.symbols.split(",") if s.strip()}
        universe = [s for s in universe if s in wanted]
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - args.days * base.DAY_MS
    split_ts = start_ms + int(0.7 * (now_ms - start_ms))
    base.log(
        f"v2 universe={len(universe)} days={args.days} "
        f"start={base._fmt_ts(start_ms)} split={base._fmt_ts(split_ts)} end={base._fmt_ts(now_ms)}"
    )
    base.log("v2 specification: EMA12/48 pressure, R=V/EMA20, 7d percentiles, 40->75 breakout")

    rng = np.random.default_rng(args.seed)
    all_records: dict[str, list[dict[str, Any]]] = {
        k: [] for k in ("A", "B", "C", "D", "FlatHigh", "FlatLow")
    }
    used = 0
    skipped = 0
    for k, sym in enumerate(universe, 1):
        rows = base.load_symbol_rows(sym, start_ms)
        if not rows or len(rows) < base.PCT_WINDOW + 120:
            skipped += 1
            continue
        df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
        df = df[df["ts"] >= start_ms - base.DAY_MS].reset_index(drop=True)
        if len(df) < base.PCT_WINDOW + 120:
            skipped += 1
            continue
        try:
            df = prepare_symbol_v2(df)
        except Exception as exc:  # noqa: BLE001
            base.log(f"prepare error {sym}: {exc}")
            skipped += 1
            continue
        if not np.isfinite(df["moon"].to_numpy(dtype=float)).any():
            skipped += 1
            continue
        used += 1
        sigs = collect_v2(sym, df, split_ts, rng)
        for variant in all_records:
            all_records[variant].extend(sigs.get(variant, []))
        if k % 50 == 0:
            base.log(f"processed {k}/{len(universe)} symbols (used={used} skipped={skipped})")

    base.log(f"symbols used={used} skipped={skipped}")
    train_days = (split_ts - start_ms) / base.DAY_MS
    test_days = (now_ms - split_ts) / base.DAY_MS
    report: dict[str, Any] = {
        "generated_utc": base._utc(now_ms),
        "spec": "Moon v2 pre-registered: EMA12/48 pressure, R=V/EMA20, 7d percentiles, breakout 40->75",
        "test_note": "same 70/30 test window as moon_eval.py; second look, exploratory",
        "days": args.days,
        "universe": len(universe),
        "symbols_used": used,
        "symbols_skipped": skipped,
        "start": base._fmt_ts(start_ms),
        "split": base._fmt_ts(split_ts),
        "end": base._fmt_ts(now_ms),
        "train_days": round(train_days, 2),
        "test_days": round(test_days, 2),
        "fee_pct": base.FEE_PCT,
        "params": {
            "anchor": ANCHOR_LEVEL,
            "dip": DIP_LEVEL,
            "dip_bars": DIP_BARS,
            "spike_R": SPIKE_R,
            "squeeze_pS": SQUEEZE_LEVEL,
            "corr_max": CORR_MAX,
            "flat_ret_percentile": FLAT_RET_PCT,
        },
        "variants": {},
        "flat_filter": {},
        "strategy": {},
    }

    base.log("\n=== Moon v2: train/test ===")
    for variant in VARIANTS:
        recs = all_records[variant]
        train = [r for r in recs if r["split"] == "train"]
        test = [r for r in recs if r["split"] == "test"]
        agg_all = base.aggregate(recs, train_days + test_days)
        agg_train = base.aggregate(train, train_days)
        agg_test = base.aggregate(test, test_days)
        report["variants"][variant] = {"all": agg_all, "train": agg_train, "test": agg_test}
        base.log(base.stat_line(f"{variant} all", agg_all))
        base.log(base.stat_line(f"{variant} train", agg_train))
        base.log(base.stat_line(f"{variant} test", agg_test))
        for h in base.HORIZONS:
            tr = agg_train.get(f"ret{h}") or {}
            te = agg_test.get(f"ret{h}") or {}
            base.log(
                f"  {h}h: train {tr.get('mean_pct', float('nan')):+.3f}% / "
                f"{tr.get('mean_atr', float('nan')):+.2f} ATR diff "
                f"{tr.get('diff_mean_pct', float('nan')):+.3f}% p="
                f"{tr.get('p_value') if tr.get('p_value') is not None else 'nan'} | test "
                f"{te.get('mean_pct', float('nan')):+.3f}% / "
                f"{te.get('mean_atr', float('nan')):+.2f} ATR diff "
                f"{te.get('diff_mean_pct', float('nan')):+.3f}% p="
                f"{te.get('p_value') if te.get('p_value') is not None else 'nan'}"
            )
        mfe = agg_test.get("mfe", {})
        mae = agg_test.get("mae", {})
        base.log(f"  test MFE8h={mfe.get('mean', float('nan')):+.3f}% MAE8h={mae.get('mean', float('nan')):+.3f}%")

    base.log("\n=== Flat filter (top-10% 1h price rise) ===")
    for split in ("train", "test"):
        high = [r for r in all_records["FlatHigh"] if r["split"] == split]
        low = [r for r in all_records["FlatLow"] if r["split"] == split]
        days = train_days if split == "train" else test_days
        hi = base.aggregate(high, days)
        lo = base.aggregate(low, days)
        cmp8 = mann_whitney(high, low, "ret8")
        report["flat_filter"][split] = {"high": hi, "low": lo, "high_vs_low_8h": cmp8}
        if hi.get("n") and lo.get("n"):
            base.log(
                f"{split:<5} high n={hi['n']:<5} /day={hi['per_day']:<5} "
                f"8h={hi['ret8']['mean_pct']:+.3f}% | low n={lo['n']:<5} /day={lo['per_day']:<5} "
                f"8h={lo['ret8']['mean_pct']:+.3f}% | high-low={cmp8['diff_mean_pct']:+.3f}% "
                f"p={cmp8['p_value'] if cmp8['p_value'] is not None else 'nan'}"
            )

    base.log("\n=== Strategy 2xATR stop / 3xATR TP / 8h timeout ===")
    for variant in VARIANTS:
        tr = report["variants"][variant]["train"].get("ret8") or {}
        p = tr.get("p_value")
        diff = tr.get("diff_mean_pct")
        positive = bool(diff is not None and diff > 0)
        if p is None or p >= base.BONFERRONI_P or not positive:
            report["strategy"][variant] = {
                "skipped": "train advantage not significant/positive",
                "train_p": p,
                "train_diff_pct": diff,
            }
            base.log(
                f"{variant}: skipped, train p={p if p is not None else 'nan'}, "
                f"diff={diff if diff is not None else float('nan'):+.3f}% "
                f"(need p<{base.BONFERRONI_P} and diff>0)"
            )
            continue
        train_recs = [r for r in all_records[variant] if r["split"] == "train"]
        test_recs = [r for r in all_records[variant] if r["split"] == "test"]
        by_symbol: dict[str, list[dict[str, Any]]] = {}
        for r in train_recs + test_recs:
            by_symbol.setdefault(r["symbol"], []).append(r)
        sim_train: list[dict[str, Any]] = []
        sim_test: list[dict[str, Any]] = []
        for sym, recs in by_symbol.items():
            rows = base.load_symbol_rows(sym, start_ms)
            if not rows:
                continue
            sdf = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
            sdf = sdf[sdf["ts"] >= start_ms - base.DAY_MS].reset_index(drop=True)
            sdf = prepare_symbol_v2(sdf)
            tr_sim = base.simulate_exit([r for r in recs if r["split"] == "train"], sdf)
            te_sim = base.simulate_exit([r for r in recs if r["split"] == "test"], sdf)
            if tr_sim.get("n"):
                sim_train.append(tr_sim)
            if te_sim.get("n"):
                sim_test.append(te_sim)

        def merge(parts: list[dict[str, Any]]) -> dict[str, Any]:
            n = sum(p["n"] for p in parts)
            if not n:
                return {"n": 0}
            return {
                "n": n,
                "mean_net_pct": sum(p["mean_net_pct"] * p["n"] for p in parts) / n,
                "sum_net_pct": sum(p["sum_net_pct"] for p in parts),
                "win_rate": sum(p["win_rate"] * p["n"] for p in parts) / n,
                "tp_rate": sum(p["tp_rate"] * p["n"] for p in parts) / n,
                "sl_rate": sum(p["sl_rate"] * p["n"] for p in parts) / n,
                "timeout_rate": sum(p["timeout_rate"] * p["n"] for p in parts) / n,
            }

        report["strategy"][variant] = {
            "train_p": p,
            "train": merge(sim_train),
            "test": merge(sim_test),
        }
        for split, merged in (("train", merge(sim_train)), ("test", merge(sim_test))):
            if merged.get("n"):
                base.log(
                    f"{variant} {split:<5} n={merged['n']:<5} "
                    f"mean_net={merged['mean_net_pct']:+.3f}% "
                    f"sum={merged['sum_net_pct']:+.2f}% win={merged['win_rate']*100:.1f}% "
                    f"TP/SL/TO={merged['tp_rate']*100:.1f}/{merged['sl_rate']*100:.1f}/"
                    f"{merged['timeout_rate']*100:.1f}%"
                )

    REPORT_JSON.parent.mkdir(parents=True, exist_ok=True)
    REPORT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    base.log(f"\nreport -> {REPORT_JSON}")

    a_test = report["variants"]["A"]["test"]
    r8 = a_test.get("ret8") or {}
    p8 = r8.get("p_value")
    base.log(
        f"\nRESULT v2 A test: n={a_test.get('n', 0)} ({a_test.get('per_day')}/day), "
        f"8h mean {r8.get('mean_pct', float('nan')):+.3f}%, "
        f"base diff {r8.get('diff_mean_pct', float('nan')):+.3f}%, "
        f"p={p8 if p8 is not None else 'nan'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
