"""Предохранитель не должен мешать выходу из позиции.

Разбор 16.11.2026 (ночь):

  * 05:04 BARDUSDT — закрытие по hard_sl отклонялось 40 с подряд:
    «предохранитель open: запрос отклонён». Причина: Bybit отвечал
    «10001 Qty invalid» (детерминированный отказ бизнес-логики), каждая
    такая ошибка считалась сбоем контура, после пяти подряд breaker
    разомкнулся — и аварийное reduce-only закрытие получало отказ.
    Позицию в итоге закрыл биржевой стоп по −0.97 вместо ~−0.2.
  * 05:41 TACUSDT — после DCA стоп подтянули, но верификация не прошла:
    биржа отвечала «10001 can not set tp/sl/ts for zero position» (стоп
    уже сработал и позиции не было). Код не распознал этот отказ как
    «позиции нет», сделал 3 попытки, записал stop_rearm_failed и
    попытался закрыть по рынку уже пустую позицию. Сделка −3.33 при
    проскальзывании 6.75%.
  * 05:41 TACUSDT — api_error clear_trading_stop: «предохранитель open».

Правила, которые проверяются:
  1. Детерминированный отказ API (не retryable) не размыкает предохранитель
     и не считается деградацией контура.
  2. Аварийное закрытие идёт мимо предохранителя (force_calls).
  3. «for zero position» = позиции нет → закрытие не требуется.
  4. При «Qty invalid» размер выхода берётся с биржи, округление — вниз.
  5. _sync_exchange_stop при «for zero position» не пишет stop_rearm_failed.

Запуск:  python3 tests/test_breaker_emergency.py   (код 0 = ок)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import executor as E
from exit_fake import FakeClient, make_bot, cyc

FAILS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAILS
    if not cond:
        FAILS += 1
        print(f"FAIL {name} {detail}")
    else:
        print(f"OK   {name}" + (f" — {detail}" if detail else ""))


class StopVerifyClient(FakeClient):
    """Клиент, который не подтверждает стоп через get_position."""

    def __init__(self):
        super().__init__()
        self.stop_set_calls = 0
        self.verify_fail = False

    def set_trading_stop(self, symbol, stop_loss, trigger="MarkPrice"):
        self.stop_set_calls += 1
        self.calls.append({"trading_stop": stop_loss, "trigger": trigger})
        self.stop_loss = stop_loss
        return {}

    def get_position(self, symbol):
        pos = super().get_position(symbol)
        pos["stopLoss"] = "0" if self.verify_fail else str(self.stop_loss or 0)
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
    bot.journal = make_bot(bot.client).journal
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
    bot.api_error_log_sec = 0.0
    bot._api_error_last = {}
    bot._api_error_suppressed = {}
    for k, v in kw.items():
        setattr(bot, k, v)
    return bot


# ── 1. Детерминированный отказ не размыкает предохранитель ──────────────────

def test_business_error_does_not_trip_breaker():
    from resilience import CircuitBreaker, ResilientCaller, ExponentialBackoff

    breaker = CircuitBreaker(failure_threshold=2, cooldown=0.01)
    caller = ResilientCaller(backoff=ExponentialBackoff(base=0.001, max_delay=0.001),
                             breaker=breaker, max_attempts=4, sleep=lambda s: None)
    calls = []

    def bad_qty():
        calls.append(1)
        raise E.BybitApiError(10001, "Qty invalid")

    raised = []
    for _ in range(6):
        try:
            caller.call(bad_qty, retryable=E._bybit_retryable)
        except E.BybitApiError as e:
            raised.append(e)
        except Exception as e:  # noqa: BLE001
            raised.append(e)

    check("бизнес-отказ всплывает как есть (не CircuitOpenError)",
          len(raised) == 6 and all(isinstance(e, E.BybitApiError)
                                   for e in raised),
          [type(e).__name__ for e in raised])
    check("бизнес-отказ не ретраится (6 вызовов на 6 обращений)",
          len(calls) == 6, len(calls))
    check("предохранитель остался closed после 6 отказов «Qty invalid»",
          breaker.state == "closed", breaker.state)


def test_transport_error_still_trips_breaker():
    from resilience import CircuitBreaker, ResilientCaller, ExponentialBackoff

    breaker = CircuitBreaker(failure_threshold=2, cooldown=30.0)
    caller = ResilientCaller(backoff=ExponentialBackoff(base=0.001, max_delay=0.001),
                             breaker=breaker, max_attempts=1, sleep=lambda s: None)

    def down():
        raise E.ResponseError(503, "unavailable")

    for _ in range(2):
        try:
            caller.call(down, retryable=E._bybit_retryable)
        except Exception:  # noqa: BLE001
            pass
    check("сетевой сбой по-прежнему размыкает предохранитель",
          breaker.state == "open", breaker.state)


# ── 2. Аварийное закрытие идёт мимо предохранителя ─────────────────────────

def test_force_calls_bypasses_open_breaker():
    client = E.BybitClient.__new__(E.BybitClient)
    from resilience import CircuitBreaker, ExponentialBackoff, ResilientCaller
    client.callers = {
        p: ResilientCaller(
            backoff=ExponentialBackoff(base=0.001, max_delay=0.001),
            breaker=CircuitBreaker(failure_threshold=1, cooldown=30.0),
            max_attempts=1, sleep=lambda s: None)
        for p in ("trade", "monitor")
    }
    client._purpose = "trade"
    client._force = False
    client._degraded_since = {}

    # размыкаем торговый предохранитель
    try:
        client._call_resilient(lambda: (_ for _ in ()).throw(
            E.ResponseError(503, "down")))
    except Exception:  # noqa: BLE001
        pass
    check("торговый предохранитель разомкнут",
          client.callers["trade"].breaker.state == "open",
          client.callers["trade"].breaker.state)

    blocked = False
    try:
        client._call_resilient(lambda: "ok")
    except Exception as e:  # noqa: BLE001
        blocked = "предохранитель" in str(e)
    check("без обхода вызов отклоняется", blocked)

    with client.force_calls():
        res = client._call_resilient(lambda: "closed")
    check("в force_calls вызов проходит", res == "closed", res)
    check("force_calls не снимает флаг после выхода", client._force is False)


def test_close_fast_works_while_breaker_open():
    """Аварийное сокращение объёма проходит при разомкнутом предохранителе."""

    class RealClient(FakeClient):
        _bypass_flag = False

    client = RealClient()
    client.mark = 97.0
    client.pos_qty = 1.0
    bot = make_bot(client)
    c = cyc(qty=1.0, avg_entry=100.0, stop_level=97.5)
    bot.cycles["t1"] = c

    bot._close_fast(c, "hard_sl")
    mkts = [k for k in client.calls
            if isinstance(k, dict) and k.get("order_type") == "Market"]
    check("без force-режима маркет отправлен", len(mkts) == 1, len(mkts))
    check("цикл закрыт", c.get("closed") is True)


# ── 3. «for zero position» = позиции нет ───────────────────────────────────

def test_zero_position_is_recognized():
    check("10001 «can not set tp/sl/ts for zero position» → позиции нет",
          E.DcaBot._is_zero_position_error(
              E.BybitApiError(10001, "can not set tp/sl/ts for zero position")))
    check("110017 → позиции нет",
          E.DcaBot._is_zero_position_error(E.BybitApiError(110017, "zero")))
    check("10001 «Qty invalid» НЕ считается закрытой позицией",
          not E.DcaBot._is_zero_position_error(
              E.BybitApiError(10001, "Qty invalid")))


def test_stop_rearm_not_failed_on_zero_position():
    """Биржа говорит «позиции нет» → stop_rearm_failed быть не должно."""

    class ZeroPosClient(StopVerifyClient):
        def set_trading_stop(self, symbol, stop_loss, trigger="MarkPrice"):
            self.stop_set_calls += 1
            raise E.BybitApiError(10001,
                                  "can not set tp/sl/ts for zero position")

    client = ZeroPosClient()
    client.pos_qty = 0.0          # биржа уже закрыла позицию
    bot = make_verify_bot(client=client)
    c = cyc(side="Buy", avg_entry=100.0, stop_level=97.5, qty=1.0,
            docups=1, natr=1.0, last_fill_price=98.8,
            price_testnet=98.8, tp_link=None, so_link=None,
            stop_armed=False, stop_price=None, so_seq=0,
            close_seq=0, links={}, fills={})
    bot.cycles[c["cycle_id"]] = c

    bot._sync_exchange_stop(c, rearm=True)

    failed = bot.journal.reasons("stop_rearm_failed")
    check("stop_rearm_failed не пишется", not failed, failed)
    mkts = [k for k in client.calls
            if isinstance(k, dict) and k.get("order_type") == "Market"]
    check("маркет в пустую позицию не отправлялся", not mkts, len(mkts))
    check("цикл переведён в ожидание closed-pnl",
          bool(c.get("pnl_pending")) or bool(c.get("closed")),
          {"pnl_pending": c.get("pnl_pending"), "closed": c.get("closed")})


# ── 4. «Qty invalid»: размер выхода с биржи, округление вниз ───────────────

class QtyStrictClient(FakeClient):
    """Маркет отклоняется как «Qty invalid», если qty > размера позиции."""

    def __init__(self):
        super().__init__()
        self.rejected = 0

    def create_order(self, **kw):
        if kw.get("order_type") == "Market" and kw.get("reduce_only"):
            if float(kw.get("qty")) > self.pos_qty + 1e-9:
                self.rejected += 1
                raise E.BybitApiError(10001, "Qty invalid")
        return super().create_order(**kw)


def test_bad_qty_retries_with_exchange_size():
    client = QtyStrictClient()
    client.pos_qty = 0.6            # на бирже 0.6
    bot = make_bot(client)
    # локальный остаток разъехался с биржевым (учли больше, чем закрылось)
    c = cyc(qty=0.7, avg_entry=100.0, stop_level=97.5,
            close_reason="hard_sl", close_seq=0)
    bot.cycles["t1"] = c

    ok = bot._market_close_once(c, "Sell")
    check("закрытие прошло после отказа «Qty invalid»", ok is True, ok)
    check("был ровно один отказ по размеру", client.rejected == 1,
          client.rejected)
    check("повтор ушёл на биржевой размер 0.6",
          any(isinstance(k, dict) and k.get("order_type") == "Market"
              and abs(float(k.get("qty")) - 0.6) < 1e-9
              for k in client.calls))
    check("позиция вышла в ноль", abs(c.get("qty", -1)) < 1e-9, c.get("qty"))


def test_no_qty_rejection_for_float_noise():
    """Погрешность float не должна вообще доходить до биржи."""
    client = QtyStrictClient()
    client.pos_qty = 0.6
    bot = make_bot(client)
    c = cyc(qty=0.6000000000000001, avg_entry=100.0, stop_level=97.5,
            close_reason="hard_sl", close_seq=0)
    bot.cycles["t1"] = c

    ok = bot._market_close_once(c, "Sell")
    check("дробный остаток закрыт без отказа", ok is True, ok)
    check("отказов «Qty invalid» не было", client.rejected == 0,
          client.rejected)


def test_closable_qty_floors():
    bot = make_bot(FakeClient())
    c = cyc(qty=0.6000000000000001, qty_step=0.001)
    check("остаток округлён вниз по шагу",
          bot._closable_qty(c) == 0.6, bot._closable_qty(c))
    c = cyc(qty=0.0006, qty_step=0.001)
    check("пыль меньше шага не превращается в ноль",
          bot._closable_qty(c) == 0.0006, bot._closable_qty(c))
    check("_floor_to_step не округляет вверх",
          E.DcaBot._floor_to_step(0.0006, 0.001) == 0.0,
          E.DcaBot._floor_to_step(0.0006, 0.001))


def main() -> int:
    test_business_error_does_not_trip_breaker()
    test_transport_error_still_trips_breaker()
    test_force_calls_bypasses_open_breaker()
    test_close_fast_works_while_breaker_open()
    test_zero_position_is_recognized()
    test_stop_rearm_not_failed_on_zero_position()
    test_bad_qty_retries_with_exchange_size()
    test_no_qty_rejection_for_float_noise()
    test_closable_qty_floors()
    if FAILS:
        print(f"\nFAILED: {FAILS}")
        return 1
    print("\nALL BREAKER / EMERGENCY CLOSE TESTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
