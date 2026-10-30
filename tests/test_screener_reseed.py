"""Screener: догон истории после сбоя seed (DNS/429 на старте).

Симптом: seed_history терпит неудачу по всем символам, кладёт пустые deque и
никогда не повторяет попытку. 1m история восстанавливается с WS за ~20 минут,
а 15m — за 22 закрытых 15m-бара, то есть ~5.5 часа. Всё это время символы
отклоняются как `no_history` и сигналов по ним нет.

Живой случай 2026-10-30 08:33: DNS-сбой -> `Seed готово: 23/519`, и через
35 минут всё ещё `no_history: 496`.

Тест держит инвариант: пока история неполная, скринер повторяет seed с
бэкоффом и без шторма запросов, а как только сеть вернулась — кэши
заполняются, и символ снова оценивается.

Запуск:  python3 tests/test_screener_reseed.py   (код 0 = ок)
"""
import asyncio
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import live_screener_midcap as M  # noqa: E402
from tools.screener_common import min_history_15m, min_history_1m  # noqa: E402

FAILS = []
CALLS = {"n": 0}
NET_UP = {"ok": False}


def check(name, cond, got=None):
    if cond:
        print(f"ok   {name}")
    else:
        print(f"FAIL {name} got={got}")
        FAILS.append(name)


def bars(interval_ms: int, need: int) -> list:
    """Закрытые бары: последний закрылся минуту назад."""
    now_ms = int(time.time() * 1000)
    end = (now_ms // interval_ms) * interval_ms - interval_ms
    out = []
    price = 100.0
    for i in range(need, 0, -1):
        ts = end - (i - 1) * interval_ms
        out.append([ts, price, price * 1.001, price * 0.999, price, 1000.0])
    return out


def fake_fetch(_base, _sym, interval, limit):
    CALLS["n"] += 1
    if not NET_UP["ok"]:
        raise RuntimeError("NameResolutionError: Temporary failure in name resolution")
    return bars(60_000 if interval == "1" else 900_000, max(limit, 30))


M.fetch_klines_rest = fake_fetch  # сеть подменяем целиком, тест офлайновый


def make_screener(symbols):
    s = M.MidcapScreener(concurrency=2, duration_sec=1, interval_sec=1,
                         csv_path="sig.csv", timeline_path="tl.csv")
    s.symbols = list(symbols)
    s.rank_map = {sym: i for i, sym in enumerate(symbols)}
    return s


async def scenario():
    s = make_screener(["AAAUSDT", "BBBUSDT"])
    min1 = min_history_1m(s.natr_period, s.uhlo_length)
    min15 = min_history_15m(s.uhlo_length_15m)

    # 1) сеть лежит: seed не удался, кэши пустые
    await s.seed_history()
    check("seed failed -> caches empty",
          all(len(s.klines_cache[sym]) == 0 for sym in s.symbols),
          {sym: len(s.klines_cache[sym]) for sym in s.symbols})
    check("failed seed -> symbol rejected as no_history",
          s._evaluate_symbol("AAAUSDT")[3] == "no_history")

    # 2) сеть вернулась: догон обязан добрать историю
    NET_UP["ok"] = True
    check("reseed_missing exists", hasattr(s, "reseed_missing"))
    if not hasattr(s, "reseed_missing"):
        return
    filled = await s.reseed_missing()
    check("reseed reports filled symbols", filled >= 1, filled)
    for sym in s.symbols:
        n1 = len(s.klines_cache[sym])
        n15 = len(s.klines_cache_15m[sym])
        check(f"{sym}: 1m history >= {min1}", n1 >= min1, n1)
        check(f"{sym}: 15m history >= {min15}", n15 >= min15, n15)

    # 3) бэкофф: сразу после успеха повторного сёрфа нет
    before = CALLS["n"]
    await s.reseed_missing()
    check("no refetch when history is already sufficient", CALLS["n"] == before,
          CALLS["n"] - before)

    # 4) сеть снова упала -> попытки повторяются, но не на каждом такте
    s2 = make_screener(["CCCUSDT"])
    NET_UP["ok"] = False
    await s2.seed_history()
    first = await s2.reseed_missing()
    n_after_first_sweep = CALLS["n"]
    second = await s2.reseed_missing()
    check("failed reseed attempts are rate-limited (backoff)",
          CALLS["n"] == n_after_first_sweep,
          {"first": first, "second": second, "calls_delta": CALLS["n"] - n_after_first_sweep})

    # 5) и после бэкоффа попытка всё же повторяется (не «сдался навсегда»)
    if hasattr(s2, "_next_reseed_ts"):
        s2._next_reseed_ts = 0.0  # эмулируем истёкший бэкофф
        await s2.reseed_missing()
        check("reseed retries after backoff window", CALLS["n"] > n_after_first_sweep,
              CALLS["n"] - n_after_first_sweep)


asyncio.run(scenario())

print()
if FAILS:
    print(f"FAILED: {len(FAILS)} -> {FAILS}")
    raise SystemExit(1)
print("all screener reseed checks passed")
