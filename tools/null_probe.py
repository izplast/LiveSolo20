#!/usr/bin/env python3
"""Отличается ли выбор скринера от случайного входа.

Вопрос: сигнал вообще что-то отбирает, или это лотерея? Для каждого реального
входа строим контрфактические входы и сравниваем форвардную доходность в
направлении сделки на 15/30/60/240 мин.

Руки (arms):
  0. реальный вход (база);
  1. тот же символ, та же минута, ПРОТИВОПОЛОЖНАЯ сторона (тест направления);
  2. ТОТ ЖЕ символ, СЛУЧАЙНАЯ минута ±4 ч (тест тайминга);
  3. СЛУЧАЙНЫЙ символ в ту же минуту, та же сторона (тест выбора монеты);
  4. случайный символ + случайная минута + случайная сторона (полный ноль).

Все цены — от закрытия минуты сигнала, у всех рук одинаково, поэтому разница
между реальным и контрфактическим входом — это чистый эффект отбора, без
стоимости исполнения (комиссия в обеих руках одна и та же, в разнице её нет).
Реальный вход от фактического филла показывается отдельно — это то, что бот
реально получает, включая проскальзывание.

Знак «+» = в пользу сделки. Комиссия 0.10 % в разнице не участвует.

Запуск: python3 tools/null_probe.py [--days 14] [--draws 5] [--json out.json]
"""
from __future__ import annotations

import argparse
import bisect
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
HORIZONS = [15, 30, 60, 240]
FEE_PCT = 0.10
PRE_MIN = 240          # сколько минут до входа качаем
POST_MIN = 480         # сколько после (240 форварда + запас)
SHUFFLE_SPAN = 240     # ±минут для «случайной минуты»
SHUFFLE_GUARD = 30     # не берём минуты ближе ±30 мин к реальному входу


# ── данные журнала ───────────────────────────────────────────────────────────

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
    for cid, f in filled.items():
        o, c = opened.get(cid), closed.get(cid)
        if not (o and c):
            continue
        if int(c.get("ts") or 0) < cut:
            continue
        ts = int(o.get("open_ts") or 0)
        fill = float(f.get("avg_fill_price") or 0)
        side = str(f.get("side") or "")
        if not (ts > 0 and fill > 0) or side not in ("Buy", "Sell"):
            continue
        out.append({"cycle_id": cid, "symbol": str(f.get("symbol")), "side": side,
                    "ts": ts, "fill": fill,
                    "source": "dmi5" if ":dmi5:" in cid else "midcap"})
    out.sort(key=lambda x: x["ts"])
    return out


# ── свечи: посимвольный кэш с догрузкой пропусков ────────────────────────────

class CandleCache:
    def __init__(self, sleep: float = 0.12) -> None:
        self.data: dict[str, dict[int, float]] = {}   # symbol → {минута: close}
        self.sleep = sleep
        self.requests = 0
        self.failed = 0

    def _fetch(self, symbol: str, start: int, end: int, limit: int) -> list[list[str]]:
        params = {"category": "linear", "symbol": symbol, "interval": "1",
                  "start": start, "end": end, "limit": limit}
        req = urllib.request.Request(API + "?" + urllib.parse.urlencode(params),
                                     headers={"User-Agent": "midcap-null/1"})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=25) as r:
                    data = json.loads(r.read().decode("utf-8"))
                if data.get("retCode") == 0:
                    return data["result"]["list"]
                if data.get("retCode") == 10006:          # rate limit
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise RuntimeError(f"bybit {data.get('retCode')}: {data.get('retMsg')}")
            except (urllib.error.URLError, TimeoutError, OSError):
                if attempt == 3:
                    raise
                time.sleep(1.0 * (attempt + 1))
        raise RuntimeError("bybit: не удалось получить свечи")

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
                    rows = self._fetch(symbol, cur, stop, 1000)
                except Exception:                        # noqa: BLE001
                    self.failed += 1
                    rows = []
                self.requests += 1
                for x in rows:                            # [start,o,h,l,c,...]
                    d[int(x[0])] = float(x[4])
                cur = stop + MIN_MS
                if self.sleep:
                    time.sleep(self.sleep)

    def close(self, symbol: str, minute: int) -> float | None:
        return self.data.get(symbol, {}).get(minute)


