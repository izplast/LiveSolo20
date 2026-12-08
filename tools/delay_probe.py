#!/usr/bin/env python3
"""Что если входить не сразу по сигналу, а с задержкой на 15/30/60 минут.

Нулевой тест показал, что минута входа хуже случайной минуты в той же монете:
скринер входит после всплеска, а всплеск откатывается. Здесь проверяем
единственное правило, которое из этого следует: подождать откат и войти позже.

Для каждого реального входа считаем один и тот же цикл с той же геометрией
(TP 1.2 %, стоп цикла), но точка входа сдвинута на Δ минут вперёд; вход по
закрытию минуты t+Δ, TP и стоп пересчитаны от новой цены. Ограничение —
240 минут на цикл, дальше выход по рынку.

Контроль (обязателен): та же задержка применяется к СЛУЧАЙНЫМ минутам в том же
символе. Если задержка помогает и там — дело не в откате всплеска, а в дрейфе
рынка, и правило бесполезно.

Запуск: python3 tools/delay_probe.py [--days 14] [--draws 3] [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import math
import random
import statistics as st
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

KY = ZoneInfo("Europe/Kyiv")
API = "https://api.bybit.com/v5/market/kline"
MIN_MS = 60_000
DELAYS = [0, 15, 30, 60]
SHUFFLE_SPAN = 240
SHUFFLE_GUARD = 30
HORIZON_MIN = 240
TP_PCT = 1.2
FEE_PCT = 0.10


# ── журнал ───────────────────────────────────────────────────────────────────

def load_entries(days: int) -> list[dict]:
    cut = int((datetime.now(KY) - timedelta(days=days)).timestamp() * 1000)
    opened, filled, closed = {}, {}, {}
    with open("logs/bot-events.jsonl", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            cid = str(e.get("cycle_id") or "")
            if not cid:
                continue
            kind = e.get("kind")
            if kind == "cycle_opened":
                opened[cid] = e
            elif kind == "order_filled" and e.get("role") == "entry":
                filled.setdefault(cid, e)
            elif kind == "cycle_closed":
                closed[cid] = e

    out = []
    for cid, o in opened.items():
        f, c = filled.get(cid), closed.get(cid)
        if not (f and c):
            continue
        if int(c.get("ts") or 0) < cut:
            continue
        ts = int(o.get("open_ts") or 0)
        entry = float(f.get("avg_fill_price") or o.get("avg_price") or 0)
        stop0 = float(o.get("stop_level") or f.get("stop_level") or 0)
        side = str(f.get("side") or o.get("side") or "")
        if not (ts > 0 and entry > 0 and stop0 > 0) or side not in ("Buy", "Sell"):
            continue
        sl_pct = 100 * abs(entry - stop0) / entry
        if not (0.3 <= sl_pct <= 8.0):
            continue
        out.append({"cycle_id": cid, "symbol": str(o.get("symbol") or f.get("symbol")),
                    "side": side, "ts": ts, "entry": entry, "sl_pct": sl_pct,
                    "actual_pnl": float(c.get("pnl") or 0),
                    "source": "dmi5" if ":dmi5:" in cid else "midcap"})
    out.sort(key=lambda x: x["ts"])
    return out


# ── свечи с OHLC ─────────────────────────────────────────────────────────────

class OhlcCache:
    def __init__(self, sleep: float = 0.12) -> None:
        self.data: dict[str, dict[int, tuple[float, float, float, float]]] = {}
        self.sleep = sleep
        self.requests = 0
        self.failed = 0

    def _fetch(self, symbol: str, start: int, end: int) -> list[list[str]]:
        params = {"category": "linear", "symbol": symbol, "interval": "1",
                  "start": start, "end": end, "limit": 1000}
        req = urllib.request.Request(API + "?" + urllib.parse.urlencode(params),
                                     headers={"User-Agent": "midcap-delay/1"})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=25) as r:
                    data = json.loads(r.read().decode("utf-8"))
                if data.get("retCode") == 0:
                    return data["result"]["list"]
                if data.get("retCode") == 10006:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise RuntimeError(f"bybit {data.get('retCode')}")
            except (urllib.error.URLError, TimeoutError, OSError):
                if attempt == 3:
                    raise
                time.sleep(1.0 * (attempt + 1))
        raise RuntimeError("bybit: нет свечей")

    def ensure(self, symbol: str, start: int, end: int) -> None:
        start -= start % MIN_MS
        end -= end % MIN_MS
        d = self.data.setdefault(symbol, {})
        missing = [t for t in range(start, end + MIN_MS, MIN_MS) if t not in d]
        if not missing:
            return
        runs: list[list[int]] = []
        for t in missing:
            if runs and t - runs[-1][1] <= 30 * MIN_MS:
                runs[-1][1] = t
            else:
                runs.append([t, t])
        for a, b in runs:
            cur = a
            while cur <= b:
                stop = min(b, cur + 900 * MIN_MS)
                try:
                    rows = self._fetch(symbol, cur, stop)
                except Exception:                       # noqa: BLE001
                    self.failed += 1
                    rows = []
                self.requests += 1
                for x in rows:                           # [start,o,h,l,c,...]
                    d[int(x[0])] = (float(x[1]), float(x[2]), float(x[3]), float(x[4]))
                cur = stop + MIN_MS
                if self.sleep:
                    time.sleep(self.sleep)

    def close(self, symbol: str, minute: int) -> float | None:
        c = self.data.get(symbol, {}).get(minute)
        return c[3] if c else None

    def window(self, symbol: str, start: int, minutes: int) -> list[tuple]:
        d = self.data.get(symbol) or {}
        return [(minute, *d[minute]) for minute in
                range(start, start + (minutes + 1) * MIN_MS, MIN_MS) if minute in d]


# ── симуляция цикла ──────────────────────────────────────────────────────────

def simulate(cache: OhlcCache, symbol: str, side: str, start: int,
             sl_pct: float) -> dict | None:
    entry = cache.close(symbol, start)
    if not (entry and entry > 0):
        return None
    if side == "Buy":
        tp, sl = entry * (1 + TP_PCT / 100), entry * (1 - sl_pct / 100)
    else:
        tp, sl = entry * (1 - TP_PCT / 100), entry * (1 + sl_pct / 100)
    rows = cache.window(symbol, start, HORIZON_MIN)
    if not rows:
        return None
    for i, (_ts, _o, high, low, _close) in enumerate(rows):
        if side == "Buy":
            if low <= sl:
                return {"outcome": "sl", "pnl": -sl_pct - FEE_PCT, "min": i, "entry": entry}
            if high >= tp:
                return {"outcome": "tp", "pnl": TP_PCT - FEE_PCT, "min": i, "entry": entry}
        else:
            if high >= sl:
                return {"outcome": "sl", "pnl": -sl_pct - FEE_PCT, "min": i, "entry": entry}
            if low <= tp:
                return {"outcome": "tp", "pnl": TP_PCT - FEE_PCT, "min": i, "entry": entry}
    close = rows[-1][4]
    raw = 100 * (close - entry) / entry
    return {"outcome": "time", "pnl": (raw if side == "Buy" else -raw) - FEE_PCT,
            "min": len(rows) - 1, "entry": entry}


def signed_from(side: str, ref: float, px: float) -> float:
    r = 100 * (px - ref) / ref
    return r if side == "Buy" else -r


def mean_ci(v: list[float]) -> tuple[float, float, float]:
    n = len(v)
    if n < 2:
        return (st.mean(v) if v else float("nan"), float("nan"), float("nan"))
    m, se = st.mean(v), st.stdev(v) / math.sqrt(n)
    return m, m - 1.96 * se, m + 1.96 * se


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--draws", type=int, default=3)
    ap.add_argument("--seed", type=int, default=20261124)
    ap.add_argument("--json", default="")
    ap.add_argument("--sleep", type=float, default=0.12)
    args = ap.parse_args()

    rng = random.Random(args.seed)
    entries = load_entries(args.days)
    print(f"входов за {args.days} дн. (с известным стопом): {len(entries)}")
    if not entries:
        return 1

    cache = OhlcCache(sleep=args.sleep)
    per_sym: dict[str, list[int]] = {}
    for e in entries:
        per_sym.setdefault(e["symbol"], []).append(e["ts"])
    plan = []
    for s, ts_list in sorted(per_sym.items()):
        ts_list.sort()
        a = b = ts_list[0]
        for t in ts_list[1:]:
            if t - b <= 720 * MIN_MS:
                b = t
            else:
                plan.append((s, a, b))
                a = b = t
        plan.append((s, a, b))
    for i, (s, a, b) in enumerate(plan, 1):
        cache.ensure(s, a - 300 * MIN_MS, b + 600 * MIN_MS)
        if i % 100 == 0:
            print(f"  свечи … {i}/{len(plan)} окон, запросов {cache.requests}")
    print(f"свечи: запросов {cache.requests}, ошибок {cache.failed}")

    minute = lambda ts: ts - ts % MIN_MS                      # noqa: E731

    # ── реальный вход с задержкой ────────────────────────────────────────────
    rows = []
    for e in entries:
        t = minute(e["ts"])
        sims = {}
        for d in DELAYS:
            s = simulate(cache, e["symbol"], e["side"], t + d * MIN_MS, e["sl_pct"])
            if s:
                sims[d] = s
        if 0 not in sims:
            continue
        rows.append({**e, "minute": t, "sims": sims})

    print(f"симулировано: {len(rows)}\n")

    # ── контроль: та же задержка на случайных минутах ────────────────────────
    ctrl_real, ctrl_rand = [], []
    for r in rows:
        a, b = r["sims"].get(0), r["sims"].get(60)
        if not (a and b):
            continue
        picks = []
        for _ in range(args.draws * 8):
            dt = rng.randint(-SHUFFLE_SPAN, SHUFFLE_SPAN)
            if abs(dt) < SHUFFLE_GUARD:
                continue
            u = r["minute"] + dt * MIN_MS
            s0 = simulate(cache, r["symbol"], r["side"], u, r["sl_pct"])
            s6 = simulate(cache, r["symbol"], r["side"], u + 60 * MIN_MS, r["sl_pct"])
            if s0 and s6:
                picks.append(s6["pnl"] - s0["pnl"])
            if len(picks) >= args.draws:
                break
        if picks:
            ctrl_real.append(b["pnl"] - a["pnl"])
            ctrl_rand.append(st.mean(picks))

    # ── вывод ───────────────────────────────────────────────────────────────
    print(f"цикл: TP {TP_PCT:.1f} %, стоп по циклу, лимит {HORIZON_MIN} мин, "
          f"комиссия {FEE_PCT:.2f} %")
    print(f"{'задержка':>9} | {'n':>4} | {'PnL':>8} | {'медиана':>8} | "
          f"{'TP':>4} | {'SL':>4} | {'время':>5} | {'мин до выхода':>13} | "
          f"{'поезд ушёл':>10}")
    base = None
    table = {}
    for d in DELAYS:
        grp = [r["sims"][d] for r in rows if d in r["sims"]]
        if not grp:
            continue
        pnl = [g["pnl"] for g in grp]
        m = st.mean(pnl)
        if d == 0:
            base = m
        tp = 100 * sum(1 for g in grp if g["outcome"] == "tp") / len(grp)
        sl = 100 * sum(1 for g in grp if g["outcome"] == "sl") / len(grp)
        tm = 100 - tp - sl
        hold = st.median([g["min"] for g in grp])
        # «поезд ушёл»: к моменту отложенного входа цена уже прошла TP-уровень
        # исходного входа — то есть движение, за которым охотились, уже было
        missed = [r for r in rows if d in r["sims"]]
        train = sum(1 for r in missed
                    if signed_from(r["side"], r["entry"],
                                   r["sims"][d]["entry"]) >= TP_PCT)
        table[d] = {"n": len(grp), "mean": m, "median": st.median(pnl),
                    "tp": tp, "sl": sl, "time": tm, "hold": hold,
                    "missed": 100 * train / len(missed) if missed else 0.0}
        print(f"{d:>7} мин | {len(grp):4d} | {m:+7.3f}% | {st.median(pnl):+7.3f}% | "
              f"{tp:3.0f}% | {sl:3.0f}% | {tm:4.0f}% | {hold:12.0f} | "
              f"{table[d]['missed']:9.0f}%")

    print("\nпарная разница с немедленным входом (п.п. на сделку):")
    for d in DELAYS[1:]:
        diff = [r["sims"][d]["pnl"] - r["sims"][0]["pnl"]
                for r in rows if d in r["sims"]]
        m, lo, hi = mean_ci(diff)
        wins = 100 * sum(1 for x in diff if x > 0) / len(diff)
        se = (hi - m) / 1.96 if len(diff) > 1 else 0
        print(f"  +{d:>2} мин: {m:+6.3f} п.п.  [{lo:+.3f}, {hi:+.3f}]  "
              f"t={m / se if se else 0:+5.2f}  лучше в {wins:3.0f}%  n={len(diff)}")

    print("\nконтроль: та же задержка +60 мин, но на случайной минуте той же монеты:")
    if ctrl_real and ctrl_rand:
        mr, lor, hir = mean_ci(ctrl_real)
        mn, lon, hin = mean_ci(ctrl_rand)
        print(f"  реальный вход:      {mr:+6.3f} п.п.  [{lor:+.3f}, {hir:+.3f}]  "
              f"n={len(ctrl_real)}")
        print(f"  случайная минута:   {mn:+6.3f} п.п.  [{lon:+.3f}, {hin:+.3f}]  "
              f"n={len(ctrl_rand)}")
        print(f"  разница:            {mr - mn:+6.3f} п.п.  "
              f"(если ≈0 — задержка не про откат всплеска, а про дрейф рынка)")

    print("\nпо источникам (парная разница с немедленным входом):")
    print(f"{'источник':>8} | {'n':>4} | " + " | ".join(f"+{d:>2}м" for d in DELAYS[1:]))
    for src in ("midcap", "dmi5"):
        sub = [r for r in rows if r["source"] == src]
        if not sub:
            continue
        cells = []
        for d in DELAYS[1:]:
            diff = [r["sims"][d]["pnl"] - r["sims"][0]["pnl"]
                    for r in sub if d in r["sims"]]
            cells.append(f"{st.mean(diff):+.2f}" if diff else "—")
        print(f"{src:>8} | {len(sub):4d} | " + " | ".join(f"{c:>5}" for c in cells))

    if base is not None:
        act = [r["actual_pnl"] for r in rows]
        print(f"\nсверка модели: немедленный вход {base:+.3f} % на сделку, "
              f"факт {st.mean(act):+.3f} % ({sum(act):+.1f} USDT на "
              f"{len(act)} циклах)")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({str(k): v for k, v in table.items()}, f,
                      ensure_ascii=False, indent=1)
        print(f"\nдетали: {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
