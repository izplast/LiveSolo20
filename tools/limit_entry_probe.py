#!/usr/bin/env python3
"""Что если входить лимиткой по цене сигнала, а не маркетом.

Живой бот входит маркетом через ~2 с после сигнала: платит taker 0.055 % и
спред. На тейке 1.2 % это съедает ~0.125 %, а декабрьский дефицит dmi5 —
0.03 % от входа. То есть издержки входа вчетверо больше самого дефицита.

Здесь проверяется единственное следствие: post-only лимитка по цене сигнала
(цена, которую нёс сигнал — `expected_price`) исполняется, если цена
возвращается к ней, и тогда вход стоит maker 0.02 % без спреда.

Для каждого реального сигнала считаются две руки с одинаковой геометрией
(TP 1.2 %, стоп цикла от исходного входа):
  * market — вход по закрытию минуты сигнала (как сейчас);
  * limit  — вход по цене сигнала, если она перекрыта в течение окна W минут.

Главная метрика — PnL на СИГНАЛ, а не на сделку: пропущенные входы дают 0,
иначе «лимитка выгодна» означало бы «считаем только удобные сделки».

Две оценки, потому что свечи минутные:
  * «с минуты сигнала» — оптимистично: низ минуты мог быть ДО сигнала;
  * «со следующей минуты» — консервативно: ни одного филла раньше t+1.
Истина между ними; расхождение показывает, насколько вывод держится на
внутриминутной неопределённости.

Обязательная проверка отбора: сравнивается market-PnL на исполненных и
неисполненных сигналах. Если лимитка исполняется только там, где рынок и так
шёл в нашу сторону, — это не экономия на комиссии, а отбор по результату.

Запуск: python3 tools/limit_entry_probe.py [--days 14] [--windows 1,2,5]
"""
from __future__ import annotations

import argparse
import json
import statistics as st
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from delay_probe import MIN_MS, OhlcCache, mean_ci  # noqa: E402

KY = ZoneInfo("Europe/Kyiv")
TP_PCT = 1.2
FEE_TAKER = 0.055      # маркет-вход и маркет-выход
FEE_MAKER = 0.02       # лимитный вход и TP-лимитка
HORIZON_MIN = 240
MODES = (("с минуты сигнала", 0), ("со следующей минуты", 1))


# ── журнал ───────────────────────────────────────────────────────────────────

def load_signals(days: int, offset: int = 0) -> list[dict]:
    """Сигналы с известным стопом: цена сигнала и фактический вход маркетом.

    offset — сдвиг окна назад, в сутках: (offset+days) … offset дней назад.
    Нужен для проверки эффекта на другом периоде.
    """
    now = datetime.now(KY)
    cut = int((now - timedelta(days=days + offset)).timestamp() * 1000)
    stop_at = int((now - timedelta(days=offset)).timestamp() * 1000)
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
        ts = int(o.get("open_ts") or 0)
        if ts < cut or ts >= stop_at:
            continue
        side = str(f.get("side") or o.get("side") or "")
        mkt = float(f.get("avg_fill_price") or 0)
        sig = float(f.get("expected_price") or o.get("avg_price") or 0)
        stop0 = float(o.get("stop_level") or f.get("stop_level") or 0)
        if side not in ("Buy", "Sell") or not (ts > 0 and mkt > 0 and sig > 0 and stop0 > 0):
            continue
        sl_pct = 100 * abs(mkt - stop0) / mkt
        if not (0.3 <= sl_pct <= 8.0):
            continue
        # Лимитка имеет смысл только по «свою» сторону от рынка: для Buy цена
        # сигнала ниже фактического входа, для Sell — выше. Иначе это taker.
        post_only = (sig < mkt) if side == "Buy" else (sig > mkt)
        out.append({"cycle_id": cid, "symbol": str(o.get("symbol") or f.get("symbol")),
                    "side": side, "ts": ts, "market": mkt, "signal": sig,
                    "sl_pct": sl_pct, "post_only": post_only,
                    "actual_pnl": float(c.get("pnl") or 0),
                    "source": "dmi5" if ":dmi5:" in cid else "midcap"})
    out.sort(key=lambda x: x["ts"])
    return out


