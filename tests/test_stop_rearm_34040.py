"""_sync_exchange_stop: обработка retCode 34040 и tpslMode.

Проверяет:
  a) set_trading_stop с retCode 34040 ("not modified") считается УСПЕХОМ,
     а не причиной ретрая — стоп уже стоит на бирже по нужной цене.
  c) В запросе set_trading_stop передаётся tpslMode: "Full",
     чтобы стоп покрывал весь объём позиции после DCA.
  e) Между ретраями есть пауза (time.sleep).

Запуск:  python3 tests/test_stop_rearm_34040.py   (код 0 = ок)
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


class Stop34040Client(FakeClient):
    """Клиент: set_trading_stop возвращает 34040 (уже стоит),
    get_position подтверждает стоп по нужной цене."""

    def __init__(self):
        super().__init__()
        self.stop_loss = None
        self.stop_set_calls = 0
        self.tpsl_modes = []
        self.raise_34040 = False

    def set_trading_stop(self, symbol, stop_loss, trigger="MarkPrice", **kwargs):
        self.stop_set_calls += 1
        self.stop_loss = stop_loss
        # tpslMode передаётся в теле запроса — перехватываем через kwargs
        self.tpsl_modes.append(kwargs.get("tpslMode"))
        if self.raise_34040:
            from executor import BybitApiError
            raise BybitApiError(34040, "not modified", retryable=False)
        return {"retCode": 0, "result": {"stopLoss": stop_loss}}

    def get_position(self, symbol):
        pos = super().get_position(symbol)
        pos["stopLoss"] = self.stop_loss
        return pos


def make_bot_34040(client=None, **kw):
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
    bot.client = client or Stop34040Client()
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
                                  "_tmp_34040_state.json")
    # риск-гард атрибуты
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


def test_34040_is_success():
    """34040 (уже стоит) → считается успехом, стоп не закрывается по рынку."""
    client = Stop34040Client()
    client.raise_34040 = True
    bot = make_bot_34040(client=client)
    c = cyc(side="Buy", avg_entry=100.0, stop_level=97.5, qty=1.0,
            docups=0, natr=1.0, last_fill_price=100.0,
            price_testnet=100.0, tp_link=None, so_link=None,
            stop_armed=False, stop_price=None, so_seq=0)
    bot.cycles[c["cycle_id"]] = c
    now = int(time.time() * 1000)
    bot._on_fill(c, "t1", "entry", 0.2, 100.0, 0.01, now, {})

    # set_trading_stop вызван хотя бы один раз
    check("set_trading_stop вызван", client.stop_set_calls >= 1,
          f"calls={client.stop_set_calls}")
    # stоп заармлен (34040 не привёл к закрытию по рынку)
    check("stop_armed = True после 34040", c.get("stop_armed") is True,
          f"got {c.get('stop_armed')}")
    # Цикл не закрыт
    check("цикл не закрыт", not c.get("closed"), f"closed={c.get('closed')}")
    # stop_rearmed или stop_armed в журнале
    armed_events = [kw for n, a, kw in bot.journal.rows
                    if n == "write" and a and a[0] in ("stop_armed", "stop_rearmed")]
    check("стоп заармлен в журнале", len(armed_events) >= 1, len(armed_events))


def test_tpslmode_full():
    """В set_trading_stop передаётся tpslMode: "Full". """
    import inspect
    src = inspect.getsource(E.BybitClient.set_trading_stop)
    check("tpslMode = Full в BybitClient.set_trading_stop",
          '"tpslMode": "Full"' in src, "tpslMode не найден в теле запроса")


def test_retry_pause():
    """Между ретраями есть пауза (time.sleep вызывается)."""
    # Проверяем, что в коде _sync_exchange_stop есть time.sleep
    import inspect
    src = inspect.getsource(E.DcaBot._sync_exchange_stop)
    check("time.sleep в _sync_exchange_stop", "time.sleep" in src,
          "пауза между ретраями отсутствует")


def main() -> int:
    global FAILS
    test_34040_is_success()
    test_tpslmode_full()
    test_retry_pause()
    if FAILS:
        print(f"\nFAILED: {FAILS}")
        return 1
    print("\nALL STOP REARM 34040 TESTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())