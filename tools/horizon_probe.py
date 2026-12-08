#!/usr/bin/env python3
"""Есть ли у сигналов edge на каком-либо горизонте.

Берём входы бота и считаем форвардную доходность в направлении сигнала на
15/30/60/240 мин — от цены сигнала (expected_price) и от фактического филла.
Без стопов и тейков: это тест предсказательной силы, а не стратегии.

Если средняя форвардная доходность в направлении сигнала ≈ 0, геометрия
стопа/тейка не спасёт: настраивать нечего.

Запуск: python3 tools/horizon_probe.py [--days 14] [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import math
import statistics as st
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

KY = timezone(timedelta(hours=3))
API = "https://api.bybit.com/v5/market/kline"
HORIZONS_MIN = [15, 30, 60, 240]
FEE_PCT = 0.10


def load_entries(days: int) -> list[dict]:
    cut = int((datetime.now(KY) - timedelta(days=days)).timestamp() * 1000)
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
    for cid, f in filled.items():
        c = closed.get(cid)
        o = opened.get(cid) or {}
        if not c or int(c.get("ts") or 0) < cut:
            continue
        fill = float(f.get("avg_fill_price") or 0)
        sig = float(f.get("expected_price") or 0)
        ts = int(o.get("open_ts") or f.get("ts") or 0)
        side = str(f.get("side") or "")
        if not (fill > 0 and sig > 0 and ts > 0) or side not in ("Buy", "Sell"):
            continue
        out.append({"cycle_id": cid, "symbol": f.get("symbol"), "side": side,
                    "fill": fill, "sig": sig, "open_ts": ts,
                    "source": "dmi5" if ":dmi5:" in cid else "midcap"})
    out.sort(key=lambda x: x["open_ts"])
    return out


def fetch(symbol: str, start_ms: int, end_ms: int) -> list[list[float]]:
    params = {"category": "linear", "symbol": symbol, "interval": "1",
              "start": start_ms, "end": end_ms, "limit": 300}
    req = urllib.request.Request(API + "?" + urllib.parse.urlencode(params),
                                 headers={"User-Agent": "midcap-horizon/1"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8"))
            if data.get("retCode") == 0:
                rows = data["result"]["list"]
                rows.reverse()
                return [[int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4])]
                        for x in rows]
            if data.get("retCode") == 10006:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise RuntimeError(f"bybit {data.get('retCode')}: {data.get('retMsg')}")
        except (urllib.error.URLError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(1.0 * (attempt + 1))
    raise RuntimeError("bybit: не удалось получить свечи")


def fwd_pct(entry: float, close: float, side: str) -> float:
    r = 100 * (close - entry) / entry
    return r if side == "Buy" else -r


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--json", default="")
    ap.add_argument("--sleep", type=float, default=0.1)
    args = ap.parse_args()

    entries = load_entries(args.days)
    print(f"входов за {args.days} дн.: {len(entries)}")

    rows = []
    for i, e in enumerate(entries, 1):
        try:
            candles = fetch(e["symbol"], e["open_ts"] - 120_000,
                            e["open_ts"] + max(HORIZONS_MIN) * 60_000 + 120_000)
        except Exception:  # noqa: BLE001
            continue
        if not candles:
            continue
        by_h = {}
        for h in HORIZONS_MIN:
            target = e["open_ts"] + h * 60_000
            up_to = [c for c in candles if c[0] <= target]
            if not up_to:
                continue
            close = up_to[-1][4]
            by_h[h] = {"sig": fwd_pct(e["sig"], close, e["side"]),
                       "fill": fwd_pct(e["fill"], close, e["side"])}
        rows.append({**e, "h": by_h})
        if args.sleep:
            time.sleep(args.sleep)
        if i % 150 == 0:
            print(f"  … {i}/{len(entries)}")

    if not rows:
        print("нет данных")
        return 1

    print(f"симулировано: {len(rows)}\n")
    print(f"{'горизонт':>9} | {'n':>4} | {'от сигнала':>11} {'t':>6} {'>0':>5} | "
          f"{'от филла':>11} {'t':>6}")
    for h in HORIZONS_MIN:
        grp = [r for r in rows if h in r["h"]]
        if not grp:
            continue
        sig = [r["h"][h]["sig"] for r in grp]
        fil = [r["h"][h]["fill"] for r in grp]
        m = st.mean(sig)
        t = m / (st.stdev(sig) / math.sqrt(len(sig)))
        mf = st.mean(fil)
        tf = mf / (st.stdev(fil) / math.sqrt(len(fil)))
        print(f"{h:>7} мин | {len(grp):4d} | {m:+10.3f}% {t:+6.2f} "
              f"{100*sum(1 for x in sig if x>0)/len(sig):4.0f}% | "
              f"{mf:+10.3f}% {tf:+6.2f}")

    print(f"\nминус комиссия {FEE_PCT:.2f} % (вход+выход):")
    for h in HORIZONS_MIN:
        grp = [r for r in rows if h in r["h"]]
        if not grp:
            continue
        fil = [r["h"][h]["fill"] - FEE_PCT for r in grp]
        print(f"  {h:>3} мин: {st.mean(fil):+.3f}% на сделку")

    print("\nпо источникам (от филла, минус комиссия):")
    for src in ("midcap", "dmi5"):
        grp = [r for r in rows if r["source"] == src]
        if not grp:
            continue
        cells = []
        for h in HORIZONS_MIN:
            v = [r["h"][h]["fill"] - FEE_PCT for r in grp if h in r["h"]]
            cells.append(f"{h}м {st.mean(v):+.3f}%" if v else f"{h}м —")
        print(f"  {src:6s} n={len(grp):3d}  " + "  ".join(cells))

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False)
        print(f"\nдетали: {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
