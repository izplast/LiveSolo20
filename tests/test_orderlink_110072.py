"""Тест обработки retCode 110072 (duplicate orderLinkId).

При 110072 НЕ считать отказом: запросить ордер по orderLinkId
(/v5/order/realtime, затем history); если он есть и исполнен —
продолжить цикл как с открытым ордером.

Запуск:  python3 tests/test_orderlink_110072.py   (код 0 = ок)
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


class OrderLinkClient(FakeClient):
    """Клиент, который при create_order с дубль order_link_id
    возвращает 110072, а при order_history/get_order — существующий ордер."""

    def __init__(self):
        super().__init__()
        self.existing_order = None  # ордер, который уже есть на бирже
        self.create_calls = []
        self.always_raise_110072 = False  # если True — create_order всегда 110072

    def create_order(self, **kw):
        self.create_calls.append(kw)
        link = kw.get("order_link_id")
        if self.always_raise_110072 or (
            self.existing_order and self.existing_order.get("orderLinkId") == link
        ):
            from executor import BybitApiError
            raise BybitApiError(110072, "OrderLinkedID is duplicate",
                                retryable=False)
        return super().create_order(**kw)

    def order_history(self, symbol, order_id="", order_link_id="", limit=50):
        if order_link_id and self.existing_order \
                and self.existing_order.get("orderLinkId") == order_link_id:
            return [self.existing_order]
        return []

    def get_order(self, symbol, link, order_id=None):
        if self.existing_order and self.existing_order.get("orderLinkId") == link:
            return dict(self.existing_order)
        return super().get_order(symbol, link, order_id)


def make_orderlink_bot(client=None, **kw):
    from types import SimpleNamespace
    bot = E.DcaBot.__new__(E.DcaBot)
    bot.p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                        stop_pct=2.5, sl_atr_mult=0.0,
                        step_atr_mult=0.0, step_min_pct=0.0,
                        step_max_pct=0.0, fee_rate=0.00055,
                        tp_pct=1.2, max_hold_minutes=90)
    bot.bp = SimpleNamespace(fill_timeout_ms=100)
    bot.client = client or OrderLinkClient()
    bot.journal = E.FakeJournal() if hasattr(E, 'FakeJournal') else None
    if bot.journal is None:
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
    bot.entry_maker_enabled, bot.entry_maker_timeout_sec = False, 60.0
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
                                  "_tmp_orderlink_state.json")
    # Риск-гард и entry-guard атрибуты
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
    for k, v in kw.items():
        setattr(bot, k, v)
    return bot


def test_110072_existing_order_is_accepted():
    """При 110072, если ордер с таким orderLinkId уже исполнен на бирже,
    цикл принимается как с открытым ордером, а не отвергается."""
    client = OrderLinkClient()
    # Создаем существующий исполненный ордер на бирже
    client.existing_order = {
        "orderId": "existing_123",
        "orderLinkId": "OGNUSDT_1_1791829560000",
        "orderStatus": "Filled",
        "cumExecQty": "0.2",
        "avgPrice": "1.5",
        "cumExecFee": "0.001",
    }
    bot = make_orderlink_bot(client=client)
    c = cyc(side="Buy", avg_entry=1.5, stop_level=1.45, qty=0.2,
            docups=0, natr=1.0, last_fill_price=1.5,
            price_testnet=1.5, tp_link=None, so_link=None,
            stop_armed=False, stop_price=None, so_seq=0,
            signal_id="OGNUSDT:1:1791829560000",
            cycle_id="OGNUSDT:1:1791829560000")
    bot.cycles[c["cycle_id"]] = c
    now = int(time.time() * 1000)

    bot._open_cycle(c, now)

    # create_order должен быть вызван (и упасть с 110072)
    check("create_order вызван", len(client.create_calls) >= 1,
          f"calls={len(client.create_calls)}")

    # Цикл должен быть принят (ордер на бирже найден и исполнен)
    check("цикл принят (не отвергнут)",
          c["cycle_id"] in bot.cycles,
          f"cycle_id={c['cycle_id']} in cycles={list(bot.cycles.keys())}")

    # stop_level должен быть установлен (из _build_stop_plan через _on_fill)
    check("stop_level установлен",
          c.get("stop_level") is not None and c.get("stop_level") > 0,
          f"got {c.get('stop_level')}")

    # signal_rejected не должен быть в журнале для этого signal_id
    rejected = [kw for n, a, kw in bot.journal.rows
                if n == "write" and a and a[0] == "signal_rejected"
                and kw.get("signal_id") == c["cycle_id"]]
    check("сигнал не отвергнут (не 110072 → reject)",
          len(rejected) == 0, f"rejected={rejected}")

    print(f"     create_order вызван {len(client.create_calls)} раз(а)")


def test_110072_non_existing_order_is_rejected():
    """При 110072, если ордер с таким orderLinkId НЕ существует на бирже,
    сигнал отвергается."""
    client = OrderLinkClient()
    # Нет существующего ордера на бирже, но Bybit все равно возвращает 110072
    client.existing_order = None
    client.always_raise_110072 = True
    bot = make_orderlink_bot(client=client)
    c = cyc(side="Buy", avg_entry=1.5, stop_level=1.45, qty=0.2,
            docups=0, natr=1.0, last_fill_price=1.5,
            price_testnet=1.5, tp_link=None, so_link=None,
            stop_armed=False, stop_price=None, so_seq=0,
            signal_id="NEWUSDT:1:1791829560000",
            cycle_id="NEWUSDT:1:1791829560000")
    bot.cycles[c["cycle_id"]] = c
    now = int(time.time() * 1000)

    bot._open_cycle(c, now)

    # Цикл должен быть удален (отвергнут)
    check("цикл отвергнут (удален из cycles)",
          c["cycle_id"] not in bot.cycles,
          f"cycle_id={c['cycle_id']} still in cycles")

    # signal_rejected должен быть в журнале
    rejected = [kw for n, a, kw in bot.journal.rows
                if n == "write" and a and a[0] == "signal_rejected"
                and kw.get("signal_id") == c["cycle_id"]]
    check("сигнал отвергнут (signal_rejected в журнале)",
          len(rejected) == 1, f"rejected={rejected}")


def main() -> int:
    global FAILS
    test_110072_existing_order_is_accepted()
    test_110072_non_existing_order_is_rejected()
    if FAILS:
        print(f"\nFAILED: {FAILS}")
        return 1
    print("\nALL ORDERLINK 110072 TESTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())