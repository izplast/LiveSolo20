"""cycle_closed slippage_pct: знак и ожидаемая цена.

Проверяет:
  b) slippage_pct инвертирован: положительное значение = хуже ожидаемого
     для обеих сторон (Buy и Sell).
  b) Ожидаемая цена: для TP — c["tp_price"], для стопа — c["stop_level"].

Запуск:  python3 tests/test_cycle_closed_slippage.py   (код 0 = ок)
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import executor as E
from exit_fake import make_bot, cyc, check

FAILS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAILS
    if not cond:
        FAILS += 1
        print(f"FAIL {name} {detail}")
    else:
        print(f"OK   {name}" + (f" — {detail}" if detail else ""))


def _setup_slip_bot(p):
    bot = make_bot(p=p)
    bot.risk_max_consecutive_stops = 0
    bot.risk_pause_after_stops_min = 0
    bot.risk_day_reset_utc_hour = 0
    bot.risk_max_daily_loss_usdt = 0.0
    bot.risk_consecutive_stops = 0
    bot.risk_paused_until = 0
    bot.risk_daily_pnl_usdt = 0.0
    bot.risk_last_reset_date = ""
    if not hasattr(bot.bp, "max_cycles"):
        bot.bp.max_cycles = 3
    return bot


def _finalize_with_slippage(bot, side, avg_entry, expected_exit, exit_price,
                            qty=1.0, reason="exchange_sl", docups=0,
                            tp_price=None, stop_level=None):
    """Финализирует цикл и возвращает slippage_pct из журнала."""
    now = int(time.time() * 1000)
    cid = f"slip:{side}:{now}"
    c = {
        "cycle_id": cid, "signal_id": cid, "symbol": "TSTUSDT",
        "side": side, "qty": qty, "avg_entry": avg_entry, "docups": docups,
        "fee": 0.05, "last_fill_price": avg_entry, "qty_step": 0.001,
        "tick_size": 0.01, "min_qty": 0.001, "base_link": cid,
        "links": {}, "fills": {}, "tp_seq": 0,
        "tp_price": tp_price, "stop_level": stop_level or expected_exit,
        "trail_active": False, "trail_peak": None, "closed": False,
        "open_ts": now - 60000, "signal_ts": now - 60000,
        "realized_pnl": 0.0, "natr": 1.0, "exit_price": exit_price,
        "exit_ts": now, "trigger_price": None, "trigger_type": reason,
        "closing_order_id": "", "funding": 0.0,
    }
    bot.cycles[cid] = c
    bot._finalize_close(c, reason)
    # Найти slippage_pct в последнем cycle_closed
    for n, a, kw in reversed(bot.journal.rows):
        if n == "cycle_closed":
            return kw.get("slippage_pct")
    return None


def test_buy_stop_slippage_positive_when_worse():
    """Buy (лонг), стоп ниже входа, цена ушла ещё ниже → slippage > 0."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = _setup_slip_bot(p)

    # Buy, вход 100, стоп 97.5, фактический выход 97.0 (хуже стопа на 0.5%)
    slip = _finalize_with_slippage(bot, "Buy", 100.0, 97.5, 97.0,
                                   reason="exchange_sl")
    check("Buy stop: slippage > 0 (хуже ожидаемого)",
          slip is not None and slip > 0, f"got {slip}")
    if slip:
        check("Buy stop: slippage ≈ 0.51%", abs(slip - 0.513) < 0.01,
              f"got {slip:.4f}%")


def test_buy_tp_slippage_positive_when_worse():
    """Buy (лонг), TP выше входа, цена ушла ниже → slippage > 0."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = _setup_slip_bot(p)

    # Buy, вход 100, TP 101.2, фактический выход 101.0 (хуже TP на 0.2%)
    slip = _finalize_with_slippage(bot, "Buy", 100.0, 101.2, 101.0,
                                   reason="take_profit", tp_price=101.2)
    check("Buy TP: slippage > 0 (хуже ожидаемого)",
          slip is not None and slip > 0, f"got {slip}")
    if slip:
        check("Buy TP: slippage ≈ 0.198%", abs(slip - 0.198) < 0.01,
              f"got {slip:.4f}%")


def test_sell_stop_slippage_positive_when_worse():
    """Sell (шорт), стоп выше входа, цена ушла ещё выше → slippage > 0."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = _setup_slip_bot(p)

    # Sell, вход 100, стоп 102.5, фактический выход 103.0 (хуже стопа на 0.5%)
    slip = _finalize_with_slippage(bot, "Sell", 100.0, 102.5, 103.0,
                                   reason="exchange_sl")
    check("Sell stop: slippage > 0 (хуже ожидаемого)",
          slip is not None and slip > 0, f"got {slip}")
    if slip:
        check("Sell stop: slippage ≈ 0.488%", abs(slip - 0.488) < 0.01,
              f"got {slip:.4f}%")


def test_sell_tp_slippage_positive_when_worse():
    """Sell (шорт), TP ниже входа, цена ушла выше → slippage > 0."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = _setup_slip_bot(p)

    # Sell, вход 100, TP 98.8, фактический выход 99.0 (хуже TP на 0.2%)
    slip = _finalize_with_slippage(bot, "Sell", 100.0, 98.8, 99.0,
                                   reason="take_profit", tp_price=98.8)
    check("Sell TP: slippage > 0 (хуже ожидаемого)",
          slip is not None and slip > 0, f"got {slip}")
    if slip:
        check("Sell TP: slippage ≈ 0.202%", abs(slip - 0.202) < 0.01,
              f"got {slip:.4f}%")


def test_slippage_negative_when_better():
    """Цена лучше ожидаемой → slippage < 0."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = _setup_slip_bot(p)

    # Buy, вход 100, стоп 97.5, фактический выход 98.0 (лучше стопа)
    slip = _finalize_with_slippage(bot, "Buy", 100.0, 97.5, 98.0,
                                   reason="exchange_sl")
    check("Buy stop: slippage < 0 (лучше ожидаемого)",
          slip is not None and slip < 0, f"got {slip}")


def main() -> int:
    global FAILS
    test_buy_stop_slippage_positive_when_worse()
    test_buy_tp_slippage_positive_when_worse()
    test_sell_stop_slippage_positive_when_worse()
    test_sell_tp_slippage_positive_when_worse()
    test_slippage_negative_when_better()
    if FAILS:
        print(f"\nFAILED: {FAILS}")
        return 1
    print("\nALL CYCLE_CLOSED SLIPPAGE TESTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())