# ── метрики ──────────────────────────────────────────────────────────────────

def signed_pct(side: str, ref: float, px: float) -> float:
    r = 100.0 * (px - ref) / ref
    return r if side == "Buy" else -r


def fwd(cache: CandleCache, symbol: str, side: str, minute: int, h: int) -> float | None:
    ref = cache.close(symbol, minute)
    px = cache.close(symbol, minute + h * MIN_MS)
    if ref is None or px is None or ref <= 0:
        return None
    return signed_pct(side, ref, px)


def stats(diff: list[float]) -> dict:
    n = len(diff)
    if n < 2:
        return {"n": n}
    m = st.mean(diff)
    sd = st.stdev(diff)
    se = sd / math.sqrt(n)
    wins = sum(1 for x in diff if x > 0)
    # биномиальный z против 50/50
    z = (wins - n / 2) / math.sqrt(n * 0.25) if n else 0.0
    return {"n": n, "mean": m, "se": se, "t": m / se if se else 0.0,
            "lo": m - 1.96 * se, "hi": m + 1.96 * se,
            "median": st.median(diff), "win": 100.0 * wins / n, "z": z}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--draws", type=int, default=5)
    ap.add_argument("--seed", type=int, default=20261124)
    ap.add_argument("--json", default="")
    ap.add_argument("--sleep", type=float, default=0.12)
    args = ap.parse_args()

    rng = random.Random(args.seed)
    entries = load_entries(args.days)
    print(f"входов за {args.days} дн.: {len(entries)}")

    # ── качаем окно вокруг каждого входа ─────────────────────────────────────
    # Окна вокруг входов одного символа склеиваем в кластеры: если между
    # входами меньше 12 ч, тянем один непрерывный кусок, иначе — отдельные.
    # Иначе для символа с 43 входами за 14 дней пришлось бы качать все 14 дней.
    cache = CandleCache(sleep=args.sleep)
    per_sym: dict[str, list[int]] = {}
    for e in entries:
        per_sym.setdefault(e["symbol"], []).append(e["ts"])
    CLASTER_GAP = 720 * MIN_MS
    plan: list[tuple[str, int, int]] = []
    for s, ts_list in sorted(per_sym.items()):
        ts_list.sort()
        a = b = ts_list[0]
        for t in ts_list[1:]:
            if t - b <= CLASTER_GAP:
                b = t
            else:
                plan.append((s, a, b))
                a = b = t
        plan.append((s, a, b))
    print(f"символов {len(per_sym)}, окон {len(plan)}")
    for i, (s, a, b) in enumerate(plan, 1):
        cache.ensure(s, a - PRE_MIN * MIN_MS, b + POST_MIN * MIN_MS)
        if i % 100 == 0:
            print(f"  свечи … {i}/{len(plan)} окон, запросов {cache.requests}")
    print(f"свечи: запросов {cache.requests}, ошибок {cache.failed}")

    # ── вселенная «что скринер торговал рядом по времени» ────────────────────
    sym_ts: dict[str, list[int]] = {}
    for e in entries:
        sym_ts.setdefault(e["symbol"], []).append(e["ts"])
    for v in sym_ts.values():
        v.sort()
    uni_cache: dict[int, list[str]] = {}

    def nearby_universe(ts: int) -> list[str]:
        """Символы с входами в пределах ±6 ч — то, из чего скринер выбирал."""
        hit = uni_cache.get(ts)
        if hit is not None:
            return hit
        lo, hi = ts - 360 * MIN_MS, ts + 360 * MIN_MS
        out = []
        for s, ts_list in sym_ts.items():
            i = bisect.bisect_left(ts_list, lo)
            if i < len(ts_list) and ts_list[i] <= hi:
                out.append(s)
        out.sort()
        uni_cache[ts] = out
        return out

    minute = lambda ts: ts - ts % MIN_MS                       # noqa: E731

    rows = []
    for e in entries:
        t = minute(e["ts"])
        base = {}
        for h in HORIZONS:
            base[h] = fwd(cache, e["symbol"], e["side"], t, h)
        if all(v is None for v in base.values()):
            continue
        rows.append({**e, "minute": t, "base": base,
                     "arms": {n: {} for n in ("symbol", "time", "full", "placebo")}})

    rows = [r for r in rows if any(v is not None for v in r["base"].values())]
    print(f"с данными: {len(rows)}\n")

    # ── руки ────────────────────────────────────────────────────────────────
    arms = {name: {h: [] for h in HORIZONS} for name in
            ("symbol", "time", "full", "placebo")}
    base_by_h = {h: [] for h in HORIZONS}
    flip_by_h = {h: [] for h in HORIZONS}
    fill_by_h = {h: [] for h in HORIZONS}
    skipped = {"symbol": 0, "time": 0, "full": 0, "placebo": 0}

    for e in rows:
        t, side, sym = e["minute"], e["side"], e["symbol"]
        universe = [s for s in nearby_universe(t) if s != sym]
        for h in HORIZONS:
            b = e["base"][h]
            if b is None:
                continue
            base_by_h[h].append(b)
            flip_by_h[h].append(-b)
            fill = cache.close(sym, t)
            if fill:
                px = cache.close(sym, t + h * MIN_MS)
                if px:
                    fill_by_h[h].append(signed_pct(side, e["fill"], px))

            # 1) случайный символ в ту же минуту, та же сторона
            cand = [s for s in universe if fwd(cache, s, side, t, h) is not None]
            if cand:
                picks = [fwd(cache, s, side, t, h) for s in rng.sample(
                    cand, min(args.draws, len(cand)))]
                val = st.mean(picks)
                arms["symbol"][h].append((b, val))
                e["arms"]["symbol"][h] = (b, val)
            else:
                skipped["symbol"] += 1

            # 2) тот же символ, случайная минута ±4 ч, та же сторона.
            # Заодно берём вторую независимую выборку минут — это плацебо:
            # разница «случайное − случайное» обязана быть нулём. Если плацебо
            # тоже уходит в минус, значит оценщик смещён (разные базы процентов
            # на разных уровнях цены), а не скринер плохой.
            picks = []
            for _ in range(args.draws * 12):
                dt = rng.randint(-SHUFFLE_SPAN, SHUFFLE_SPAN)
                if abs(dt) < SHUFFLE_GUARD:
                    continue
                v = fwd(cache, sym, side, t + dt * MIN_MS, h)
                if v is not None:
                    picks.append(v)
                if len(picks) >= args.draws * 2:
                    break
            if len(picks) >= 2:
                half = len(picks) // 2
                val = st.mean(picks[:half])
                arms["time"][h].append((b, val))
                e["arms"]["time"][h] = (b, val)
                if len(picks) - half >= 2:
                    p1, p2 = st.mean(picks[:half]), st.mean(picks[half:])
                    arms["placebo"][h].append((p1, p2))
                    e["arms"]["placebo"][h] = (p1, p2)
                else:
                    skipped["placebo"] += 1
            else:
                skipped["time"] += 1

            # 3) случайный символ + случайная минута + случайная сторона
            picks = []
            for _ in range(args.draws * 6):
                s2 = rng.choice(universe) if universe else None
                if not s2:
                    continue
                dt = rng.randint(-SHUFFLE_SPAN, SHUFFLE_SPAN)
                v = fwd(cache, s2, rng.choice(("Buy", "Sell")),
                        t + dt * MIN_MS, h)
                if v is not None:
                    picks.append(v)
                if len(picks) >= args.draws:
                    break
            if picks:
                val = st.mean(picks)
                arms["full"][h].append((b, val))
                e["arms"]["full"][h] = (b, val)
            else:
                skipped["full"] += 1

    if not base_by_h[HORIZONS[0]]:
        print("нет данных")
        return 1

    # ── вывод ───────────────────────────────────────────────────────────────
    print("реальный вход против фактического филла (что бот получает на самом деле):")
    print(f"{'горизонт':>9} | {'n':>4} | {'от минуты':>10} | {'от филла':>10} | слиппедж")
    for h in HORIZONS:
        if not base_by_h[h]:
            continue
        m0 = st.mean(base_by_h[h])
        mf = st.mean(fill_by_h[h]) if fill_by_h[h] else float("nan")
        print(f"{h:>7} мин | {len(base_by_h[h]):4d} | {m0:+9.3f}% | {mf:+9.3f}% | "
              f"{mf - m0:+.3f} п.п.")

    print("\nтест направления (реальный вход против флипа):")
    print(f"{'горизонт':>9} | {'n':>4} | {'реальный':>10} | {'флип':>10} | разница, п.п.")
    for h in HORIZONS:
        if not base_by_h[h]:
            continue
        m0 = st.mean(base_by_h[h])
        print(f"{h:>7} мин | {len(base_by_h[h]):4d} | {m0:+9.3f}% | {-m0:+9.3f}% | "
              f"{2 * m0:+8.3f}")

    titles = {"symbol": "выбор монеты (тот же час, случайный символ)",
              "time": "тайминг (тот же символ, случайная минута ±4 ч)",
              "full": "полный ноль (символ + минута + сторона)",
              "placebo": "контроль оценщика: случайная минута против случайной "
                         "(разница обязана быть нулём)"}
    results = {}
    for name in ("symbol", "time", "full", "placebo"):
        print(f"\n{titles[name]}:")
        print(f"{'горизонт':>9} | {'n':>4} | {'реальный':>10} | {'случайный':>10} | "
              f"{'разница':>9} | {'t':>6} | {'выигр.':>6}")
        for h in HORIZONS:
            pairs = arms[name][h]
            if len(pairs) < 5:
                continue
            diff = [a - b for a, b in pairs]
            s = stats(diff)
            results[(name, h)] = s
            print(f"{h:>7} мин | {s['n']:4d} | {st.mean([a for a, _ in pairs]):+9.3f}% | "
                  f"{st.mean([b for _, b in pairs]):+9.3f}% | {s['mean']:+8.3f} | "
                  f"{s['t']:+6.2f} | {s['win']:5.0f}%")

    print("\n95 % ДИ разницы (если 0 внутри — отбор неотличим от случайного):")
    for (name, h), s in results.items():
        lbl = {"symbol": "монета", "time": "тайминг", "full": "полный",
               "placebo": "плацебо"}[name]
        print(f"  {lbl:7s} {h:>3} мин: {s['mean']:+.3f} п.п.  "
              f"[{s['lo']:+.3f}, {s['hi']:+.3f}]  медиана {s['median']:+.3f}  "
              f"n={s['n']}  пропущено {skipped[name]}")

    print("\nпо источникам (разница реальный − случайный, выбор монеты):")
    print(f"{'источник':>8} | {'n':>4} | " + " | ".join(f"{h:>4}м" for h in HORIZONS))
    for src in ("midcap", "dmi5"):
        sub = [r for r in rows if r["source"] == src]
        if not sub:
            continue
        cells = []
        for h in HORIZONS:
            d = [p[0] - p[1] for p in (r["arms"]["symbol"].get(h) for r in sub) if p]
            cells.append(f"{st.mean(d):+.2f}" if d else "—")
        print(f"{src:>8} | {len(sub):4d} | " + " | ".join(f"{c:>6}" for c in cells))

    print("\nдоля входов, где реальный вход обыграл случайный (50 % = монетка):")
    for name in ("symbol", "time", "full", "placebo"):
        for h in HORIZONS:
            s = results.get((name, h))
            if not s:
                continue
            lbl = {"symbol": "монета", "time": "тайминг", "full": "полный",
               "placebo": "плацебо"}[name]
            print(f"  {lbl:7s} {h:>3} мин: {s['win']:5.1f}%  (z={s['z']:+.2f})")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({f"{k[0]}_{k[1]}": v for k, v in results.items()},
                      f, ensure_ascii=False, indent=1)
        print(f"\nдетали: {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
