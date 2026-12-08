#!/usr/bin/env python3
"""Офлайн-контрфактикул: что было бы, если бы докупку не делали.

Берём циклы, где сработала докупка и цикл закрылся стопом, и симулируем
«без DCA»: только первая порция, исходный стоп, TP уровня 0 (1.2 %).
Цены — 1m-свечи Bybit (linear), горизонт 60 мин от входа (p90 удержания
DCA-циклов ≈ 17 мин, поэтому 60 мин с запасом).

Правила симуляции (зафиксированы заранее, не подбираются):
  * старт — со следующей минуты после филла входа (свеча входа отбрасывается,
    чтобы не поймать движение до входа);
  * если в одной свече задеты и стоп, и TP — считаем стоп (пессимистично);
  * стоп исполняется по stop_level, TP — по tp_level (без проскальзывания);
  * если за 60 мин не вышли — mark-to-market по закрытию последней свечи;
  * комиссия 0.10 % от начального номинала (вход taker + выход maker/taker).

Запуск: python3 tools/dca_counterfactual.py [--days 14] [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

KY = timezone(timedelta(hours=3))
API = "https://api.bybit.com/v5/market/kline"
HORIZON_MS = 60 * 60 * 1000
TP_PCT = 1.2          # уровень 0 (без докупок), config: take_profit_pct
FEE_RATE = 0.0010     # 0.10 % от начального номинала
KLINE_INTERVAL = "1"


def load_cycles(days: int, stops_only: bool = False) -> list[dict]:
    """Собрать циклы с докупкой + исходные параметры входа.

    stops_only=True — только закрытые стопом (старый режим, для разбора
    механизма); по умолчанию берём ВСЕ докупаемые циклы, потому что решение
    «докупать или нет» принимается до того, как известен исход, и средний
    эффект обязан считаться по обоим группам.
    """
    cut = int((datetime.now(KY) - timedelta(days=days)).timestamp() * 1000)
    opened: dict[str, dict] = {}
    closed: dict[str, dict] = {}
    tightened: dict[str, list[dict]] = defaultdict(list)
    entry_fill: dict[str, dict] = {}

    with open("logs/bot-events.jsonl", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            kind = e.get("kind")
            cid = str(e.get("cycle_id") or "")
            if kind == "cycle_opened" and cid:
                opened[cid] = e
            elif kind == "order_filled" and cid and e.get("role") == "entry":
                entry_fill.setdefault(cid, e)
            elif kind == "cycle_closed" and cid:
                closed[cid] = e
            elif kind == "stop_tightened_after_dca" and cid:
                tightened[cid].append(e)

    out = []
    for cid, c in closed.items():
        if int(c.get("ts") or 0) < cut:
            continue
        if not c.get("dca_filled"):
            continue
        if stops_only and c.get("exit_reason") not in ("exchange_sl", "hard_sl"):
            continue
        if cid not in tightened:
            continue
        o = opened.get(cid) or {}
        fill = entry_fill.get(cid) or {}
        entry = float(fill.get("avg_fill_price") or o.get("avg_price") or 0)
        qty0 = float(fill.get("qty") or o.get("qty") or 0)
        stop0 = float(o.get("stop_level") or 0)
        open_ts = int(o.get("open_ts") or 0)
        if not (entry > 0 and qty0 > 0 and stop0 > 0 and open_ts > 0):
            continue
        side = str(c.get("side") or o.get("side") or "")
        if side not in ("Buy", "Sell"):
            continue
        tp0 = entry * (1 + TP_PCT / 100) if side == "Buy" else entry * (1 - TP_PCT / 100)
        out.append({
            "cycle_id": cid, "symbol": c.get("symbol"), "side": side,
            "entry": entry, "qty0": qty0, "notional0": entry * qty0,
            "stop0": stop0, "tp0": tp0, "open_ts": open_ts,
            "actual_pnl": float(c.get("pnl") or 0),
            "actual_exit": float(c.get("exit_price") or 0),
            "actual_reason": str(c.get("exit_reason") or ""),
            "actual_ts": int(c.get("close_ts") or c.get("ts") or 0),
            "actual_notional": float(c.get("notional") or 0),
            "old_stop": float(tightened[cid][-1].get("old_stop_level") or 0),
        })
    out.sort(key=lambda x: x["open_ts"])
    return out


def fetch_klines(symbol: str, start_ms: int, end_ms: int) -> list[list[float]]:
    """1m-свечи [open_time, open, high, low, close] по возрастанию."""
    params = {"category": "linear", "symbol": symbol, "interval": KLINE_INTERVAL,
              "start": start_ms, "end": end_ms, "limit": 200}
    url = API + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "midcap-counterfactual/1"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    if data.get("retCode") != 0:
        raise RuntimeError(f"bybit {data.get('retCode')}: {data.get('retMsg')}")
    rows = data["result"]["list"]
    rows.reverse()
    return [[int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4])] for x in rows]


def simulate(cyc: dict, candles: list[list[float]], include_entry_candle: bool = False) -> dict:
    """Исход «без докупки» по свечам после входа."""
    side = cyc["side"]
    stop, tp = cyc["stop0"], cyc["tp0"]
    # старт — со следующей минуты после филла (по умолчанию), чтобы не поймать
    # движение до входа; include_entry_candle — верхняя/нижняя граница
    # чувствительности.
    after = [c for c in candles if c[0] >= cyc["open_ts"]]
    if include_entry_candle:
        before = [c for c in candles if c[0] < cyc["open_ts"]]
        if before:
            after = [before[-1]] + after
    if not after:
        return {"outcome": "no_data"}
    entry_minute = [c for c in candles if c[0] < cyc["open_ts"]]
    diag = None
    if entry_minute:
        c = entry_minute[-1]
        if side == "Buy":
            if c[3] <= stop:
                diag = "stop_in_entry_candle"
            elif c[2] >= tp:
                diag = "tp_in_entry_candle"
        else:
            if c[2] >= stop:
                diag = "stop_in_entry_candle"
            elif c[3] <= tp:
                diag = "tp_in_entry_candle"
    deadline = cyc["open_ts"] + HORIZON_MS
    for c in after:
        if c[0] > deadline:
            break
        _, _, high, low, _ = c
        if side == "Buy":
            if low <= stop:
                return {"outcome": "stop", "price": stop, "ts": c[0], "diag": diag}
            if high >= tp:
                return {"outcome": "tp", "price": tp, "ts": c[0], "diag": diag}
        else:
            if high >= stop:
                return {"outcome": "stop", "price": stop, "ts": c[0], "diag": diag}
            if low <= tp:
                return {"outcome": "tp", "price": tp, "ts": c[0], "diag": diag}
    last = [c for c in after if c[0] <= deadline]
    if not last:
        return {"outcome": "no_data"}
    return {"outcome": "open", "price": last[-1][4], "ts": last[-1][0], "diag": diag}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--json", default="")
    ap.add_argument("--sleep", type=float, default=0.15)
    ap.add_argument("--stops-only", action="store_true",
                    help="только стопы (разбор механизма, не для решения)")
    ap.add_argument("--entry-candle", action="store_true",
                    help="начинать с минуты входа (граница чувствительности)")
    args = ap.parse_args()

    cycles = load_cycles(args.days, stops_only=args.stops_only)
    print(f"циклов с докупкой{' и стопом' if args.stops_only else ''}: "
          f"{len(cycles)} за {args.days} дн.")

    rows = []
    skipped = Counter()
    for i, cyc in enumerate(cycles, 1):
        try:
            candles = fetch_klines(cyc["symbol"], cyc["open_ts"] - 120_000,
                                   cyc["open_ts"] + HORIZON_MS + 120_000)
        except Exception as exc:  # noqa: BLE001 — источник может не отдать историю
            skipped[f"{type(exc).__name__}"] += 1
            continue
        sim = simulate(cyc, candles, include_entry_candle=args.entry_candle)
        if sim.get("outcome") == "no_data":
            skipped["no_candles"] += 1
            continue
        pnl_cf = (sim["price"] - cyc["entry"]) * cyc["qty0"]
        if cyc["side"] == "Sell":
            pnl_cf = -pnl_cf
        pnl_cf -= cyc["notional0"] * FEE_RATE
        rows.append({**cyc, **sim, "pnl_cf": pnl_cf,
                     "pnl_cf_pct": 100 * pnl_cf / cyc["notional0"],
                     "actual_pnl_pct": 100 * cyc["actual_pnl"] / max(cyc["actual_notional"], 1e-9)})
        if args.sleep:
            time.sleep(args.sleep)
        if i % 20 == 0:
            print(f"  … {i}/{len(cycles)}")

    if not rows:
        print("нет данных для симуляции")
        return 1

    n = len(rows)
    act = [r["actual_pnl"] for r in rows]
    cf = [r["pnl_cf"] for r in rows]
    print(f"\nсимулировано: {n} | пропущено: {dict(skipped)}")
    print(f"\nфакт (с докупкой):   сумма {sum(act):+8.2f} USDT  средний {sum(act)/n:+.3f}")
    print(f"контрфакт (без DCA): сумма {sum(cf):+8.2f} USDT  средний {sum(cf)/n:+.3f}")
    print(f"разница: {sum(cf)-sum(act):+8.2f} USDT  ({(sum(cf)-sum(act))/n:+.3f} на цикл)")

    print("\nисходы контрфакта:")
    outc = Counter(r["outcome"] for r in rows)
    for k, v in outc.most_common():
        s = sum(r["pnl_cf"] for r in rows if r["outcome"] == k)
        print(f"  {k:6s} {v:3d} ({100*v/n:4.0f} %)  сумма {s:+8.2f}")

    print("\nпо источникам:")
    for src in ("midcap", "dmi5"):
        grp = [r for r in rows if (":dmi5:" in r["cycle_id"]) == (src == "dmi5")]
        if not grp:
            continue
        a = sum(r["actual_pnl"] for r in grp)
        c = sum(r["pnl_cf"] for r in grp)
        print(f"  {src:6s} n={len(grp):3d}  факт {a:+8.2f}  контрфакт {c:+8.2f}  разница {c-a:+8.2f}")

    print("\nпо сторонам:")
    for side in ("Buy", "Sell"):
        grp = [r for r in rows if r["side"] == side]
        if not grp:
            continue
        a = sum(r["actual_pnl"] for r in grp)
        c = sum(r["pnl_cf"] for r in grp)
        print(f"  {side:4s} n={len(grp):3d}  факт {a:+8.2f}  контрфакт {c:+8.2f}  разница {c-a:+8.2f}")

    print("\nпо фактическому исходу:")
    for reason in sorted({r["actual_reason"] for r in rows}):
        grp = [r for r in rows if r["actual_reason"] == reason]
        a = sum(r["actual_pnl"] for r in grp)
        c = sum(r["pnl_cf"] for r in grp)
        print(f"  {reason:16s} n={len(grp):3d}  факт {a:+8.2f}  без DCA {c:+8.2f}  "
              f"разница {c-a:+8.2f}  ({(c-a)/len(grp):+.3f}/цикл)")

    better = sum(1 for r in rows if r["pnl_cf"] > r["actual_pnl"] + 1e-9)
    worse = sum(1 for r in rows if r["pnl_cf"] < r["actual_pnl"] - 1e-9)
    print(f"\nбез докупки было бы лучше в {better} циклах, хуже в {worse}, "
          f"без изменений в {n-better-worse}")
    diag = Counter(r.get("diag") for r in rows if r.get("diag"))
    if diag:
        print(f"диагностика (движение в минуту входа, отброшено): {dict(diag)}")

    # крайние случаи
    rows.sort(key=lambda r: r["pnl_cf"] - r["actual_pnl"])
    print("\nгде докупка спасла сильнее всего:")
    for r in rows[-3:][::-1]:
        print(f"  {r['symbol']:14s} факт {r['actual_pnl']:+7.2f}  без DCA {r['pnl_cf']:+7.2f}  "
              f"({r['outcome']})")
    print("где докупка навредила сильнее всего:")
    for r in rows[:3]:
        print(f"  {r['symbol']:14s} факт {r['actual_pnl']:+7.2f}  без DCA {r['pnl_cf']:+7.2f}  "
              f"({r['outcome']})")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=1)
        print(f"\nдетали: {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
