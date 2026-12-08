#!/usr/bin/env python3
"""Проверка гипотезы «вход опаздывает»: не гоняемся ли за уже уехавшей ценой.

Для каждого входа считаем, насколько цена уже ушла в сторону сигнала за
3/5/15 минут до входа (по 1m-свечам), и смотрим форвардную доходность от
филла. Если чем сильнее уже уехало, тем хуже дальше — фильтр «не входить
после движения > X %» имеет смысл, и его можно проверить отдельно.

Запуск: python3 tools/chase_probe.py [--days 14] [--json out.json]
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
PRE_MIN = [3, 5, 15]
FWD_MIN = [15, 30, 60]
BUCKETS = [(-1e9, 0), (0, 1), (1, 2), (2, 4), (4, 1e9)]
THRESHOLDS = [0, 1, 2, 3, 4]
FEE_PCT = 0.10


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
        ts = int(o.get("open_ts") or 0)
        side = str(f.get("side") or "")
        if not (fill > 0 and ts > 0) or side not in ("Buy", "Sell"):
            continue
        out.append({"cycle_id": cid, "symbol": f.get("symbol"), "side": side,
                    "fill": fill, "open_ts": ts,
                    "source": "dmi5" if ":dmi5:" in cid else "midcap"})
    out.sort(key=lambda x: x["open_ts"])
    return out


def fetch(symbol: str, start_ms: int, end_ms: int) -> list[list[float]]:
    params = {"category": "linear", "symbol": symbol, "interval": "1",
              "start": start_ms, "end": end_ms, "limit": 300}
    req = urllib.request.Request(API + "?" + urllib.parse.urlencode(params),
                                 headers={"User-Agent": "midcap-chase/1"})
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
            raise RuntimeError(f"bybit {data.get('retCode')}")
        except (urllib.error.URLError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(1.0 * (attempt + 1))
    raise RuntimeError("bybit: нет свечей")


def signed(ret: float, side: str) -> float:
    return ret if side == "Buy" else -ret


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
            candles = fetch(e["symbol"], e["open_ts"] - 40 * 60_000,
                            e["open_ts"] + 70 * 60_000)
        except Exception:  # noqa: BLE001
            continue
        if not candles:
            continue
        pre = {}
        for m in PRE_MIN:
            upto = [c for c in candles if c[0] <= e["open_ts"] - m * 60_000]
            if not upto:
                continue
            ref = upto[-1][4]
            if ref > 0:
                pre[m] = signed(100 * (e["fill"] - ref) / ref, e["side"])
        fwd = {}
        for m in FWD_MIN:
            upto = [c for c in candles if c[0] <= e["open_ts"] + m * 60_000]
            if not upto:
                continue
            fwd[m] = signed(100 * (upto[-1][4] - e["fill"]) / e["fill"], e["side"])
        if 5 in pre and 60 in fwd:
            rows.append({**e, "pre": pre, "fwd": fwd})
        if args.sleep:
            time.sleep(args.sleep)
        if i % 150 == 0:
            print(f"  … {i}/{len(entries)}")

    if not rows:
        print("нет данных")
        return 1
    n = len(rows)
    print(f"симулировано: {n}\n")

    for m in PRE_MIN:
        v = [r["pre"][m] for r in rows if m in r["pre"]]
        print(f"движение за {m:2d} мин до входа: медиана {st.median(v):+5.2f}%  "
              f"среднее {st.mean(v):+5.2f}%  >0: {100*sum(1 for x in v if x>0)/len(v):.0f}%")

    print("\nфорвард от филла по величине prior-движения (5 мин):")
    print(f"{'pre 5м':>14} | {'n':>4} | {'fwd 15м':>9} {'fwd 60м':>9}")
    for lo, hi in BUCKETS:
        grp = [r for r in rows if lo <= r["pre"][5] < hi]
        if not grp:
            continue
        f15 = [r["fwd"][15] for r in grp if 15 in r["fwd"]]
        f60 = [r["fwd"][60] for r in grp]
        label = f"{lo:+.0f}…{hi:+.0f}%" if hi < 1e8 else f"> {lo:+.0f}%"
        print(f"{label:>14} | {len(grp):4d} | {st.mean(f15):+8.3f}% {st.mean(f60):+8.3f}%")

    print("\nфильтр «пропускать, если за 5 мин уже ушло больше X» (fwd 60м):")
    base = st.mean([r["fwd"][60] for r in rows])
    print(f"  без фильтра: n={n} средний {base:+.3f}% сумма {sum(r['fwd'][60] for r in rows):+.1f}%")
    for th in THRESHOLDS:
        kept = [r for r in rows if r["pre"][5] <= th]
        drop = [r for r in rows if r["pre"][5] > th]
        if not kept:
            continue
        m = st.mean([r["fwd"][60] for r in kept])
        print(f"  X={th}%: осталось {len(kept):4d}, пропущено {len(drop):3d}, "
              f"средний {m:+.3f}% ({(m-base)*100:+.0f} б.п.), "
              f"сумма {sum(r['fwd'][60] for r in kept):+.1f}%")

    print("\nто же по источникам (fwd 60м, без фильтра / при X=2%):")
    for src in ("midcap", "dmi5"):
        grp = [r for r in rows if r["source"] == src]
        if not grp:
            continue
        kept = [r for r in grp if r["pre"][5] <= 2]
        print(f"  {src:6s} n={len(grp):3d}  {st.mean([r['fwd'][60] for r in grp]):+.3f}%  "
              f"→  n={len(kept):3d}  {st.mean([r['fwd'][60] for r in kept]):+.3f}%")

    # Спирмен: связь prior и forward
    xs = [r["pre"][5] for r in rows]
    ys = [r["fwd"][60] for r in rows]
    def rank(v):
        order = sorted(range(len(v)), key=lambda i: v[i])
        rk = [0.0] * len(v)
        for pos, i in enumerate(order):
            rk[i] = pos
        return rk
    rx, ry = rank(xs), rank(ys)
    mx, my = st.mean(rx), st.mean(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=False))
    den = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    print(f"\nСпирмен(pre 5м, fwd 60м): {cov/den if den else 0:+.3f}")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False)
        print(f"детали: {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
