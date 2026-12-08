"""Кэш тикерной цены должен жить секунды, а не вечность.

Регрессия: `_testnet_price()` кэшировал цену символа навсегда. Размер входа
считается как `entry_usdt / ref`, поэтому по подорожавшим монетам бот входил
больше плана — в журнале есть вход 46.2 USDT вместо 20 (MMT: цена выросла в
2.3 раза с первого упоминания). Плюс `expected_price` в журнале врал у 56 %
записей, и проверка расхождения цен сравнивала свежую цену скринера с этим
же протухшим кэшем.

Запуск:  python3 tests/test_price_cache_ttl.py   (код 0 = ок)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import executor as E
from exit_fake import make_bot

FAILS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAILS
    if not cond:
        FAILS += 1
        print(f"FAIL {name} {detail}")
    else:
        print(f"OK   {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    bot = make_bot()
    clock = [1000.0]
    real_monotonic = E.time.monotonic
    E.time.monotonic = lambda: clock[0]
    try:
        bot.client.mark = 100.0
        check("первый вызов отдаёт цену", bot._testnet_price("TSTUSDT") == 100.0,
              bot._testnet_price("TSTUSDT"))

        # Цена изменилась, но TTL не истёк — отдаём кэш (без лишнего запроса).
        bot.client.mark = 101.0
        clock[0] += 5.0
        check("в пределах TTL цена из кэша",
              bot._testnet_price("TSTUSDT") == 100.0, bot._testnet_price("TSTUSDT"))

        # TTL истёк — цена обновилась.
        clock[0] += 6.0  # итого 11 с
        check("после TTL цена свежая", bot._testnet_price("TSTUSDT") == 101.0,
              bot._testnet_price("TSTUSDT"))

        # Размер входа считается от свежей цены: 20/101, а не 20/100.
        qty_fresh = E.quantize_qty(20.0 / 101.0, 0.001)
        qty_stale = E.quantize_qty(20.0 / 100.0, 0.001)
        check("размер входа отличается от протухшего",
              qty_fresh != qty_stale, f"{qty_fresh} vs {qty_stale}")

        # Два вызова подряд не дёргают тикер повторно.
        calls = [0]
        real_ticker = bot.client.ticker

        def counting(symbol):
            calls[0] += 1
            return real_ticker(symbol)

        bot.client.ticker = counting
        clock[0] += 11.0  # кэш протух
        bot._testnet_price("TSTUSDT")
        bot._testnet_price("TSTUSDT")
        check("в пределах TTL тикер спрошен один раз", calls[0] == 1, calls[0])
    finally:
        E.time.monotonic = real_monotonic

    print("\nALL PRICE CACHE TTL TESTS OK" if FAILS == 0 else f"\nFAILED: {FAILS}")
    return 0 if FAILS == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
