#!/usr/bin/env python3
"""Shadow-раннер лучшей ячейки сетки: живые котировки, без ордеров.

Правила (та же кодовая база, что у бэктеста — ``screener_compare._candidates``):

* сигнал: UHLO(10) на 1m + UHLO(30) на 15m, corner-guard и extreme-guard
  по двум предыдущим барам;
* фильтры: NATR(14) 0.9–1.5, volume_ratio(20) >= 2.0, cooldown 300 s;
* выход: TP 2.0 × ATR(14), SL 2.0 × ATR, таймаут 60 минутных баров,
  стоп приоритетнее тейка внутри бара, комиссия 0.11% round-trip.

Данные — REST Bybit v5 (``kline``), только закрытые бары. Один такт = 60 с:
догрузка 1m-баров, раз в 15 минут — 15m-баров, разрешение открытых сделок
и проверка нового сигнала на последнем закрытом баре.

Состояние и журнал:
    data/screener_shadow/state.json   — сделки и таймстемпы
    logs/screener_shadow.jsonl        — события (signal/entry/exit/tick)
    logs/screener_shadow_report.json  — сводка

Запуск:
    python3 tools/screener_shadow_live.py --once --limit 5   # проверка
    python3 tools/screener_shadow_live.py --once             # один такт
    python3 tools/screener_shadow_live.py --loop             # демон
    python3 tools/screener_shadow_live.py --status           # сводка
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.scalp_strategy import BAR_MS, TFSeries  # noqa: E402
from tools.screener_compare import U15, U20_LOOSE, _candidates, _v  # noqa: E402

API = "https://api.bybit.com"
STATE_DIR = ROOT / "data" / "screener_shadow"
STATE_FILE = STATE_DIR / "state.json"
JOURNAL = ROOT / "logs" / "screener_shadow.jsonl"
REPORT = ROOT / "logs" / "screener_shadow_report.json"

VARIANT = _v("shadow_vol2_u10/u30",
             {"engine": "uhlo", "uhlo": {**U15, "length": 10}},
             {"engine": "uhlo", "uhlo": {**U20_LOOSE, "length": 30}},
             "15m", (0.9, 1.5), vol_mult=2.0, corner_prev=2)
TP_ATR, SL_ATR, HOLD_BARS, FEE = 2.0, 2.0, 60, 0.11
BARS_1M = 900
BARS_15M = 300
FETCH_1M_LIMIT = 300


# ── сеть ────────────────────────────────────────────────────────────────────


def _get(path: str, params: dict, tries: int = 3) -> dict:
    qs = urllib.parse.urlencode(params)
    last: Exception | None = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(f"{API}{path}?{qs}", timeout=20) as r:
                data = json.load(r)
            if data.get("retCode") != 0:
                raise RuntimeError(data.get("retMsg"))
            return data
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(1.0 + i)
    raise RuntimeError(f"GET {path} failed: {last}")


def fetch_bars(sym: str, minutes: int, limit: int) -> list[list]:
    """Закрытые бары [ts, o, h, l, c, v] по возрастанию ts."""
    res = _get("/v5/market/kline", {"category": "linear", "symbol": sym,
                                   "interval": str(minutes), "limit": limit})
    rows = res["result"]["list"]
    now_ms = int(time.time() * 1000)
    step = minutes * 60_000
    out = []
    for r in rows:
        ts = int(r[0])
        if ts + step > now_ms:      # формирующийся бар не берём
            continue
        out.append([ts, float(r[1]), float(r[2]), float(r[3]),
                    float(r[4]), float(r[5])])
    out.sort(key=lambda x: x[0])
    return out


# ── состояние ───────────────────────────────────────────────────────────────


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"trades": [], "cooldown": {}, "last15_ms": 0, "ticks": 0}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state["updated_ms"] = int(time.time() * 1000)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False))
    tmp.replace(STATE_FILE)


def journal(event: dict) -> None:
    JOURNAL.parent.mkdir(parents=True, exist_ok=True)
    with JOURNAL.open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


# ── сделки ──────────────────────────────────────────────────────────────────


def resolve_open(state: dict, sym: str, bars: list[list]) -> list[dict]:
    """Закрыть открытые/входящие сделки символа по свежим барам."""
    by_ts = {b[0]: b for b in bars}
    closed = []
    for t in state["trades"]:
        if t["symbol"] != sym or t["status"] == "closed":
            continue
        if t["status"] == "pending":
            bar = by_ts.get(t["entry_ts"])
            if bar is None:
                continue
            entry = float(bar[1])
            d = float(t["atr_pct"]) / 100.0
            if t["side"] > 0:
                t["tp"] = entry * (1.0 + TP_ATR * d)
                t["sl"] = entry * (1.0 - SL_ATR * d)
            else:
                t["tp"] = entry * (1.0 - TP_ATR * d)
                t["sl"] = entry * (1.0 + SL_ATR * d)
            t["entry"] = entry
            t["status"] = "open"
            t["filled_kyiv"] = _ky(t["entry_ts"])
            journal({"kind": "entry", "symbol": sym, "side": t["side"],
                     "entry_ts": t["entry_ts"], "entry": t["entry"],
                     "tp": t["tp"], "sl": t["sl"],
                     "ts_kyiv": _ky(t["entry_ts"])})
        if t["status"] != "open":
            continue
        i0 = t["entry_ts"]
        end_ts = i0 + HOLD_BARS * BAR_MS["1m"]
        last_bar = None
        for ts in range(i0, end_ts, BAR_MS["1m"]):
            bar = by_ts.get(ts)
            if bar is None:
                break
            last_bar = bar
            _ts, _o, hi, lo, close, _v = bar
            if t["side"] > 0:
                if lo <= t["sl"]:
                    t.update(status="closed", exit=float(t["sl"]),
                             exit_ts=ts, reason="sl")
                    break
                if hi >= t["tp"]:
                    t.update(status="closed", exit=float(t["tp"]),
                             exit_ts=ts, reason="tp")
                    break
            else:
                if hi >= t["sl"]:
                    t.update(status="closed", exit=float(t["sl"]),
                             exit_ts=ts, reason="sl")
                    break
                if lo <= t["tp"]:
                    t.update(status="closed", exit=float(t["tp"]),
                             exit_ts=ts, reason="tp")
                    break
        if t["status"] == "open" and last_bar is not None:
            # таймаут: выходим по закрытию последнего доступного бара окна
            if last_bar[0] + BAR_MS["1m"] >= end_ts:
                t.update(status="closed", exit=float(last_bar[4]),
                         exit_ts=last_bar[0], reason="timeout")
        if t["status"] == "closed":
            entry, exit_px = float(t["entry"]), float(t["exit"])
            gross = (exit_px / entry - 1.0) if t["side"] > 0 else (1.0 - exit_px / entry)
            t["net_pct"] = gross * 100.0 - FEE
            closed.append(t)
            journal({"kind": "exit", "symbol": sym, "side": t["side"],
                     "reason": t["reason"], "net_pct": round(t["net_pct"], 4),
                     "entry_ts": t["entry_ts"], "exit_ts": t["exit_ts"],
                     "ts_kyiv": _ky(t["exit_ts"])})
    return closed


def stats(state: dict) -> dict:
    done = [t for t in state["trades"] if t["status"] == "closed"]
    if not done:
        return {"n": 0}
    net = np.array([t["net_pct"] for t in done], dtype=float)
    gp = float(net[net > 0].sum())
    gl = float(-net[net < 0].sum())
    span = (max(t["exit_ts"] for t in done) - min(t["signal_ts"] for t in done)) / 86_400_000.0
    reasons = {r: sum(1 for t in done if t["reason"] == r) for r in ("tp", "sl", "timeout")}
    n = int(net.size)
    return {
        "n": n,
        "per_day": round(n / span, 2) if span > 0 else 0.0,
        "mean_net_pct": round(float(net.mean()), 4),
        "median_net_pct": round(float(np.median(net)), 4),
        "sum_net_pct": round(float(net.sum()), 2),
        "win_rate": round(100.0 * float((net > 0).mean()), 2),
        "pf": round(gp / gl, 3) if gl > 0 else None,
        "tp_rate": round(100.0 * reasons["tp"] / n, 1),
        "sl_rate": round(100.0 * reasons["sl"] / n, 1),
        "timeout_rate": round(100.0 * reasons["timeout"] / n, 1),
        "span_days": round(span, 2),
        "open": sum(1 for t in state["trades"] if t["status"] != "closed"),
        "fee_pct": FEE,
    }


def write_report(state: dict) -> dict:
    rep = {
        "generated_kyiv": _ky(int(time.time() * 1000)),
        "generated_utc": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        "mode": "shadow (no orders)",
        "rules": {
            "signal": "UHLO(10) 1m + UHLO(30) 15m, corner+extreme guard (2 bars)",
            "filters": {"natr": [0.9, 1.5], "vol_ratio_min": 2.0, "cooldown_sec": 300},
            "exit": {"tp_atr": TP_ATR, "sl_atr": SL_ATR, "hold_bars": HOLD_BARS,
                     "fee_pct": FEE, "entry": "next 1m open", "stop_priority": True},
        },
        "stats": stats(state),
    }
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    return rep


def _ky(ms: int) -> str:
    from datetime import datetime, timezone
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Europe/Kyiv")
    except Exception:  # noqa: BLE001
        from datetime import timedelta
        tz = timezone(timedelta(hours=2))
    try:
        return datetime.fromtimestamp(ms / 1000, timezone.utc).astimezone(tz).strftime(
            "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return ""


# ── вселенная ───────────────────────────────────────────────────────────────


def universe(kind: str) -> list[str]:
    if kind == "midcap":
        p = ROOT / "data" / "midcap_universe.json"
        if p.exists():
            return list(json.loads(p.read_text()).get("symbols", []))
    return sorted(p.name.split("_1m")[0]
                  for p in (ROOT / "data").glob("*_1m.parquet"))


# ── такт ────────────────────────────────────────────────────────────────────


def tick(state: dict, symbols: list[str], workers: int, quiet: bool) -> dict:
    now_ms = int(time.time() * 1000)
    refetch15 = now_ms - int(state.get("last15_ms", 0)) >= 15 * 60_000

    def one(sym: str):
        try:
            b1 = fetch_bars(sym, 1, FETCH_1M_LIMIT)
        except Exception as exc:  # noqa: BLE001
            return sym, None, None, str(exc)
        b15 = None
        if refetch15:
            try:
                b15 = fetch_bars(sym, 15, 200)
            except Exception as exc:  # noqa: BLE001
                b15 = None
                _ = exc
        return sym, b1, b15, None

    fetched: dict[str, tuple] = {}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for sym, b1, b15, err in ex.map(one, symbols):
            if err or not b1:
                continue
            fetched[sym] = (b1, b15)

    if refetch15:
        state["last15_ms"] = now_ms

    new_signals = 0
    for sym, (b1, b15) in fetched.items():
        resolve_open(state, sym, b1)
        if not b15:
            continue
        # кандидаты на истории: последний закрытый бар — сигнальный или нет
        df1 = pd.DataFrame(b1[-BARS_1M:], columns=["ts", "open", "high", "low",
                                                   "close", "volume"])
        df15 = pd.DataFrame(b15[-BARS_15M:], columns=["ts", "open", "high", "low",
                                                      "close", "volume"])
        ser1 = TFSeries.from_df(df1, BAR_MS["1m"])
        htf = TFSeries.from_df(df15, BAR_MS["15m"])
        try:
            idx, sig = _candidates(ser1, htf, VARIANT)
        except Exception:  # noqa: BLE001 - битый бар не должен ронять такт
            continue
        if idx.size == 0:
            continue
        seen = state.setdefault("last_seen", {})
        prev_ms = int(seen.get(sym, 0))
        fresh_from = prev_ms if prev_ms > 0 else now_ms - 5 * 60_000
        seen[sym] = int(ser1.ts[-1])
        for i in idx:
            i = int(i)
            ts = int(ser1.ts[i])
            if ts <= fresh_from:        # уже обрабатывали этот бар
                continue
            if ts - int(state["cooldown"].get(sym, -10**15)) < VARIANT["cooldown"] * 1000:
                continue
            atr = float(ser1.natr(14)[i])
            if not math.isfinite(atr) or atr <= 0:
                continue
            side = 1 if sig[i] > 0 else -1
            entry_ts = ts + BAR_MS["1m"]
            # бар входа закроется только в следующем такте — ставим pending
            state["trades"].append({
                "symbol": sym, "side": side, "signal_ts": ts, "entry_ts": entry_ts,
                "entry": None, "tp": None, "sl": None, "status": "pending",
                "atr_pct": atr, "opened_kyiv": _ky(entry_ts),
            })
            state["cooldown"][sym] = ts
            new_signals += 1
            journal({"kind": "signal", "symbol": sym, "side": side,
                     "signal_ts": ts, "entry_ts": entry_ts,
                     "atr_pct": round(atr, 3), "pending": True,
                     "ts_kyiv": _ky(ts)})

    state["ticks"] = int(state.get("ticks", 0)) + 1
    save_state(state)
    rep = write_report(state)
    journal({"kind": "tick", "symbols": len(fetched), "new_signals": new_signals,
             "ticks": state["ticks"], "ts_kyiv": _ky(now_ms)})
    if not quiet:
        st = rep["stats"]
        print(f"[{_ky(now_ms)}] такт {state['ticks']}: символов {len(fetched)}, "
              f"новых сигналов {new_signals}, сделок {st.get('n', 0)}, "
              f"net {st.get('mean_net_pct', 0):+.3f}%", flush=True)
    return rep


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--once", action="store_true", help="один такт")
    ap.add_argument("--loop", action="store_true", help="демон, такт 60 с")
    ap.add_argument("--status", action="store_true", help="только сводка")
    ap.add_argument("--universe", choices=("research", "midcap"), default="research")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--poll-sec", type=int, default=60)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    state = load_state()
    if args.status:
        rep = write_report(state)
        print(json.dumps(rep["stats"], ensure_ascii=False, indent=2))
        return 0

    symbols = universe(args.universe)
    if args.limit:
        symbols = symbols[: args.limit]
    if not symbols:
        print("пустая вселенная", file=sys.stderr)
        return 2

    if args.once:
        tick(state, symbols, args.workers, args.quiet)
        return 0
    if not args.loop:
        print("укажи --once, --loop или --status", file=sys.stderr)
        return 2

    print(f"shadow loop: {len(symbols)} символов, такт {args.poll_sec}s, "
          f"правила UHLO(10)1m+UHLO(30)15m vol>=2 NATR 0.9-1.5", flush=True)
    while True:
        try:
            tick(state, symbols, args.workers, args.quiet)
        except Exception as exc:  # noqa: BLE001 - демон не должен падать
            print(f"tick error: {exc!r}", file=sys.stderr, flush=True)
            journal({"kind": "error", "error": repr(exc), "ts_kyiv": _ky(int(time.time() * 1000))})
        time.sleep(args.poll_sec)


if __name__ == "__main__":
    raise SystemExit(main())
