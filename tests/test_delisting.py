"""Тест делистинга (Шаг 5).

Проверяет:
  - fetch_bybit_instruments извлекает deliveryTime из ответа Bybit
  - refresh_tradability исключает символы со status != "Trading"
  - refresh_tradability исключает символы с deliveryTime в будущем

Запуск:  python3 tests/test_delisting.py   (код 0 = ок)
"""
import asyncio
import os
import sys
import time
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import live_screener_midcap as LSM

FAILS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAILS
    if not cond:
        FAILS += 1
        print(f"FAIL {name} {detail}")
    else:
        print(f"OK   {name}" + (f" — {detail}" if detail else ""))


def make_future_timestamp(days_ahead: int = 7) -> int:
    """Время в будущем на указанное число дней (мс)."""
    dt = datetime.now(timezone.utc) + timedelta(days=days_ahead)
    return int(dt.timestamp() * 1000)


class FakeBybitClient:
    """Фейк для _bybit_get: возвращает body["result"] (как реальный _bybit_get)."""

    def __init__(self, instruments: list):
        self.instruments = instruments
        self.call_count = 0

    def __call__(self, base: str, path: str, params: dict):
        self.call_count += 1
        if path == "/v5/market/instruments-info":
            return {"list": self.instruments, "nextPageCursor": None}
        return {"list": []}


def make_instrument(symbol: str, status: str = "Trading",
                    delivery_time: int | None = None,
                    symbol_type: str = "") -> dict:
    it = {
        "symbol": symbol,
        "contractType": "LinearPerpetual",
        "quoteCoin": "USDT",
        "status": status,
        "symbolType": symbol_type,
        "leverageFilter": {"maxLeverage": "100"},
    }
    if delivery_time is not None:
        it["deliveryTime"] = str(delivery_time)
    return it


def instruments_to_meta(instruments: list) -> dict:
    """Имитация результата fetch_bybit_instruments (ключи как в проде)."""
    out = {}
    for it in instruments:
        dt = it.get("deliveryTime")
        out[it["symbol"]] = {
            "status": it.get("status"),
            "baseCoin": it.get("baseCoin"),
            "symbolType": it.get("symbolType"),
            "maxLeverage": float(it["leverageFilter"]["maxLeverage"]),
            "deliveryTime": int(dt) if dt else None,
        }
    return out


def make_screener(symbols: list) -> "LSM.MidcapScreener":
    scr = LSM.MidcapScreener()
    scr.symbols = list(symbols)
    scr._blocked = {}
    scr._last_tradability_check = 0  # форсируем проверку
    return scr


async def run_refresh(instruments: list, symbols: list) -> tuple[int, list]:
    """Прогон refresh_tradability с подменой fetch_bybit_instruments."""
    screener = make_screener(symbols)
    orig = LSM.fetch_bybit_instruments
    LSM.fetch_bybit_instruments = lambda *a, **kw: instruments_to_meta(instruments)
    try:
        removed = await screener.refresh_tradability()
    finally:
        LSM.fetch_bybit_instruments = orig
    return removed, screener.symbols


def fetch_with(instruments: list) -> dict:
    """Прогон fetch_bybit_instruments с подменой _bybit_get."""
    orig = LSM._bybit_get
    LSM._bybit_get = FakeBybitClient(instruments)
    try:
        return LSM.fetch_bybit_instruments()
    finally:
        LSM._bybit_get = orig


