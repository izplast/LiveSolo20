"""Лимит невыгодного проскальзывания входа.

Правила:
  * Сравниваем цену venue (testnet/demo) с ценой сигнала ДО входа.
  * Для Buy плохо, когда venue выше сигнала; для Sell — когда ниже.
  * Если невыгодное отклонение больше max_entry_slippage_pct — сигнал
    отклоняется с reason=entry_blocked, reject_reason=entry_slippage.
  * 0 — проверка выключена.

Запуск:  python3 tests/test_entry_slippage.py   (код 0 = ок)
"""
import time

from exit_fake import FakeClient, check, make_bot

import executor as E


def _bot(mark: float = 100.0, max_slip: float = 1.0):
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0, tp_pct=1.2,
                    max_hold_minutes=90, leverage=4.0)
    bot = make_bot(FakeClient(), p=p)
    bot.client.mark = mark
    bot.max_entry_slippage_pct = max_slip
    bot.max_signal_age = 0
    bot.risk_max_daily_loss_usdt = 0.0
    bot.risk_max_daily_loss_per_symbol_usdt = 0.0
    bot.risk_last_reset_date = ""
    return bot


def _sig(side: str = "Buy", price: float = 100.0, tag: str = "1") -> dict:
    now = int(time.time() * 1000)
    return {"signal_id": f"TSTUSDT:{tag}:{now}", "symbol": "TSTUSDT",
            "side": side, "price": price, "ts": now, "natr": 1.0,
            "diagnostics": {"natr": 1.0, "adx": 30.0, "di_spread": 40.0}}


def _rejections(bot, sig_id):
    return [kw for n, a, kw in bot.journal.rows
            if n == "write" and a and a[0] == "signal_rejected"
            and kw.get("signal_id") == sig_id]


def test_side_adjusted_slippage():
    check("Buy: venue выше сигнала — невыгодно",
          abs(E.DcaBot._entry_slippage_pct("Buy", 100.0, 101.0) - 1.0) < 1e-9)
    check("Sell: venue ниже сигнала — невыгодно",
          abs(E.DcaBot._entry_slippage_pct("Sell", 100.0, 99.0) - 1.0) < 1e-9)
    check("Buy: venue ниже сигнала — выгодно",
          E.DcaBot._entry_slippage_pct("Buy", 100.0, 99.0) < 0)
    check("Sell: venue выше сигнала — выгодно",
          E.DcaBot._entry_slippage_pct("Sell", 100.0, 101.0) < 0)


def test_buy_slippage_blocks():
    bot = _bot(mark=101.5, max_slip=1.0)
    sig = _sig("Buy")
    bot._open_cycle(sig, int(time.time() * 1000))
    rej = _rejections(bot, sig["signal_id"])
    check("Buy +1.5%: сигнал отклонён", len(rej) == 1, len(rej))
    if rej:
        kw = rej[0]
        check("Buy: reason=entry_blocked", kw.get("reason") == "entry_blocked",
              kw.get("reason"))
        check("Buy: reject_reason=entry_slippage",
              kw.get("reject_reason") == "entry_slippage",
              kw.get("reject_reason"))
        check("Buy: slippage_pct≈1.5",
              abs((kw.get("slippage_pct") or 0) - 1.5) < 1e-6,
              kw.get("slippage_pct"))
        check("Buy: limit_pct=1.0", kw.get("limit_pct") == 1.0,
              kw.get("limit_pct"))
    check("Buy: ордер не выставлялся",
          not [c for c in bot.client.calls if c.get("order_link_id")],
          bot.client.calls)
    check("Buy: цикл не создан", bot.cycles == {}, bot.cycles)


def test_sell_slippage_blocks():
    bot = _bot(mark=98.5, max_slip=1.0)
    sig = _sig("Sell")
    bot._open_cycle(sig, int(time.time() * 1000))
    rej = _rejections(bot, sig["signal_id"])
    check("Sell −1.5%: сигнал отклонён", len(rej) == 1, len(rej))
    if rej:
        check("Sell: reject_reason=entry_slippage",
              rej[0].get("reject_reason") == "entry_slippage",
              rej[0].get("reject_reason"))
    check("Sell: ордер не выставлялся",
          not [c for c in bot.client.calls if c.get("order_link_id")],
          bot.client.calls)


def test_within_limit_passes_guard():
    bot = _bot(mark=100.5, max_slip=1.0)
    sig = _sig("Buy")
    bot._open_cycle(sig, int(time.time() * 1000))
    rej = _rejections(bot, sig["signal_id"])
    check("Buy +0.5%: нет отказа по проскальзыванию",
          not any(x.get("reject_reason") == "entry_slippage" for x in rej),
          rej)


def test_limit_disabled():
    bot = _bot(mark=101.5, max_slip=0.0)
    sig = _sig("Buy")
    bot._open_cycle(sig, int(time.time() * 1000))
    rej = _rejections(bot, sig["signal_id"])
    check("лимит 0: проверка выключена",
          not any(x.get("reject_reason") == "entry_slippage" for x in rej),
          rej)


def main() -> int:
    test_side_adjusted_slippage()
    test_buy_slippage_blocks()
    test_sell_slippage_blocks()
    test_within_limit_passes_guard()
    test_limit_disabled()
    print("\nALL ENTRY SLIPPAGE TESTS OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