# ── симуляция ────────────────────────────────────────────────────────────────

def run_arm(cache: OhlcCache, symbol: str, side: str, entry: float,
            start: int, sl_pct: float, entry_fee: float) -> dict | None:
    """Цикл от заданной цены входа: TP 1.2 %, стоп sl_pct, лимит HORIZON_MIN."""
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
                return {"outcome": "sl", "pnl": -sl_pct - entry_fee - FEE_TAKER, "min": i}
            if high >= tp:
                return {"outcome": "tp", "pnl": TP_PCT - entry_fee - FEE_MAKER, "min": i}
        else:
            if high >= sl:
                return {"outcome": "sl", "pnl": -sl_pct - entry_fee - FEE_TAKER, "min": i}
            if low <= tp:
                return {"outcome": "tp", "pnl": TP_PCT - entry_fee - FEE_MAKER, "min": i}
    close = rows[-1][4]
    raw = 100 * (close - entry) / entry
    return {"outcome": "time", "pnl": (raw if side == "Buy" else -raw) - entry_fee - FEE_TAKER,
            "min": len(rows) - 1}


def fill_minute(cache: OhlcCache, symbol: str, side: str, limit: float,
                start: int, window: int, skip: int) -> int | None:
    """Первая минута в [start+skip, start+skip+window), где цена перекрыла лимит."""
    for k in range(skip, skip + window):
        c = cache.data.get(symbol, {}).get(start + k * MIN_MS)
        if not c:
            continue
        _o, high, low, _c = c
        if side == "Buy":
            if low <= limit:
                return start + k * MIN_MS
        elif high >= limit:
            return start + k * MIN_MS
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--offset", type=int, default=0,
                    help="сдвиг окна назад в сутках (проверка на другом периоде)")
    ap.add_argument("--windows", default="1,2,5")
    ap.add_argument("--json", default="")
    ap.add_argument("--sleep", type=float, default=0.12)
    args = ap.parse_args()
    windows = [int(x) for x in args.windows.split(",") if x.strip()]

    sigs = load_signals(args.days, args.offset)
    span = (f"{args.offset + args.days}…{args.offset} дн. назад" if args.offset
            else f"последние {args.days} дн.")
    print(f"сигналов за {span} (со стопом и ценой сигнала): {len(sigs)}")
    if not sigs:
        return 1
    po = [s for s in sigs if s["post_only"]]
    print(f"  лимитка по «свою» сторону от рынка: {len(po)} "
          f"({100 * len(po) / len(sigs):.0f} %) — только они могут стать maker")

    cache = OhlcCache(sleep=args.sleep)
    per_sym: dict[str, list[int]] = {}
    for s in sigs:
        per_sym.setdefault(s["symbol"], []).append(s["ts"])
    plan = []
    for sym, ts_list in sorted(per_sym.items()):
        ts_list.sort()
        a = b = ts_list[0]
        for t in ts_list[1:]:
            if t - b <= 720 * MIN_MS:
                b = t
            else:
                plan.append((sym, a, b))
                a = b = t
        plan.append((sym, a, b))
    for i, (sym, a, b) in enumerate(plan, 1):
        cache.ensure(sym, a - 300 * MIN_MS, b + 600 * MIN_MS)
        if i % 100 == 0:
            print(f"  свечи … {i}/{len(plan)} окон, запросов {cache.requests}")
    print(f"свечи: запросов {cache.requests}, ошибок {cache.failed}\n")

    minute = lambda ts: ts - ts % MIN_MS                          # noqa: E731

    base: dict[str, dict] = {}
    for s in sigs:
        r = run_arm(cache, s["symbol"], s["side"], s["market"],
                    minute(s["ts"]), s["sl_pct"], FEE_TAKER)
        if r:
            base[s["cycle_id"]] = r
    mkt = [base[s["cycle_id"]]["pnl"] for s in sigs if s["cycle_id"] in base]
    m0, lo0, hi0 = mean_ci(mkt)
    print(f"база (маркет): {m0:+.3f} % на сигнал [{lo0:+.3f}, {hi0:+.3f}], n={len(mkt)}\n")

    print(f"{'режим':22s} {'окно':>4} {'исп.':>5} {'на сигнал':>11} "
          f"{'разница':>9} {'TP':>4} {'отбор':>8}")
    summary = {}
    best = None
    for mode_name, skip in MODES:
        for w in windows:
            rows = []
            for s in sigs:
                b = base.get(s["cycle_id"])
                if not b:
                    continue
                lim = None
                if s["post_only"]:
                    fm = fill_minute(cache, s["symbol"], s["side"], s["signal"],
                                     minute(s["ts"]), w, skip)
                    if fm is not None:
                        lim = run_arm(cache, s["symbol"], s["side"], s["signal"],
                                      fm, s["sl_pct"], FEE_MAKER)
                rows.append({"sig": s, "market": b, "limit": lim})
            if not rows:
                continue
            filled = [r for r in rows if r["limit"]]
            pnl = [r["limit"]["pnl"] if r["limit"] else 0.0 for r in rows]
            mm = st.mean([r["market"]["pnl"] for r in rows])
            lm = st.mean(pnl)
            pair = [r["limit"]["pnl"] - r["market"]["pnl"] for r in rows if r["limit"]]
            dm, dlo, dhi = mean_ci(pair)
            tp = 100 * sum(1 for r in filled if r["limit"]["outcome"] == "tp") / len(filled) \
                if filled else 0.0
            mf = [r["market"]["pnl"] for r in filled]
            mn = [r["market"]["pnl"] for r in rows if r["limit"] is None]
            sel = st.mean(mf) - st.mean(mn) if (mf and mn) else 0.0
            summary[f"{mode_name}/{w}"] = {
                "n": len(rows), "fill_rate": 100 * len(filled) / len(rows),
                "market_per_signal": mm, "limit_per_signal": lm, "delta": lm - mm,
                "delta_paired": dm, "delta_ci": [dlo, dhi],
                "tp_rate": tp, "selection": sel,
            }
            print(f"{mode_name:22s} {w:4d} {100 * len(filled) / len(rows):4.0f}% "
                  f"{lm:+10.3f}% {lm - mm:+8.3f} {tp:3.0f}% {sel:+8.3f}")
            print(f"{'':22s} {'':4s} {'':5s} парная на исполненных: {dm:+.3f} п.п. "
                  f"[{dlo:+.3f}, {dhi:+.3f}] n={len(pair)}")
            if best is None or lm - mm > best[0]:
                best = (lm - mm, mode_name, w, rows)

    if best:
        delta, mode_name, w, rows = best
        filled = [r for r in rows if r["limit"]]
        print(f"\nлучшая ячейка: {mode_name}, окно {w} мин, выигрыш {delta:+.3f} п.п.")
        print(f"  исполнено {len(filled)} из {len(rows)}; на исполненную сделку "
              f"{st.mean([r['limit']['pnl'] for r in filled]):+.3f} %, "
              f"медиана до выхода {st.median([r['limit']['min'] for r in filled]):.0f} мин")
        print("  по источникам (PnL на сигнал):")
        for src in ("dmi5", "midcap"):
            sub = [r for r in rows if r["sig"]["source"] == src]
            if not sub:
                continue
            lim = [r["limit"]["pnl"] if r["limit"] else 0.0 for r in sub]
            print(f"    {src:>7}: n={len(sub):4d} исполнено "
                  f"{100 * sum(1 for r in sub if r['limit']) / len(sub):4.0f} %  "
                  f"маркет {st.mean([r['market']['pnl'] for r in sub]):+.3f} %  "
                  f"лимитка {st.mean(lim):+.3f} %")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=1)
        print(f"\nдетали: {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
