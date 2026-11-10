#!/usr/bin/env python3
"""Moon v2 variant A (scalp) live shadow runner. Research only, no orders.

What it does
------------
* Builds the same daily pool as ``moon_daily_pool_eval.py``: for UTC day D,
  the pool is the top-N crypto symbols by quote turnover over the previous
  completed UTC day (daily klines, D-1). Pool uses no future data.
* Keeps a rolling 5m bar cache per pool symbol and applies the *exact*
  ``moon_eval_v2`` variant A mask (moon >= 75 after a <= 40 dip in 36 bars).
* On a signal, opens a shadow trade at the open of the next 5m bar (the
  forming bar at detection time) and simulates the fixed scalp exit:
  TP 2*ATR14, SL 1*ATR14, 1h timeout, fee 0.11% per round trip, stop wins
  when TP and SL are touched in the same bar.
* Appends every signal/exit to ``logs/moon_scalp_shadow.jsonl`` and keeps a
  running report with the same fields the backtest reports.
* Optional ATR floor on the stop (``--sl-floor``/``--floor-mode``): the stop
  distance becomes max(floor, sl*ATR) so a dead-flat symbol cannot get a stop
  inside the fee. Off by default: the running series stays comparable.

Why: the backtest says scalp A test mean is about -0.126% (diff -0.007%,
p=1.7e-5, win 32.6%). This runner checks whether live quotes reproduce it
before any order path is built.

Usage
-----
    python3 tools/moon_scalp_live.py --once       # one 5m tick
    python3 tools/moon_scalp_live.py --loop       # continuous daemon
    python3 tools/moon_scalp_live.py --status     # state + report summary
    python3 tools/moon_scalp_live.py --rebuild-pool
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import moon_eval as base  # noqa: E402
import moon_eval_v2 as v2  # noqa: E402
from moon_exit_eval import simulate  # noqa: E402

API = "https://api.bybit.com"
CATEGORY = "linear"
BAR_MS = 300_000
DAY_MS = 86_400_000
HOUR_MS = 3_600_000
HOLD_BARS = 12
DEDUP_MS = 6 * HOUR_MS
MIN_BARS = base.PCT_WINDOW + 120
BACKFILL_BARS = base.PCT_WINDOW + 240

ROOT = base.ROOT
STATE_DIR = ROOT / "data" / "moon_shadow"
BARS_DIR = STATE_DIR / "bars"
STATE_FILE = STATE_DIR / "state.json"
POOL_FILE = STATE_DIR / "pool.json"
EVENTS = ROOT / "logs" / "moon_scalp_shadow.jsonl"
REPORT = ROOT / "logs" / "moon_scalp_shadow_report.json"
REFERENCE_TEST_MEAN = -0.126

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "moon-scalp-shadow/1.0"})


# ── time / logging ────────────────────────────────────────────────────────────


def kyiv(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=base.KYIV).strftime(
        "%Y-%m-%d %H:%M:%S %Z"
    )


def utc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S UTC"
    )


def log(msg: str) -> None:
    now = int(time.time() * 1000)
    print(f"[{kyiv(now)} / {utc(now)}] {msg}", flush=True)


# ── Bybit public REST ─────────────────────────────────────────────────────────


def api_get(path: str, params: dict[str, Any], retries: int = 3) -> dict[str, Any]:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            r = SESSION.get(f"{API}{path}", params=params, timeout=10)
            r.raise_for_status()
            payload = r.json()
            if payload.get("retCode") != 0:
                raise RuntimeError(f"bybit retCode={payload.get('retCode')} {payload.get('retMsg')}")
            return payload
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"{path} {params}: {last}")


def fetch_kline(sym: str, interval: str, limit: int, end_ms: int | None = None) -> list[list[Any]]:
    params: dict[str, Any] = {
        "category": CATEGORY,
        "symbol": sym,
        "interval": interval,
        "limit": min(limit, 1000),
    }
    if end_ms is not None:
        params["end"] = int(end_ms)
    rows = api_get("/v5/market/kline", params)["result"]["list"]
    out = [
        [int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])]
        for r in rows
    ]
    out.sort(key=lambda r: r[0])
    return out


# ── bar cache ─────────────────────────────────────────────────────────────────


def bars_path(sym: str) -> Path:
    return BARS_DIR / f"{sym}.jsonl"


def load_bars(sym: str) -> list[list[Any]]:
    p = bars_path(sym)
    if not p.exists():
        return []
    rows: list[list[Any]] = []
    with p.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def save_bars(sym: str, rows: list[list[Any]]) -> None:
    p = bars_path(sym)
    tmp = p.with_suffix(".tmp")
    with tmp.open("w") as fh:
        for r in rows:
            fh.write(json.dumps(r, separators=(",", ":")) + "\n")
    os.replace(tmp, p)


def append_bars(sym: str, new: list[list[Any]]) -> list[list[Any]]:
    rows = load_bars(sym)
    seen = {int(r[0]) for r in rows}
    added = 0
    for r in new:
        if int(r[0]) in seen:
            continue
        rows.append(r)
        seen.add(int(r[0]))
        added += 1
    rows.sort(key=lambda r: r[0])
    if added:
        save_bars(sym, rows)
    return rows


def backfill(sym: str, now_ms: int) -> list[list[Any]]:
    """Seed the cache from the local eval cache, then fill the gap from REST."""
    rows = load_bars(sym)
    if len(rows) < MIN_BARS:
        start_ms = now_ms - 8 * DAY_MS
        cached = base.load_symbol_rows(sym, start_ms) or []
        if cached:
            rows = append_bars(sym, cached)
    need_since = rows[-1][0] + BAR_MS if rows else now_ms - 8 * DAY_MS
    if need_since < now_ms - BAR_MS:
        gap = int((now_ms - need_since) / BAR_MS) + 2
        fetched: list[list[Any]] = []
        cursor = now_ms
        while gap > 0 and cursor > need_since:
            chunk = fetch_kline(sym, "5", min(gap, 1000), cursor)
            if not chunk:
                break
            fetched = chunk + fetched
            cursor = chunk[0][0] - 1
            gap -= len(chunk)
            time.sleep(0.12)
        rows = append_bars(sym, fetched)
    return rows


def drop_forming(rows: list[list[Any]], now_ms: int) -> list[list[Any]]:
    cutoff = (now_ms // BAR_MS) * BAR_MS
    return [r for r in rows if int(r[0]) < cutoff]


# ── pool ──────────────────────────────────────────────────────────────────────


def crypto_universe(symbols: list[str]) -> list[str]:
    try:
        import live_screener_midcap as ls

        instr = ls.fetch_bybit_instruments()
        bad = {"stock", "ETF", "commodity", "forex"}
        return [s for s in symbols if instr.get(s, {}).get("symbolType") not in bad]
    except Exception as exc:  # noqa: BLE001
        log(f"crypto filter unavailable ({exc}); using full universe")
        return symbols


def prev_utc_day_start(now_ms: int) -> int:
    today = (now_ms // DAY_MS) * DAY_MS
    return today - DAY_MS


def build_pool(universe: list[str], pool_size: int, now_ms: int) -> dict[str, Any]:
    day_start = prev_utc_day_start(now_ms)
    day_str = datetime.fromtimestamp(day_start / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    turnover: dict[str, float] = {}
    for k, sym in enumerate(universe, 1):
        try:
            rows = fetch_kline(sym, "D", 3, day_start + DAY_MS)
        except Exception:  # noqa: BLE001
            continue
        for r in rows:
            if int(r[0]) == day_start:
                turnover[sym] = float(r[5]) * float(r[4])
                break
        if k % 50 == 0:
            log(f"pool: turnover {k}/{len(universe)} (used={len(turnover)})")
        time.sleep(0.12)
    ranked = sorted(turnover.items(), key=lambda kv: kv[1], reverse=True)
    members = [s for s, _ in ranked[:pool_size]]
    payload = {
        "day": day_str,
        "built_kyiv": kyiv(now_ms),
        "built_utc": utc(now_ms),
        "pool_size": pool_size,
        "ranked": len(ranked),
        "members": members,
        "turnover_usdt": {s: round(v, 2) for s, v in ranked[:pool_size]},
    }
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    POOL_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    log(f"pool {day_str}: {len(members)}/{len(ranked)} symbols")
    return payload


def ensure_pool(universe: list[str], pool_size: int, now_ms: int, force: bool = False) -> dict[str, Any]:
    day_str = datetime.fromtimestamp(prev_utc_day_start(now_ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    if not force and POOL_FILE.exists():
        try:
            old = json.loads(POOL_FILE.read_text())
            if old.get("day") == day_str and old.get("pool_size") == pool_size:
                return old
        except Exception:  # noqa: BLE001
            pass
    return build_pool(universe, pool_size, now_ms)


# ── exit distances (ATR floor) ────────────────────────────────────────────────


def exit_dists(atr_pct: float, args: argparse.Namespace) -> tuple[float, float] | None:
    """TP/SL distances in % of price for a fresh trade.

    Without ``--sl-floor`` this is exactly ``tp*ATR`` / ``sl*ATR``. With a floor:
      mode "sl"   SL = max(floor, sl*ATR), TP stays tp*ATR
      mode "both" k  = max(floor, ATR), TP = tp*k, SL = sl*k
      mode "skip" no trade at all when ATR < floor
    Returns None only in "skip" mode, meaning the signal is not tradable.
    """
    floor = float(getattr(args, "sl_floor", 0.0) or 0.0)
    if floor <= 0:
        return args.tp * atr_pct, args.sl * atr_pct
    mode = getattr(args, "floor_mode", "sl")
    if mode == "skip":
        if atr_pct < floor:
            return None
        return args.tp * atr_pct, args.sl * atr_pct
    if mode == "both":
        k = max(floor, atr_pct)
        return args.tp * k, args.sl * k
    return args.tp * atr_pct, max(floor, args.sl * atr_pct)


# ── state ─────────────────────────────────────────────────────────────────────



def load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:  # noqa: BLE001
            pass
    return {"last_eval_ts": {}, "last_signal_ts": {}, "open_trades": {}, "closed": 0}


def save_state(state: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    os.replace(tmp, STATE_FILE)


def journal(kind: str, **fields: Any) -> None:
    EVENTS.parent.mkdir(parents=True, exist_ok=True)
    rec = {"kind": kind, "ts": int(time.time() * 1000), **fields}
    with EVENTS.open("a") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ── signals ───────────────────────────────────────────────────────────────────


def variant_a_signal(sym: str, rows: list[list[Any]]) -> dict[str, Any] | None:
    if len(rows) < MIN_BARS:
        return None
    raw = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    try:
        df = v2.prepare_symbol_v2(raw)
    except Exception as exc:  # noqa: BLE001
        log(f"{sym}: prepare error {exc}")
        return None
    mask = v2.signal_masks_v2(df)["A"]
    if not bool(mask[-1]):
        return None
    atr_pct = float(df["atr_pct"].iloc[-1])
    if not np.isfinite(atr_pct) or atr_pct <= 0:
        return None
    return {
        "symbol": sym,
        "signal_ts": int(df["ts"].iloc[-1]),
        "moon": round(float(df["moon"].iloc[-1]), 2),
        "pressure": round(float(df["pressure"].iloc[-1]), 4),
        "burst": round(float(df["burst"].iloc[-1]), 3),
        "compression": round(float(df["compression"].iloc[-1]), 3),
        "atr_pct": round(atr_pct, 4),
    }


def entry_from_forming(sym: str, signal_ts: int) -> tuple[int, float] | None:
    rows = fetch_kline(sym, "5", 2)
    if not rows:
        return None
    forming = rows[-1]
    if int(forming[0]) != signal_ts + BAR_MS:
        return None
    return int(forming[0]), float(forming[1])


# ── exits ─────────────────────────────────────────────────────────────────────


def resolve_trade(trade: dict[str, Any], rows: list[list[Any]], tp: float, sl: float) -> dict[str, Any] | None:
    """Resolve as soon as TP/SL prints; timeout only when the full window closed."""
    idx = next((i for i, r in enumerate(rows) if int(r[0]) == trade["entry_ts"]), None)
    if idx is None:
        return None
    entry = float(trade["entry"])
    atr = float(trade["atr_pct"])
    if entry <= 0 or not np.isfinite(atr) or atr <= 0:
        return None
    tp_dist = float(trade.get("tp_pct", tp * atr))
    sl_dist = float(trade.get("sl_pct", sl * atr))
    tp_px = entry * (1.0 + tp_dist / 100.0)
    sl_px = entry * (1.0 - sl_dist / 100.0)
    window = rows[idx: idx + HOLD_BARS]
    for r in window:
        if float(r[3]) <= sl_px:
            return {
                "exit_ts": int(r[0]),
                "exit_kyiv": kyiv(int(r[0])),
                "exit_price": round(sl_px, 8),
                "net_pct": round((sl_px / entry - 1.0) * 100.0 - trade["fee_pct"], 4),
                "reason": "sl",
            }
        if float(r[2]) >= tp_px:
            return {
                "exit_ts": int(r[0]),
                "exit_kyiv": kyiv(int(r[0])),
                "exit_price": round(tp_px, 8),
                "net_pct": round((tp_px / entry - 1.0) * 100.0 - trade["fee_pct"], 4),
                "reason": "tp",
            }
    if len(window) < HOLD_BARS:
        return None
    last = window[-1]
    return {
        "exit_ts": int(last[0]),
        "exit_kyiv": kyiv(int(last[0])),
        "exit_price": round(float(last[4]), 8),
        "net_pct": round((float(last[4]) / entry - 1.0) * 100.0 - trade["fee_pct"], 4),
        "reason": "timeout",
    }


# ── tick ──────────────────────────────────────────────────────────────────────


def tick(args: argparse.Namespace) -> None:
    now_ms = int(time.time() * 1000)
    state = load_state()

    universe = [str(s) for s in json.loads(base.UNIVERSE.read_text())["symbols"]]
    if args.symbols:
        wanted = {s.strip().upper() for s in args.symbols.split(",") if s.strip()}
        universe = [s for s in universe if s in wanted]
    if args.crypto_only:
        universe = crypto_universe(universe)

    pool = ensure_pool(universe, args.pool_size, now_ms, force=args.rebuild_pool)
    members: list[str] = pool["members"]
    evaluated = 0
    new_signals = 0

    for k, sym in enumerate(members, 1):
        try:
            rows = backfill(sym, now_ms)
        except Exception as exc:  # noqa: BLE001
            log(f"{sym}: backfill failed {exc}")
            continue
        rows = drop_forming(rows, now_ms)
        if len(rows) < MIN_BARS:
            continue

        trade = state["open_trades"].get(sym)
        if trade:
            res = resolve_trade(trade, rows, args.tp, args.sl)
            if res:
                journal("shadow_exit", **{**trade, **res})
                state["open_trades"].pop(sym, None)
                state["closed"] = int(state.get("closed", 0)) + 1
                log(
                    f"EXIT {sym} {res['reason']:<7} net={res['net_pct']:+.3f}% "
                    f"entry={trade['entry']:.6g} atr={trade['atr_pct']:.2f}%"
                )

        last_eval = int(state["last_eval_ts"].get(sym, 0))
        if int(rows[-1][0]) <= last_eval:
            continue
        state["last_eval_ts"][sym] = int(rows[-1][0])
        evaluated += 1

        sig = variant_a_signal(sym, rows)
        if not sig:
            continue
        last_sig = int(state["last_signal_ts"].get(sym, 0))
        if sig["signal_ts"] - last_sig < DEDUP_MS:
            continue
        if sym in state["open_trades"]:
            continue
        if f"{sym}:{sig['signal_ts'] + BAR_MS}" in state.get("seen_trade_ids", ()):
            continue
        entry = entry_from_forming(sym, sig["signal_ts"])
        if entry is None:
            log(f"{sym}: signal at {kyiv(sig['signal_ts'])} but next bar open missing")
            continue
        entry_ts, entry_px = entry
        atr = sig["atr_pct"]
        dists = exit_dists(atr, args)
        if dists is None:
            journal(
                "floor_skip",
                symbol=sym,
                signal_ts=sig["signal_ts"],
                signal_kyiv=kyiv(sig["signal_ts"]),
                atr_pct=atr,
                moon=sig["moon"],
                sl_floor_pct=float(args.sl_floor),
                floor_mode=args.floor_mode,
            )
            log(f"SKIP {sym} atr={atr:.2f}% < floor={args.sl_floor:.2f}% (skip mode)")
            continue
        tp_dist, sl_dist = dists
        trade = {
            "trade_id": f"{sym}:{entry_ts}",
            "symbol": sym,
            "signal_ts": sig["signal_ts"],
            "signal_kyiv": kyiv(sig["signal_ts"]),
            "entry_ts": entry_ts,
            "entry_kyiv": kyiv(entry_ts),
            "entry": round(entry_px, 8),
            "atr_pct": atr,
            "tp_pct": round(tp_dist, 4),
            "sl_pct": round(sl_dist, 4),
            "fee_pct": args.fee,
            "sl_floor_pct": float(getattr(args, "sl_floor", 0.0) or 0.0),
            "floor_mode": getattr(args, "floor_mode", "sl"),
            "moon": sig["moon"],
        }
        state["open_trades"][sym] = trade
        state["last_signal_ts"][sym] = sig["signal_ts"]
        state.setdefault("seen_trade_ids", [])
        state["seen_trade_ids"] = (state["seen_trade_ids"] + [trade["trade_id"]])[-2000:]
        journal("shadow_signal", **trade)
        new_signals += 1
        log(
            f"SIGNAL {sym} moon={sig['moon']} atr={atr:.2f}% "
            f"entry={entry_px:.6g} tp={trade['tp_pct']:.2f}% sl={trade['sl_pct']:.2f}%"
        )
        if k % 25 == 0:
            save_state(state)

    # Open trades on symbols that dropped out of today's pool still need exits.
    for sym in [s for s in state["open_trades"] if s not in set(members)]:
        trade = state["open_trades"][sym]
        try:
            rows = drop_forming(backfill(sym, now_ms), now_ms)
        except Exception as exc:  # noqa: BLE001
            log(f"{sym}: orphan backfill failed {exc}")
            continue
        res = resolve_trade(trade, rows, args.tp, args.sl)
        if res:
            journal("shadow_exit", **{**trade, **res})
            state["open_trades"].pop(sym, None)
            state["closed"] = int(state.get("closed", 0)) + 1
            log(f"EXIT {sym} {res['reason']:<7} net={res['net_pct']:+.3f}% (orphan)")

    save_state(state)
    log(
        f"tick: pool={len(members)} evaluated={evaluated} new_signals={new_signals} "
        f"open={len(state['open_trades'])} closed={state.get('closed', 0)}"
    )
    write_report(args)


# ── report ────────────────────────────────────────────────────────────────────


def read_events() -> list[dict[str, Any]]:
    if not EVENTS.exists():
        return []
    out: list[dict[str, Any]] = []
    with EVENTS.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def random_baseline(trade: dict[str, Any], rows: list[list[Any]], tp: float, sl: float, fee: float) -> float | None:
    idx = next((i for i, r in enumerate(rows) if int(r[0]) == trade["entry_ts"]), None)
    if idx is None:
        return None
    o = np.array([r[1] for r in rows], dtype=float)
    hi = np.array([r[2] for r in rows], dtype=float)
    lo = np.array([r[3] for r in rows], dtype=float)
    cl = np.array([r[4] for r in rows], dtype=float)
    atr = v2.prepare_symbol_v2(
        pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    )["atr_pct"].to_numpy(dtype=float)
    rng = np.random.default_rng(idx)
    nets: list[float] = []
    jlo = max(0, idx - base.RANDOM_SPAN_BARS)
    jhi = min(len(rows) - HOLD_BARS, idx + base.RANDOM_SPAN_BARS)
    if jhi < jlo:
        return None
    for j in rng.integers(jlo, jhi + 1, size=base.RANDOM_TRIES):
        rr = simulate(o, hi, lo, cl, int(j), float(atr[max(0, int(j) - 1)]), tp, sl, HOLD_BARS, fee)
        if rr is not None:
            nets.append(rr[0])
    return float(np.mean(nets)) if nets else None


def write_report(args: argparse.Namespace) -> dict[str, Any]:
    events = read_events()
    signals = [e for e in events if e.get("kind") == "shadow_signal"]
    exits = [e for e in events if e.get("kind") == "shadow_exit"]
    nets = np.array([e["net_pct"] for e in exits], dtype=float)
    reasons = {k: sum(1 for e in exits if e["reason"] == k) for k in ("tp", "sl", "timeout")}

    diffs: list[float] = []
    for e in exits:
        rows = drop_forming(load_bars(e["symbol"]), int(time.time() * 1000))
        b = random_baseline(e, rows, args.tp, args.sl, args.fee)
        if b is not None:
            diffs.append(e["net_pct"] - b)
    diff_arr = np.array(diffs, dtype=float)

    span_days = None
    if exits:
        first = min(e["entry_ts"] for e in exits)
        span_days = max((int(time.time() * 1000) - first) / DAY_MS, 1e-9)

    n = len(nets)
    report = {
        "generated_kyiv": kyiv(int(time.time() * 1000)),
        "generated_utc": utc(int(time.time() * 1000)),
        "mode": "shadow (no orders)",
        "signal": "moon_eval_v2 variant A",
        "exit": {
            "tp_mult_atr": args.tp,
            "sl_mult_atr": args.sl,
            "hold_hours": HOLD_BARS / 12,
            "fee_pct": args.fee,
            "entry": "next 5m open",
            "stop_priority": True,
            "sl_floor_pct": float(getattr(args, "sl_floor", 0.0) or 0.0),
            "floor_mode": getattr(args, "floor_mode", "sl"),
        },
        "signals": len(signals),
        "open_trades": len(load_state()["open_trades"]),
        "closed_trades": n,
        "span_days": round(span_days, 3) if span_days else None,
        "stats": None,
        "reference_backtest": {
            "variant": "A / scalp 2x1x1h / daily crypto pool",
            "test_mean_net_pct": REFERENCE_TEST_MEAN,
            "test_win_rate": 0.326,
            "test_diff_pct": -0.007,
            "test_p_value": 1.69e-05,
        },
    }
    if n:
        wins = nets[nets > 0]
        losses = -nets[nets < 0]
        report["stats"] = {
            "n": n,
            "per_day": round(n / span_days, 3) if span_days else None,
            "mean_net_pct": round(float(nets.mean()), 4),
            "median_net_pct": round(float(np.median(nets)), 4),
            "win_rate": round(float((nets > 0).mean()), 4),
            "sum_net_pct": round(float(nets.sum()), 3),
            "pf": round(float(wins.sum() / losses.sum()), 3) if losses.sum() > 0 else None,
            "tp_rate": round(reasons["tp"] / n, 4),
            "sl_rate": round(reasons["sl"] / n, 4),
            "timeout_rate": round(reasons["timeout"] / n, 4),
            "diff_vs_random_pct": round(float(diff_arr.mean()), 4) if diff_arr.size else None,
            "reproduces_reference": bool(n >= 50 and abs(float(nets.mean()) - REFERENCE_TEST_MEAN) <= 0.06),
        }
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    return report


def print_status(args: argparse.Namespace) -> None:
    state = load_state()
    pool = json.loads(POOL_FILE.read_text()) if POOL_FILE.exists() else {}
    report = json.loads(REPORT.read_text()) if REPORT.exists() else {}
    log(f"pool day={pool.get('day')} members={len(pool.get('members', []))}")
    log(f"open_trades={len(state.get('open_trades', {}))} closed={state.get('closed', 0)}")
    if report:
        log(f"signals={report.get('signals')} closed={report.get('closed_trades')}")
        log(f"stats={json.dumps(report.get('stats'), ensure_ascii=False)}")


# ── cli ───────────────────────────────────────────────────────────────────────


def main() -> int:
    ap = argparse.ArgumentParser(description="Moon scalp A live shadow (research only)")
    ap.add_argument("--once", action="store_true", help="run one 5m tick")
    ap.add_argument("--loop", action="store_true", help="run continuously")
    ap.add_argument("--status", action="store_true", help="print state and report")
    ap.add_argument("--rebuild-pool", action="store_true", help="force pool rebuild")
    ap.add_argument("--backfill-only", action="store_true", help="seed caches and exit")
    ap.add_argument("--pool-size", type=int, default=100)
    ap.add_argument("--tp", type=float, default=2.0)
    ap.add_argument("--sl", type=float, default=1.0)
    ap.add_argument("--fee", type=float, default=base.FEE_PCT)
    ap.add_argument("--sl-floor", type=float, default=0.0,
                    help="minimum SL distance in %% of price (0 = off); 0.55 = 5x the 0.11%% fee")
    ap.add_argument("--floor-mode", choices=("sl", "both", "skip"), default="sl",
                    help="sl: floor the stop; both: floor scales TP too; skip: drop trades below floor")
    ap.add_argument("--symbols", type=str, default=None)
    ap.add_argument("--no-crypto-filter", action="store_true")
    ap.add_argument("--poll-sec", type=int, default=60)
    args = ap.parse_args()
    args.crypto_only = not args.no_crypto_filter

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    BARS_DIR.mkdir(parents=True, exist_ok=True)

    if args.status:
        print_status(args)
        return 0

    if args.backfill_only:
        now_ms = int(time.time() * 1000)
        universe = [str(s) for s in json.loads(base.UNIVERSE.read_text())["symbols"]]
        if args.crypto_only:
            universe = crypto_universe(universe)
        pool = ensure_pool(universe, args.pool_size, now_ms, force=True)
        for k, sym in enumerate(pool["members"], 1):
            try:
                rows = backfill(sym, now_ms)
                log(f"backfill {k}/{len(pool['members'])} {sym}: {len(rows)} bars")
            except Exception as exc:  # noqa: BLE001
                log(f"{sym}: backfill failed {exc}")
        return 0

    if args.once:
        tick(args)
        return 0

    if args.loop:
        log("moon scalp shadow loop started")
        while True:
            try:
                tick(args)
            except Exception as exc:  # noqa: BLE001
                log(f"tick failed: {exc}")
            now_ms = int(time.time() * 1000)
            next_bar = ((now_ms // BAR_MS) + 1) * BAR_MS
            sleep_ms = next_bar - now_ms + 15_000
            time.sleep(max(5, min(sleep_ms, args.poll_sec * 1000) / 1000))

    ap.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
