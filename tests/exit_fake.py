"""Общая фейковая обвязка для тестов выходов (без сети, без pytest).

Запуск:  python3 tests/test_exit_*.py   (код 0 = ок)
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import executor as E


class FakeClient:
    """Минимальный клиент: маркеты филятся мгновенно, книга и тикер задаются."""

    def __init__(self):
        self.calls = []
        self.by_link = {}
        self.mark = 100.0
        self.pos_qty = 0.0
        self.pos_symbol = "TSTUSDT"
        self.pos_side = "Buy"
        self.history = []
        self.pnl = []
        self.book = {"bids": [[99.9, 10]], "asks": [[100.1, 10]]}
        self.executions = []
        self.stop_loss = None  # устанавливается set_trading_stop
        self.instruments_info = {
            "symbol": "TSTUSDT",
            "lotSizeFilter": {"qtyStep": "0.1", "minOrderQty": "0.1",
                              "maxOrderQty": "100000",
                              "maxNotionalValue": "200"},
            "priceFilter": {"tickSize": "0.01"},
            "leverageFilter": {"maxLeverage": "20"},
        }

    def ticker(self, symbol):
        return {"markPrice": self.mark, "lastPrice": self.mark}

    def orderbook(self, symbol, limit=1):
        return self.book

    def instruments(self, symbol=None):
        row = dict(self.instruments_info)
        if symbol:
            row["symbol"] = symbol
        return [row]

    def set_leverage(self, symbol, leverage):
        self.calls.append({"set_leverage": leverage, "symbol": symbol})
        return {}

    def create_order(self, **kw):
        self.calls.append(kw)
        o = {"orderId": f"f{len(self.calls)}", "orderStatus": "New",
             "orderLinkId": kw.get("order_link_id"),
             "cumExecQty": "0", "price": str(kw.get("price") or 0)}
        if kw.get("order_type") == "Market":
            o.update({"orderStatus": "Filled",
                      "cumExecQty": str(kw.get("qty")),
                      "avgPrice": str(self.mark), "cumExecFee": "0.01"})
            if kw.get("reduce_only"):
                self.pos_qty = max(0.0, self.pos_qty - kw["qty"])
        self.by_link[kw.get("order_link_id")] = o
        return o

    def cancel_order(self, symbol, order_link_id):
        self.calls.append({"cancel": order_link_id})
        return {}

    def get_order(self, symbol, link, order_id=None):
        return self.by_link.get(link, {"orderStatus": "New",
                                       "cumExecQty": "0", "price": "100"})

    def open_orders(self, symbol):
        return []

    def get_position(self, symbol):
        return {"symbol": symbol, "size": str(self.pos_qty),
                "side": self.pos_side, "avgPrice": str(self.mark),
                "stopLoss": str(self.stop_loss) if self.stop_loss else "0"}

    def all_positions(self, settle_coin="USDT", limit=200):
        if self.pos_qty <= 0:
            return []
        return [{"symbol": self.pos_symbol, "size": str(self.pos_qty),
                 "side": self.pos_side, "avgPrice": str(self.mark),
                 "stopLoss": str(self.stop_loss) if self.stop_loss else "0"}]

    def closed_pnl(self, symbol, limit=20):
        return list(self.pnl)

    def order_history(self, symbol, order_id="", order_link_id="", limit=50):
        rows = [o for o in self.by_link.values()
                if (order_id and str(o.get("orderId")) == str(order_id))
                or (order_link_id
                    and str(o.get("orderLinkId")) == str(order_link_id))]
        return rows[:limit]

    def set_trading_stop(self, symbol, stop_loss, trigger="MarkPrice"):
        self.calls.append({"trading_stop": stop_loss, "trigger": trigger})
        self.stop_loss = stop_loss if stop_loss and stop_loss != "0" else None
        return {}

    def closed_executions(self, symbol, since_ms):
        return [e for e in self.executions
                if e.get("symbol") == symbol and e.get("execTime", 0) >= since_ms]


class FakeJournal:
    def __init__(self):
        self.rows = []

    def __getattr__(self, name):
        def w(*a, **kw):
            self.rows.append((name, a, kw))
        return w

    def reasons(self, kind):
        return [kw.get("exit_reason") or kw.get("reason")
                for n, a, kw in self.rows if n == kind]


def make_bot(client=None, **kw):
    from types import SimpleNamespace
    bot = E.DcaBot.__new__(E.DcaBot)
    bot.p = SimpleNamespace(max_hold_minutes=90, max_cycle_loss_usdt=5.0,
                            max_docups=2, take_profit_pct=1.2)
    bot.bp = SimpleNamespace(fill_timeout_ms=100)
    bot.client = client or FakeClient()
    bot.journal = FakeJournal()
    bot.trailing_enabled = True
    bot.trail_trigger, bot.trail_step = 1.5, 0.5
    bot.exit_retry_delays = ()
    bot.exit_maker_enabled, bot.exit_maker_timeout_sec = True, 15.0
    bot.entry_maker_enabled, bot.entry_maker_timeout_sec = False, 60.0
    bot.max_entry_slippage_pct = 0.0
    bot.max_exit_slippage_pct, bot.exit_force_after_sec = 0.5, 180.0
    bot.max_signal_age = 0  # по умолчанию выключен в фейках: сигналы «старые»
    # Сторож API: в фейках выключен (вход не блокируется, журнал не троттлится).
    bot.blind_block_sec = 0.0
    bot.blind_probe_sec = 15.0
    bot._blind_probe_at = 0.0
    bot.monitor_backoff_sec = ()
    bot.api_error_log_sec = 0.0
    bot._monitor_retry_at = 0.0
    bot._monitor_fail_streak = 0
    bot._api_error_last = {}
    bot._api_error_suppressed = {}
    bot.max_signal_age_per_source = {}  # пороги по источникам выключены
    bot.max_cycles_per_source = {}  # лимиты по источникам выключены
    bot.paper_sources = set()  # paper-источники выключены
    bot._known_sources = set(E.DEFAULT_MAX_CYCLES_PER_SOURCE)
    bot._unknown_sources_logged = set()
    bot.risk_max_consecutive_stops = 0
    bot.risk_pause_after_stops_min = 0
    bot.risk_day_reset_utc_hour = 0
    bot.risk_max_daily_loss_usdt = 0.0
    bot.risk_max_daily_loss_per_symbol_usdt = 0.0
    bot.risk_consecutive_stops = 0
    bot.risk_paused_until = 0
    bot.risk_daily_pnl_usdt = 0.0
    bot.risk_symbol_daily_pnl = {}
    bot.risk_last_reset_date = ""
    bot.cycles = {}
    bot._instruments = {}
    bot._last_prices = {}
    bot.processed = set()
    bot.offset = 0
    bot._offset_seeded = False
    bot.orphan_recheck_sec = 60.0
    bot._last_reconcile_at = None
    bot._positions_on_exchange = 0
    bot._orphans_total = 0
    bot.state_path = kw.get("state_path",
                            os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                         "_tmp_state.json"))
    if not hasattr(bot.bp, "max_cycles"):
        bot.bp.max_cycles = 3
    # Offset берём из файла состояния (как в _load_state): если файл есть,
    # значит offset уже затравлен; если нет — бот начнёт с конца файла.
    if os.path.exists(bot.state_path):
        try:
            with open(bot.state_path, encoding="utf-8") as f:
                st = json.load(f)
            bot.offset = int(st.get("offset") or 0)
            bot._offset_seeded = True
        except (OSError, ValueError):
            pass
    for k, v in kw.items():
        setattr(bot, k, v)
    return bot


def cyc(**kw):
    now = int(time.time() * 1000)
    c = {"cycle_id": "t1", "signal_id": "t1", "symbol": "TSTUSDT",
         "side": "Buy", "qty": 1.0, "avg_entry": 100.0, "docups": 0,
         "fee": 0.0, "last_fill_price": 100.0, "qty_step": 0.001,
         "tick_size": 0.01, "min_qty": 0.001, "base_link": "t1",
         "links": {}, "fills": {}, "tp_seq": 0, "stop_level": 97.5,
         "trail_active": False, "trail_peak": None, "closed": False,
         "open_ts": now, "signal_ts": now, "tp_price": 101.2,
         "realized_pnl": 0.0, "natr": 1.0}
    c.update(kw)
    return c


def check(name, cond, detail=""):
    print(("OK   " if cond else "FAIL ") + name + (" — " + str(detail) if detail else ""))
    if not cond:
        raise SystemExit(1)
