"""Делистинг на стороне бота (Шаг 4 после шага 7).

Проверяет, что executor повторяет проверку скринера перед открытием цикла
и работает для всех источников сигналов:
  * status != "Trading" (Delisted/Settling/…) → отказ exchange_limits/delisting
  * deliveryTime в будущем → отказ exchange_limits/delisting
  * deliveryTime в прошлом и пустой status → не блокируем
  * метаданных нет вовсе → не блокируем (решает биржа)

Запуск:  python3 tests/test_executor_delisting.py   (код 0 = ок)
"""
import os
import sys
import time
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import executor as E
from exit_fake import make_bot, FakeClient

FAILS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAILS
    if not cond:
        FAILS += 1
        print(f"FAIL {name} {detail}")
    else:
        print(f"OK   {name}" + (f" — {detail}" if detail else ""))


def _future_ms(days: int = 7) -> int:
    dt = datetime.now(timezone.utc) + timedelta(days=days)
    return int(dt.timestamp() * 1000)


def _past_ms(days: int = 7) -> int:
    dt = datetime.now(timezone.utc) - timedelta(days=days)
    return int(dt.timestamp() * 1000)


def _client(status=None, delivery_time=None):
    c = FakeClient()
    if status is not None:
        c.instruments_info["status"] = status
    if delivery_time is not None:
        c.instruments_info["deliveryTime"] = str(delivery_time)
    return c


def _bot(client=None):
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = make_bot(client=client or FakeClient(), p=p)
    bot.max_signal_age = 0
    bot.max_cycles_per_source = {}
    bot.bp.max_cycles = 3
    bot.processed = set()
    bot.risk_paused_until = 0
    bot.risk_max_daily_loss_usdt = 0.0
    bot.risk_daily_pnl_usdt = 0.0
    bot.risk_last_reset_date = ""
    bot.risk_day_reset_utc_hour = 0
    bot.risk_max_consecutive_stops = 0
    bot.risk_consecutive_stops = 0
    return bot


def _signal(tag="1", symbol="TSTUSDT"):
    ts = int(time.time() * 1000)
    sig = {"signal_id": f"{symbol}:{tag}:{ts}", "symbol": symbol,
           "side": "Buy", "price": 100.0, "ts": ts, "atr": 1.0,
           "volume_ratio": 2.0, "diagnostics": {"natr": 1.0, "adx": 30.0}}
    if tag == "dmi5":
        sig["source"] = "dmi5"
    return sig


def _rejects(bot, sig_id):
    return [kw for n, a, kw in bot.journal.rows
            if n == "write" and a and a[0] == "signal_rejected"
            and kw.get("signal_id") == sig_id]


def _assert_delisting(tag):
    bot = _bot(_client(status="Delisted"))
    sig = _signal(tag)
    bot._handle_signal(sig, int(time.time() * 1000))
    rej = _rejects(bot, sig["signal_id"])
    check(f"[{tag}] status=Delisted → отказ", len(rej) == 1, len(rej))
    if rej:
        kw = rej[0]
        check(f"[{tag}] reason=exchange_limits",
              kw.get("reason") == "exchange_limits", f"got {kw.get('reason')}")
        check(f"[{tag}] reject_reason=delisting",
              kw.get("reject_reason") == "delisting",
              f"got {kw.get('reject_reason')}")
        check(f"[{tag}] status упомянут в причине",
              "Delisted" in str(kw.get("reason_detail")),
              kw.get("reason_detail"))
    return bot


def test_status_delisted_blocks_all_sources():
    """status != Trading блокирует вход и для midcap, и для dmi5."""
    _assert_delisting("1")
    _assert_delisting("dmi5")


def test_future_delivery_time_blocks():
    """deliveryTime в будущем → вход запрещён."""
    for tag in ("1", "dmi5"):
        bot = _bot(_client(delivery_time=_future_ms(7)))
        sig = _signal(tag)
        bot._handle_signal(sig, int(time.time() * 1000))
        rej = _rejects(bot, sig["signal_id"])
        check(f"[{tag}] deliveryTime в будущем → отказ", len(rej) == 1,
              len(rej))
        if rej:
            check(f"[{tag}] reject_reason=delisting",
                  rej[0].get("reject_reason") == "delisting",
                  f"got {rej[0].get('reject_reason')}")


def test_past_delivery_time_allowed():
    """deliveryTime в прошлом не блокирует вход."""
    bot = _bot(_client(delivery_time=_past_ms(7)))
    sig = _signal()
    bot._handle_signal(sig, int(time.time() * 1000))
    check("deliveryTime в прошлом не даёт отказа delisting",
          [kw for kw in _rejects(bot, sig["signal_id"])
           if kw.get("reject_reason") == "delisting"] == [])


def test_trading_status_allowed():
    """status=Trading и без deliveryTime — входа не блокируем."""
    bot = _bot(_client(status="Trading"))
    sig = _signal()
    bot._handle_signal(sig, int(time.time() * 1000))
    check("status=Trading не даёт отказа delisting",
          [kw for kw in _rejects(bot, sig["signal_id"])
           if kw.get("reject_reason") == "delisting"] == [])


def test_missing_status_allowed():
    """Нет метаданных/status — не блокируем (решает биржа)."""
    bot = _bot(FakeClient())
    bot._instruments = {}          # заставит сходить в client.instruments
    bot.client.instruments = lambda symbol=None: []
    sig = _signal()
    bot._handle_signal(sig, int(time.time() * 1000))
    check("без метаданных отказа delisting нет",
          [kw for kw in _rejects(bot, sig["signal_id"])
           if kw.get("reject_reason") == "delisting"] == [])


def test_delisting_check_before_order():
    """Проверка стоит до открытия цикла: ордеров не появляется."""
    client = _client(status="Settling")
    bot = _bot(client)
    sig = _signal()
    bot._handle_signal(sig, int(time.time() * 1000))
    orders = [c for c in client.calls if c.get("symbol") == "TSTUSDT"]
    check("ордера не отправлялись", orders == [], len(orders))


def test_reason_helper():
    """_delisting_reason: status и deliveryTime разбираются из инструмента."""
    bot = _bot(_client(status="Delisted", delivery_time=_future_ms(3)))
    check("причина по status",
          (bot._delisting_reason("TSTUSDT") or "").startswith("status="),
          bot._delisting_reason("TSTUSDT"))
    bot2 = _bot(_client(status="Trading", delivery_time=_future_ms(3)))
    check("причина по deliveryTime",
          (bot2._delisting_reason("TSTUSDT") or "").startswith("deliveryTime="),
          bot2._delisting_reason("TSTUSDT"))
    bot3 = _bot(_client(status="Trading"))
    check("статус Trading — причины нет",
          bot3._delisting_reason("TSTUSDT") is None)


def main() -> int:
    test_status_delisted_blocks_all_sources()
    test_future_delivery_time_blocks()
    test_past_delivery_time_allowed()
    test_trading_status_allowed()
    test_missing_status_allowed()
    test_delisting_check_before_order()
    test_reason_helper()
    if FAILS:
        print(f"\nFAILED: {FAILS}")
        return 1
    print("\nALL EXECUTOR DELISTING TESTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
