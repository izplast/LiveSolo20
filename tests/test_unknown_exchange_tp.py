"""unknown_exchange: TP-лимитка должна распознаваться как take_profit.

Причина бага: у обычной reduce-only TP-лимитки Bybit отдаёт
stopOrderType="" (это не условный stop-ордер). После сбоя API штатный
_on_fill(role="tp") не срабатывает, reconcile видит flat-позицию и без
fallback пишет unknown_exchange.

Фикс: в _exchange_exit_reason добавлен fallback по orderLinkId (..._tp1)
и по совпадению цены выхода с tp_price в пределах тика.

Запуск:  python3 tests/test_unknown_exchange_tp.py   (код 0 = ок)
"""
import time

from exit_fake import check, make_bot


def _bot():
    return make_bot()


def _cycle(tp_price: float = 0.04490, tp_link: str = "SAPIEN_dmi5_1_tp1"):
    return {
        "symbol": "SAPIENUSDT",
        "side": "Buy",
        "open_ts": int(time.time() * 1000) - 60_000,
        "tp_price": tp_price,
        "tp_link": tp_link,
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


def main():
    global FAILS
    test_empty_history_tp_price()
    test_empty_stop_type_tp_link()
    test_tp_link_wins_even_without_exact_price()
    test_real_stop_stays_exchange_sl()
    test_plain_external_close_stays_unknown()
    if FAILS:
        print(f"FAILED: {FAILS}")
        return 1
    print("OK")
    return 0


FAILS = 0
if __name__ == "__main__":
    raise SystemExit(main())