def test_fetch_instruments_parses_delivery_time():
    """fetch_bybit_instruments извлекает deliveryTime из ответа API."""
    ts7 = make_future_timestamp(7)
    ts1 = make_future_timestamp(1)
    result = fetch_with([
        make_instrument("DELISTED1USDT", delivery_time=ts7),
        make_instrument("NORMAL1USDT"),
        make_instrument("DELISTED2USDT", delivery_time=ts1),
    ])

    check("все инструменты загружены", len(result) == 3, f"got {len(result)}")
    check("deliveryTime извлечён для DELISTED1USDT",
          (result.get("DELISTED1USDT") or {}).get("deliveryTime") == ts7,
          f"got {(result.get('DELISTED1USDT') or {}).get('deliveryTime')}")
    check("deliveryTime отсутствует для NORMAL1USDT",
          (result.get("NORMAL1USDT") or {}).get("deliveryTime") is None,
          f"got {(result.get('NORMAL1USDT') or {}).get('deliveryTime')}")
    check("deliveryTime извлечён для DELISTED2USDT",
          (result.get("DELISTED2USDT") or {}).get("deliveryTime") == ts1,
          f"got {(result.get('DELISTED2USDT') or {}).get('deliveryTime')}")
    check("ключ deliveryTime есть у всех",
          all("deliveryTime" in v for v in result.values()))


def test_fetch_instruments_drops_excluded_types_untouched():
    """status/symbolType по-прежнему прокидываются (регресс-проверка)."""
    result = fetch_with([make_instrument("XXXUSDT", status="Delisted",
                                        symbol_type="stock")])
    meta = result.get("XXXUSDT") or {}
    check("status прокинут", meta.get("status") == "Delisted",
          f"got {meta.get('status')}")
    check("symbolType прокинут", meta.get("symbolType") == "stock",
          f"got {meta.get('symbolType')}")


async def test_refresh_tradability_excludes_non_trading():
    """refresh_tradability исключает символы со status != 'Trading'."""
    instruments = [
        make_instrument("NORMAL1USDT", status="Trading"),
        make_instrument("DELISTED1USDT", status="Delisted"),
        make_instrument("DELISTED2USDT", status="Settling"),
    ]
    symbols = ["NORMAL1USDT", "DELISTED1USDT", "DELISTED2USDT"]
    removed, left = await run_refresh(instruments, symbols)
    check("DELISTED1USDT удалён из пула", "DELISTED1USDT" not in left)
    check("DELISTED2USDT удалён из пула", "DELISTED2USDT" not in left)
    check("NORMAL1USDT остался в пуле", "NORMAL1USDT" in left)
    check("удалённых 2 символа", removed == 2, f"got {removed}")


async def test_refresh_tradability_excludes_future_delivery_time():
    """refresh_tradability исключает символы с deliveryTime в будущем."""
    instruments = [
        make_instrument("NORMAL1USDT"),
        make_instrument("FUTURE1USDT", delivery_time=make_future_timestamp(7)),
        make_instrument("FUTURE2USDT", delivery_time=make_future_timestamp(1)),
    ]
    symbols = ["NORMAL1USDT", "FUTURE1USDT", "FUTURE2USDT"]
    removed, left = await run_refresh(instruments, symbols)
    check("FUTURE1USDT удалён (deliveryTime в будущем)", "FUTURE1USDT" not in left)
    check("FUTURE2USDT удалён (deliveryTime в будущем)", "FUTURE2USDT" not in left)
    check("NORMAL1USDT остался (нет deliveryTime)", "NORMAL1USDT" in left)
    check("удалённых 2 символа", removed == 2, f"got {removed}")


async def test_refresh_tradability_keeps_past_delivery_time():
    """deliveryTime в прошлом не повод удалять (сделка уже прошла)."""
    past = int((datetime.now(timezone.utc) - timedelta(days=7)).timestamp() * 1000)
    instruments = [make_instrument("OLDUSDT", delivery_time=past)]
    removed, left = await run_refresh(instruments, ["OLDUSDT"])
    check("OLDUSDT остался (deliveryTime в прошлом)", "OLDUSDT" in left)
    check("ничего не удалено", removed == 0, f"got {removed}")


def main() -> int:
    test_fetch_instruments_parses_delivery_time()
    test_fetch_instruments_drops_excluded_types_untouched()
    asyncio.run(test_refresh_tradability_excludes_non_trading())
    asyncio.run(test_refresh_tradability_excludes_future_delivery_time())
    asyncio.run(test_refresh_tradability_keeps_past_delivery_time())
    if FAILS:
        print(f"\nFAILED: {FAILS}")
        return 1
    print("\nALL DELISTING TESTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
