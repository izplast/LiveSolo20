"""unknown_exchange: TP-лимитка и биржевой стоп должны распознаваться.

Причина бага: у обычной reduce-only TP-лимитки Bybit отдаёт
stopOrderType="" (это не условный stop-ордер). После сбоя API штатный
_on_fill(role="tp") не срабатывает, reconcile видит flat-позицию и без
fallback пишет unknown_exchange. Так же trading-stop стоп приходит без
stopOrderType (SKYAI1USDT 27.12: выход 0.11021 при stop_level 0.11038).

Фикс: в _exchange_exit_reason добавлены fallback по orderLinkId (..._tp1),
по совпадению цены выхода с tp_price в пределах тика и по выходу за
stop_level (exchange_sl); _retry_pending_pnl пересчитывает причину из
пришедшего closed-pnl, а не только из замороженного pnl_retry_reason.

Запуск:  python3 tests/test_unknown_exchange_tp.py   (код 0 = ок)
"""
import time

from exit_fake import FakeClient, check, make_bot


def _bot():
    return make_bot()


def _cycle(tp_price: float = 0.04490, tp_link: str = "SAPIEN_dmi5_1_tp1",
           stop_level: float = 0.0, side: str = "Buy"):
    return {
        "symbol": "SAPIENUSDT",
        "side": side,
        "open_ts": int(time.time() * 1000) - 60_000,
        "tp_price": tp_price,
        "tp_link": tp_link,
        "stop_level": stop_level,
        "stop_armed": bool(stop_level),
        "tick_size": 0.00001,
        "qty": 451.0,
    }


def _actual(exit_price: float, history=None, order_id="ord-1"):
    return {
        "order_id": order_id,
        "exit_price": exit_price,
        "history": {} if history is None else history,
    }


def test_empty_history_tp_price():
    """История пустая, но цена выхода = tp_price → take_profit."""
    bot = _bot()
    reason = bot._exchange_exit_reason(
        _cycle(), actual=_actual(0.04490))
    check("empty history + TP price → take_profit",
          reason == "take_profit", reason)


def test_empty_stop_type_tp_link():
    """stopOrderType пустой, но orderLinkId ..._tp1 → take_profit."""
    bot = _bot()
    hist = {"orderLinkId": "SAPIEN_dmi5_1_tp1", "stopOrderType": ""}
    reason = bot._exchange_exit_reason(
        _cycle(), actual=_actual(0.04490, history=hist))
    check("empty stopOrderType + _tp1 link → take_profit",
          reason == "take_profit", reason)


def test_tp_link_wins_even_without_exact_price():
    """Ссылка на TP-ордер достаточна, даже если цена уже не совпадает."""
    bot = _bot()
    hist = {"orderLinkId": "SAPIEN_dmi5_1_tp1", "stopOrderType": ""}
    reason = bot._exchange_exit_reason(
        _cycle(), actual=_actual(0.04480, history=hist))
    check("TP link → take_profit without exact price",
          reason == "take_profit", reason)


def test_real_stop_stays_exchange_sl():
    """Настоящий StopLoss не должен переопределяться TP-fallback."""
    bot = _bot()
    hist = {"stopOrderType": "StopLoss"}
    reason = bot._exchange_exit_reason(
        _cycle(), actual=_actual(0.04300, history=hist))
    check("StopLoss → exchange_sl", reason == "exchange_sl", reason)


def test_plain_external_close_stays_unknown():
    """Не TP и не stop: далеко от tp_price, без TP-ссылки → unknown."""
    bot = _bot()
    reason = bot._exchange_exit_reason(
        _cycle(), actual=_actual(0.04300))
    check("far external close → unknown_exchange",
          reason == "unknown_exchange", reason)


def test_empty_history_sl_price():
    """SKYAI1USDT 27.12: пустая история, выход ниже stop_level → exchange_sl."""
    bot = _bot()
    c = _cycle(tp_price=0.11324, stop_level=0.1103849859)
    reason = bot._exchange_exit_reason(
        c, actual=_actual(0.11021))
    check("empty history + exit below stop → exchange_sl",
          reason == "exchange_sl", reason)


def test_sell_stop_above_level():
    """Шорт: выход выше stop_level → exchange_sl."""
    bot = _bot()
    c = _cycle(tp_price=0.09880, stop_level=0.10120, side="Sell")
    reason = bot._exchange_exit_reason(
        c, actual=_actual(0.10200, history={"stopOrderType": ""}))
    check("sell exit above stop → exchange_sl",
          reason == "exchange_sl", reason)


def test_exit_not_beyond_stop_stays_unknown():
    """Выход между stop и TP — не повод называть это стопом."""
    bot = _bot()
    c = _cycle(tp_price=0.11324, stop_level=0.1103849859)
    reason = bot._exchange_exit_reason(
        c, actual=_actual(0.11200))
    check("exit between stop and TP → unknown_exchange",
          reason == "unknown_exchange", reason)


def test_retry_pending_rederives_reason():
    """Замороженный unknown_exchange пересчитывается по пришедшему closed-pnl."""
    client = FakeClient()
    client.pnl = [{
        "symbol": "SAPIENUSDT", "orderId": "ord-1",
        "updatedTime": str(int(time.time() * 1000)),
        "qty": 451.0, "avgEntryPrice": 0.1119,
        "avgExitPrice": 0.11021, "closedPnl": "-0.3242",
        "stopOrderType": "",
    }]
    bot = make_bot(client)
    c = _cycle(tp_price=0.11324, stop_level=0.1103849859)
    c.update({
        "cycle_id": "c1", "signal_id": "s1", "qty": 0.0,
        "closed_qty": 451.0, "pnl_pending": True,
        "pnl_retry_reason": "unknown_exchange",
        "pnl_retry_at": 0.0, "closing_order_id": "",
        "avg_entry": 0.1119, "fee": 0.0, "realized_pnl": 0.0,
    })
    bot.cycles["c1"] = c
    bot._retry_pending_pnl(c)
    reasons = bot.journal.reasons("cycle_closed")
    check("retry pending re-derives exchange_sl",
          reasons == ["exchange_sl"], reasons)


def main():
    global FAILS
    test_empty_history_tp_price()
    test_empty_stop_type_tp_link()
    test_tp_link_wins_even_without_exact_price()
    test_real_stop_stays_exchange_sl()
    test_plain_external_close_stays_unknown()
    test_empty_history_sl_price()
    test_sell_stop_above_level()
    test_exit_not_beyond_stop_stays_unknown()
    test_retry_pending_rederives_reason()
    if FAILS:
        print(f"FAILED: {FAILS}")
        return 1
    print("OK")
    return 0


FAILS = 0
if __name__ == "__main__":
    raise SystemExit(main())
