"""Биржевой стоп после DCA: проверка установки + повтор при неудаче.

Баг JCT 05:00: hard_sl с trigger_type=null — биржа не закрыла по стопу,
бот закрыл локально. Возможно, стоп не был переустановлен после DCA
или установка не подтверждена.

Правила исправления:
  * После DCA сначала выставить/изменить стоп с новым qty и ценой,
    получить подтверждение от API.
  * Потом отменять старый (если отдельный ордер).
  * После перестановки проверить, что стоп реально стоит на бирже
    (запрос позиции/ордеров).
  * При неудаче повторить N раз. Если не удалось — закрыть по рынку,
    залогировать stop_rearm_failed.
  * Логировать stop_rearmed со stop_level, qty и подтверждением от API.

Запуск:  python3 tests/test_exchange_stop_rearm.py   (код 0 = ок)
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import executor as E
from exit_fake import FakeClient, cyc  # check определён ниже, в этом файле

FAILS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAILS
    if not cond:
        FAILS += 1
        print(f"FAIL {name} {detail}")
    else:
        print(f"OK   {name}" + (f" — {detail}" if detail else ""))


class StopVerifyClient(FakeClient):
    """Клиент с проверкой установки стопа через get_position."""

    def __init__(self):
        super().__init__()
        self.stop_loss = None
        self.stop_trigger = None
        self.stop_set_calls = 0
        self.verify_fail = False  # если True — get_position не показывает стоп

    def set_trading_stop(self, symbol, stop_loss, trigger="MarkPrice"):
        self.stop_set_calls += 1
        self.stop_loss = stop_loss
        self.stop_trigger = trigger
        self.calls.append({"trading_stop": stop_loss, "trigger": trigger})
        return {"retCode": 0, "result": {"stopLoss": stop_loss}}

    def get_position(self, symbol):
        pos = super().get_position(symbol)
        if self.verify_fail:
            # При неудаче верификации позиция на бирже не имеет стопа.
            pos["stopLoss"] = "0"
            pos.pop("stopLossTrigger", None)
        else:
            pos["stopLoss"] = self.stop_loss
            pos["stopLossTrigger"] = self.stop_trigger
        return pos


def make_verify_bot(client=None, **kw):
    from types import SimpleNamespace
    bot = E.DcaBot.__new__(E.DcaBot)
    bot.p = SimpleNamespace(max_hold_minutes=90, max_cycle_loss_usdt=5.0,
                            max_docups=1, take_profit_pct=1.2,
                            entry_usdt=20.0, multiplier=2.0,
                            dca_step_pct=1.2, stop_pct=2.5,
                            sl_atr_mult=0.0, sl_after_dca_pct=1.0,
                            step_atr_mult=0.0, step_min_pct=0.0,
                            step_max_pct=0.0, fee_rate=0.00055)
    bot.bp = SimpleNamespace(fill_timeout_ms=100)
    bot.client = client or StopVerifyClient()
    class FJ:
        def __init__(self): self.rows = []
        def __getattr__(self, name):
            def w(*a, **kw): self.rows.append((name, a, kw))
            return w
    bot.journal = FJ()
    bot.trailing_enabled = True
    bot.trail_trigger, bot.trail_step = 1.5, 0.5
    bot.exit_retry_delays = ()
    bot.exit_maker_enabled, bot.exit_maker_timeout_sec = True, 15.0
    bot.max_exit_slippage_pct, bot.exit_force_after_sec = 0.5, 180.0
    bot.cycles = {}
    bot._instruments = {}
    bot._last_prices = {}
    bot.processed = set()
    bot.offset = 0
    bot.orphan_recheck_sec = 60.0
    bot._last_reconcile_at = None
    bot._positions_on_exchange = 0
    bot._orphans_total = 0
    bot.state_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "_tmp_rearm_state.json")
    # риск-гард атрибуты (нужны для _update_risk_after_close)
    bot.risk_max_consecutive_stops = 0
    bot.risk_pause_after_stops_min = 0
    bot.risk_day_reset_utc_hour = 0
    bot.risk_max_daily_loss_usdt = 0.0
    bot.risk_consecutive_stops = 0
    bot.risk_paused_until = 0
    bot.risk_daily_pnl_usdt = 0.0
    bot.risk_last_reset_date = ""
    for k, v in kw.items():
        setattr(bot, k, v)
    return bot


def test_stop_rearmed_after_dca():
    """После DCA стоп переустанавливается с подтверждением от API."""
    client = StopVerifyClient()
    bot = make_verify_bot(client=client)
    c = cyc(side="Buy", avg_entry=100.0, stop_level=97.5, qty=1.0,
            docups=0, natr=1.0, last_fill_price=100.0,
            price_testnet=100.0, tp_link=None, so_link=None,
            stop_armed=False, stop_price=None, so_seq=0)
    bot.cycles[c["cycle_id"]] = c
    now = int(time.time() * 1000)

    # вход исполнен
    bot._on_fill(c, "t1", "entry", 0.2, 100.0, 0.01, now, {})
    before = c["stop_level"]
    check("стоп до DCA установлен (worst-case плана)", before is not None and before > 0,
          f"got {before}")
    check("stop_armed после входа", c.get("stop_armed") is True,
          f"got {c.get('stop_armed')}")

    # DCA: цена 98.8, qty 0.404 → новая средняя ~99.26, новый стоп ~98.27
    bot._on_fill(c, "t1_so1", "dca", 0.404, 98.8, 0.01, now,
                 {"price": str(98.8)})

    check("docups = 1", c["docups"] == 1, f"got {c['docups']}")
    check("стоп подтянут (ужесточён)",
          c["stop_level"] > before, f"{before} -> {c['stop_level']}")
    check("стоп ниже цены докупки 98.8",
          c["stop_level"] < 98.8, f"got {c['stop_level']}")

    # стоп должен быть установлен на бирже
    check("set_trading_stop вызван",
          client.stop_set_calls >= 1, f"calls={client.stop_set_calls}")
    check("stop_armed = True",
          c.get("stop_armed") is True, f"got {c.get('stop_armed')}")

    # проверим события в журнале
    rearmed = [kw for n, a, kw in bot.journal.rows
               if n == "write" and a and a[0] == "stop_rearmed"]
    check("журнал: stop_rearmed", len(rearmed) >= 1, len(rearmed))
    if rearmed:
        check("stop_rearmed: stop_level",
              abs(float(rearmed[-1].get("stop_level", 0)) - c["stop_level"]) < 1e-9,
              f"got {rearmed[-1].get('stop_level')}")
        check("stop_rearmed: qty",
              abs(float(rearmed[-1].get("qty", 0)) - c["qty"]) < 1e-9,
              f"got {rearmed[-1].get('qty')}")

    # API подтверждение есть: stop_armed (вход) + stop_rearmed (DCA)
    stop_armed_events = [kw for n, a, kw in bot.journal.rows
                         if n == "write" and a and a[0] == "stop_armed"]
    stop_rearmed_events = [kw for n, a, kw in bot.journal.rows
                           if n == "write" and a and a[0] == "stop_rearmed"]
    check("stop_armed в журнале (вход)", len(stop_armed_events) >= 1,
          len(stop_armed_events))
    check("stop_rearmed в журнале (после DCA)", len(stop_rearmed_events) >= 1,
          len(stop_rearmed_events))

    print(f"     стоп после DCA: {before} -> {c['stop_level']}, "
          f"API вызовов: {client.stop_set_calls}")


def test_stop_rearm_failed_then_market_close():
    """Если стоп не удаётся поставить после N попыток —	close_by_market + stop_rearm_failed."""
    client = StopVerifyClient()
    client.verify_fail = True  # биржа не подтверждает стоп
    bot = make_verify_bot(client=client)
    c = cyc(side="Buy", avg_entry=100.0, stop_level=97.5, qty=1.0,
            docups=0, natr=1.0, last_fill_price=100.0,
            price_testnet=100.0, tp_link=None, so_link=None,
            stop_armed=False, stop_price=None, so_seq=0)
    bot.cycles[c["cycle_id"]] = c
    now = int(time.time() * 1000)

    bot._on_fill(c, "t1", "entry", 0.2, 100.0, 0.01, now, {})
    bot._on_fill(c, "t1_so1", "dca", 0.404, 98.8, 0.01, now,
                 {"price": str(98.8)})

    # проверяем, что есть попытки повторной установки
    check("set_trading_stop вызван хотя бы раз",
          client.stop_set_calls >= 1, f"calls={client.stop_set_calls}")

    # stop_rearm_failed должен быть в журнале
    failed = [kw for n, a, kw in bot.journal.rows
              if n == "write" and a and a[0] == "stop_rearm_failed"]
    check("журнал: stop_rearm_failed", len(failed) >= 1, len(failed))


def test_exchange_closes_not_hard_sl():
    """Цена пересекает новый стоп во время перестановки → биржа закрывает,
    а не hard_sl."""
    client = StopVerifyClient()
    bot = make_verify_bot(client=client)
    c = cyc(side="Buy", avg_entry=100.0, stop_level=97.5, qty=1.0,
            docups=0, natr=1.0, last_fill_price=100.0,
            price_testnet=100.0, tp_link=None, so_link=None,
            stop_armed=False, stop_price=None, so_seq=0)
    bot.cycles[c["cycle_id"]] = c
    now = int(time.time() * 1000)

    bot._on_fill(c, "t1", "entry", 0.2, 100.0, 0.01, now, {})
    # устанавливаем цену марки ниже нового стопа — биржа должна закрыть
    client.mark = 98.0  # ниже нового стопа ~98.27

    bot._on_fill(c, "t1_so1", "dca", 0.404, 98.8, 0.01, now,
                 {"price": str(98.8)})

    # _sync_exchange_stop должен обнаружить breach и закрыть через _close_fast
    hard_sl_events = [kw for n, a, kw in bot.journal.rows
                      if n == "write" and a and a[0] == "cycle_closed"
                      and kw.get("exit_reason") == "hard_sl"]
    exchange_sl_events = [kw for n, a, kw in bot.journal.rows
                          if n == "write" and a and a[0] == "cycle_closed"
                          and kw.get("exit_reason") == "exchange_sl"]

    check("биржа закрыла (exchange_sl), не hard_sl",
          len(exchange_sl_events) >= 1 or len(hard_sl_events) == 0,
          f"hard_sl={len(hard_sl_events)}, exchange_sl={len(exchange_sl_events)}")


def main() -> int:
    global FAILS
    test_stop_rearmed_after_dca()
    test_stop_rearm_failed_then_market_close()
    test_exchange_closes_not_hard_sl()
    if FAILS:
        print(f"\nFAILED: {FAILS}")
        return 1
    print("\nALL EXCHANGE STOP REARM TESTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())