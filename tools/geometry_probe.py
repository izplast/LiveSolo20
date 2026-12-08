#!/usr/bin/env python3
"""Геометрия входа: где стоит TP и стоп относительно реального хода цены.

Для каждого закрытого цикла берём фактический вход и фактический стоп, затем
по 1m-свечам Bybit смотрим:
  * MFE/MAE за 60 мин — насколько цена уходила в плюс и в минус;
  * что было бы при другом TP (стоп как есть) и при другом стопе (TP 1.2 %);
  * устойчивость: первые 7 дней (train) против последних 7 (test).

Это описательный срез геометрии, а не бэктест стратегии: DCA, трейлинг и
подтяжка стопа не моделируются, комиссия 0.10 % от номинала.

Запуск: python3 tools/geometry_probe.py [--days 14] [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import statistics as st
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone

KY = timezone(timedelta(hours=3))
API = "https://api.bybit.com/v5/market/kline"
HORIZON_MS = 60 * 60 * 1000
FEE_RATE = 0.0010
# Издержки живого контура (steps: 0, 26.11+): комиссия 0.055% за сторону,
# медианное проскальзывание stop-маркета 0.105%, TP исполняется лимиткой.
FEE_RT_PCT = 0.11
SL_SLIP_PCT = 0.10

TP_GRID = [0.5, 0.8, 1.0, 1.2, 1.5, 2.0, 3.0]
SL_GRID = [0.5, 0.8, 1.0, 1.2, 1.5, 2.0, 2.5, 3.0, 4.0]


def load_cycles(days: int, since_ms: int = 0) -> list[dict]:
    cut = int((datetime.now(KY) - timedelta(days=days)).timestamp() * 1000)
    cut = max(cut, since_ms)
    opened: dict[str, dict] = {}
    filled: dict[str, dict] = {}
    closed: dict[str, dict] = {}
    with open("logs/bot-events.jsonl", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            kind, cid = e.get("kind"), str(e.get("cycle_id") or "")
            if not cid:
                continue
            if kind == "cycle_opened":
                opened[cid] = e
            elif kind == "order_filled" and e.get("role") == "entry":
                filled.setdefault(cid, e)
            elif kind == "cycle_closed":
                closed[cid] = e

    out = []
    for cid, c in closed.items():
        if int(c.get("ts") or 0) < cut:
            continue
        o, f = opened.get(cid), filled.get(cid) or {}
        entry = float(f.get("avg_fill_price") or o.get("avg_price") or 0)
        qty = float(f.get("qty") or o.get("qty") or 0)
        stop0 = float(o.get("stop_level") or 0)
        ts = int(o.get("open_ts") or 0)
        side = str(c.get("side") or o.get("side") or "")
        if not (entry > 0 and qty > 0 and stop0 > 0 and ts > 0) or side not in ("Buy", "Sell"):
            continue
        out.append({"cycle_id": cid, "symbol": c.get("symbol"), "side": side,
                    "entry": entry, "qty": qty, "stop0": stop0, "open_ts": ts,
                    "notional": entry * qty,
                    "actual_pnl": float(c.get("pnl") or 0),
                    "actual_reason": str(c.get("exit_reason") or "")})
    out.sort(key=lambda x: x["open_ts"])
    return out


def fetch(symbol: str, start_ms: int, end_ms: int) -> list[list[float]]:
    params = {"category": "linear", "symbol": symbol, "interval": "1",
              "start": start_ms, "end": end_ms, "limit": 200}
    req = urllib.request.Request(API + "?" + urllib.parse.urlencode(params),
                                 headers={"User-Agent": "midcap-geometry/1"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8"))
            if data.get("retCode") == 0:
                rows = data["result"]["list"]
                rows.reverse()
                return [[int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4])]
                        for x in rows]
            if data.get("retCode") == 10006:      # rate limit
                time.sleep(2.0 * (attempt + 1))
                continue
            raise RuntimeError(f"bybit {data.get('retCode')}: {data.get('retMsg')}")
        except (urllib.error.URLError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(1.0 * (attempt + 1))
    raise RuntimeError("bybit: не удалось получить свечи")


def simulate(candles: list[list[float]], open_ts: int, side: str,
             entry: float, tp_pct: float, sl_pct: float,
             horizon_ms: int = HORIZON_MS, stop_on_touch: bool = True) -> dict:
    """Первый тач стопа или TP; тай-брейк — стоп (пессимистично)."""
    if side == "Buy":
        tp, sl = entry * (1 + tp_pct / 100), entry * (1 - sl_pct / 100)
    else:
        tp, sl = entry * (1 - tp_pct / 100), entry * (1 + sl_pct / 100)
    after = [c for c in candles if c[0] >= open_ts]
    if not after:
        return {"outcome": "no_data"}
    deadline = open_ts + horizon_ms
    mfe = mae = 0.0
    for c in after:
        if c[0] > deadline:
            break
        _, _, high, low, _ = c
        if side == "Buy":
            mfe = max(mfe, 100 * (high - entry) / entry)
            mae = min(mae, 100 * (low - entry) / entry)
            if stop_on_touch and low <= sl:
                return {"outcome": "sl", "price": sl, "mfe": mfe, "mae": mae}
            if stop_on_touch and high >= tp:
                return {"outcome": "tp", "price": tp, "mfe": mfe, "mae": mae}
        else:
            mfe = max(mfe, 100 * (entry - low) / entry)
            mae = min(mae, 100 * (entry - high) / entry)
            if stop_on_touch and high >= sl:
                return {"outcome": "sl", "price": sl, "mfe": mfe, "mae": mae}
            if stop_on_touch and low <= tp:
                return {"outcome": "tp", "price": tp, "mfe": mfe, "mae": mae}
    last = [c for c in after if c[0] <= deadline]
    if not last:
        return {"outcome": "no_data"}
    px = last[-1][4]
    return {"outcome": "open", "price": px, "mfe": mfe, "mae": mae}


def pnl_pct(cyc: dict, price: float) -> float:
    gross = 100 * (price - cyc["entry"]) / cyc["entry"]
    if cyc["side"] == "Sell":
        gross = -gross
    return gross - 100 * FEE_RATE


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    # Нижняя граница по киевскому времени (ISO, например 2026-11-26T07:37).
    ap.add_argument("--since", default="")
    ap.add_argument("--horizon-min", type=float, default=60.0,
                    help="горизонт симуляции; живой max_hold = 90 мин")
    ap.add_argument("--pairs", default="",
                    help="пары TP/SL через запятую, например 1.2/2.5,1.5/1.5")
    ap.add_argument("--json", default="")
    ap.add_argument("--sleep", type=float, default=0.12)
    args = ap.parse_args()

    since_ms = 0
    if args.since:
        since_ms = int(datetime.fromisoformat(args.since).replace(
            tzinfo=KY).timestamp() * 1000)
    horizon_ms = int(args.horizon_min * 60_000)
    pairs = []
    for spec in args.pairs.split(","):
        if spec.strip():
            tp_s, sl_s = spec.split("/")
            pairs.append((float(tp_s), float(sl_s)))

    cycles = load_cycles(args.days, since_ms)
    print(f"циклов за {args.days} дн.: {len(cycles)}")

    rows, skipped = [], Counter()
    for i, cyc in enumerate(cycles, 1):
        try:
            candles = fetch(cyc["symbol"], cyc["open_ts"] - 120_000,
                            cyc["open_ts"] + horizon_ms + 120_000)
        except Exception as exc:  # noqa: BLE001
            skipped[type(exc).__name__] += 1
            continue
        base = simulate(candles, cyc["open_ts"], cyc["side"], cyc["entry"],
                        1.2, 100 * (cyc["entry"] - cyc["stop0"]) / cyc["entry"]
                        if cyc["side"] == "Buy" else
                        100 * (cyc["stop0"] - cyc["entry"]) / cyc["entry"],
                        horizon_ms)
        if base.get("outcome") == "no_data":
            skipped["no_candles"] += 1
            continue
        tp_sweep = {}
        for tp in TP_GRID:
            sl_pct = (100 * (cyc["entry"] - cyc["stop0"]) / cyc["entry"]
                      if cyc["side"] == "Buy"
                      else 100 * (cyc["stop0"] - cyc["entry"]) / cyc["entry"])
            sim = simulate(candles, cyc["open_ts"], cyc["side"], cyc["entry"],
                           tp, sl_pct, horizon_ms)
            tp_sweep[tp] = pnl_pct(cyc, sim["price"]) if sim.get("price") else None
        sl_sweep = {}
        for sl in SL_GRID:
            sim = simulate(candles, cyc["open_ts"], cyc["side"], cyc["entry"],
                           1.2, sl, horizon_ms)
            sl_sweep[sl] = pnl_pct(cyc, sim["price"]) if sim.get("price") else None

        full = simulate(candles, cyc["open_ts"], cyc["side"], cyc["entry"],
                        0.0, 0.0, horizon_ms, stop_on_touch=False)
        pair_res = {}
        for tp, sl in pairs:
            sim = simulate(candles, cyc["open_ts"], cyc["side"], cyc["entry"],
                           tp, sl, horizon_ms)
            if not sim.get("price"):
                continue
            if sim["outcome"] == "tp":
                p = tp - FEE_RT_PCT
            elif sim["outcome"] == "sl":
                p = -sl - FEE_RT_PCT - SL_SLIP_PCT
            else:  # выход по времени / горизонту
                p = pnl_pct(cyc, sim["price"])
            pair_res[f"{tp:g}/{sl:g}"] = {"pnl": p, "outcome": sim["outcome"]}
        rows.append({**cyc, "mfe": base["mfe"], "mae": base["mae"],
                     "mfe_full": full["mfe"], "mae_full": full["mae"],
                     "base_outcome": base["outcome"],
                     "sl0_pct": 100 * abs(cyc["entry"] - cyc["stop0"]) / cyc["entry"],
                     "tp_sweep": tp_sweep, "sl_sweep": sl_sweep,
                    "pairs": pair_res})
        if args.sleep:
            time.sleep(args.sleep)
        if i % 100 == 0:
            print(f"  … {i}/{len(cycles)}")

    if not rows:
        print("нет данных")
        return 1

    n = len(rows)
    print(f"\nсимулировано {n} | пропущено {dict(skipped)}")
    print(f"стоп от входа: медиана {st.median([r['sl0_pct'] for r in rows]):.2f}% "
          f"p10 {sorted(r['sl0_pct'] for r in rows)[int(n*0.1)]:.2f}% "
          f"p90 {sorted(r['sl0_pct'] for r in rows)[int(n*0.9)]:.2f}%")

    print(f"\nMFE/MAE за {args.horizon_min:g} мин, весь путь (без выхода по тачу):")
    for lbl, key, _fn in (("MFE (в плюс)", "mfe_full", max),
                          ("MAE (в минус)", "mae_full", min)):
        v = [r[key] for r in rows]
        print(f"  {lbl:14s} медиана {st.median(v):+6.2f}%  p10 {sorted(v)[int(n*0.1)]:+6.2f}%  "
              f"p90 {sorted(v)[int(n*0.9)]:+6.2f}%")
    reach = sum(1 for r in rows if r["mfe_full"] >= 1.2)
    print(f"  доходило до +1.2 %: {reach}/{n} ({100*reach/n:.0f} %)")

    print("\nпервый тач при TP 1.2 % и фактическом стопе:")
    outc = Counter(r["base_outcome"] for r in rows)
    for k, v in outc.most_common():
        print(f"  {k:5s} {v:4d} ({100*v/n:4.0f} %)")

    def table(title: str, key: str, grid: list[float]) -> None:
        print(f"\n{title}")
        for g in grid:
            vals = [r[key][g] for r in rows if r[key].get(g) is not None]
            if not vals:
                continue
            print(f"  {g:4.1f}%  средний {st.mean(vals):+6.3f}%  сумма {sum(vals):+8.1f}%  "
                  f"плюсовых {100*sum(1 for x in vals if x > 0)/len(vals):3.0f}%")

    table("TP-свип (стоп фактический):", "tp_sweep", TP_GRID)
    table("SL-свип (TP 1.2 %):", "sl_sweep", SL_GRID)

    if pairs:
        print("\nпары TP/SL: факт на 1m, издержки 0.11% + SL-слип 0.10%")
        print("  TP/SL    n   WR(tp)  средний PnL   95% ДИ        безубыт. WR")
        c_l = FEE_RT_PCT + SL_SLIP_PCT
        for tp, sl in pairs:
            key = f"{tp:g}/{sl:g}"
            vals = [r["pairs"][key]["pnl"] for r in rows if key in r.get("pairs", {})]
            if not vals:
                continue
            m = st.mean(vals)
            sd = st.pstdev(vals) if len(vals) > 1 else 0.0
            ci = 1.96 * sd / (len(vals) ** 0.5)
            tps = sum(1 for r in rows if r.get("pairs", {}).get(key, {}).get("outcome") == "tp")
            be = (sl + c_l) / (tp + sl + c_l - FEE_RT_PCT)
            print(f"  {key:8s} {len(vals):3d}  {100*tps/len(vals):5.1f}%  {m:+6.3f}%  "
                  f"[{m-ci:+6.3f}, {m+ci:+6.3f}]   {100*be:5.1f}%")

    # устойчивость: первые 7 дней против последних 7
    cut = sorted(r["open_ts"] for r in rows)[n // 2]
    tr = [r for r in rows if r["open_ts"] < cut]
    te = [r for r in rows if r["open_ts"] >= cut]
    print(f"\nустойчивость (train {len(tr)} / test {len(te)}):")
    for key, grid, label in (("tp_sweep", TP_GRID, "TP"), ("sl_sweep", SL_GRID, "SL")):
        # key привязан как аргумент по умолчанию: замыкание на переменную
        # цикла читало бы её в момент вызова
        def mean_of(grp, g, key=key):
            v = [r[key][g] for r in grp if r[key].get(g) is not None]
            return st.mean(v) if v else float("nan")
        best = max(grid, key=lambda g: mean_of(tr, g))
        print(f"  {label}: лучший на train {best:.1f}% → train {mean_of(tr, best):+.3f}%  "
              f"test {mean_of(te, best):+.3f}%")
        base_g = 1.2
        print(f"     текущий {base_g:.1f}% → train {mean_of(tr, base_g):+.3f}%  "
              f"test {mean_of(te, base_g):+.3f}%")

    if pairs:
        print("  пары (train → test):")
        for tp, sl in pairs:
            key = f"{tp:g}/{sl:g}"

            def mean_pair(grp, key=key):
                v = [r["pairs"][key]["pnl"] for r in grp
                     if key in r.get("pairs", {})]
                return st.mean(v) if v else float("nan")

            print(f"    {key:8s} {mean_pair(tr):+.3f}% → {mean_pair(te):+.3f}%")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False)
        print(f"\nдетали: {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
