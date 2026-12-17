"""Shadow-фильтр и paper-источник: только журнал, без блокировки/ордеров.

Проверяем:
  * would_filter = True при растяжении > 3.5 ATR от EMA20;
  * would_filter = True при DI spread > 50 в сторону сигнала;
  * недостаток истории даёт would_filter=None, а не ложный True/False;
  * midcap в paper_sources пишет signal_paper и не создаёт цикл/ордер;
  * dmi5 остаётся live и проносит would_filter в cycle_opened.

Запуск:  python3 tests/test_shadow_paper.py
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from exit_fake import FakeClient, check, make_bot

import executor as E
from tools.shadow_filter import evaluate_shadow_values


def _bars(n=60, close=100.0):
    """Плоские 5m-бары; последний можно растянуть."""
    return ([close] * n, [close] * n, [close] * n)


def test_shadow_extension():
    high, low, close = _bars(60)
    close[-1] = 110.0
    high[-1] = 110.0
    res = evaluate_shadow_values(high, low, close, "Buy")
    check("shadow: растяжение даёт True", res["would_filter"] is True, res)
    check("shadow: причина extension",
          "extension" in res["shadow_filter"]["reasons"], res)
    check("shadow: ext_atr > 3.5",
          (res["shadow_filter"]["ext_atr"] or 0) > 3.5, res["shadow_filter"])


def test_shadow_di_only():
    """DI spread > 50 само по себе включает флаг, даже без растяжения."""
    n = 60
    close = [100.0 + i * 0.5 for i in range(n)]
    high = [x + 0.05 for x in close]
    low = [x - 0.05 for x in close]
    res = evaluate_shadow_values(high, low, close, "Buy", ext_atr_max=100.0)
    check("shadow: DI spread даёт True", res["would_filter"] is True, res)
    check("shadow: причина di_spread",
          "di_spread" in res["shadow_filter"]["reasons"], res)
    check("shadow: di_spread > 50",
          (res["shadow_filter"]["di_spread"] or 0) > 50, res["shadow_filter"])


def test_shadow_flat_not_filtered():
    high, low, close = _bars(60)
    res = evaluate_shadow_values(high, low, close, "Buy")
    check("shadow: флэт не фильтруется", res["would_filter"] is False, res)


def test_shadow_insufficient_data():
    high, low, close = _bars(5)
    res = evaluate_shadow_values(high, low, close, "Buy")
    check("shadow: мало баров → None", res["would_filter"] is None, res)


def _signal(source: str, tag: str, price=100.0, would_filter=True):
    now = int(time.time() * 1000)
    return {
        "signal_id": f"TSTUSDT:{tag}:{now}",
        "symbol": "TSTUSDT",
        "side": "Buy",
        "price": price,
        "ts": now,
        "natr": 1.0,
        "source": source,
        "would_filter": would_filter,
        "shadow_filter": {"reasons": ["extension"], "ext_atr": 4.0},
        "diagnostics": {"natr": 1.0, "adx": 30.0, "di_spread": 40.0},
    }


def test_midcap_paper_and_dmi5_live():
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0, tp_pct=1.2,
                    max_hold_minutes=90, leverage=4.0)
    bot = make_bot(FakeClient(), p=p)
    bot.paper_sources = {"midcap"}
    bot.max_signal_age = 0
    bot.max_signal_age_per_source = {}
    bot.risk_max_daily_loss_usdt = 0.0
    bot.risk_max_daily_loss_per_symbol_usdt = 0.0

    paper = _signal("midcap", "1")
    bot._handle_signal(paper, int(time.time() * 1000))
    paper_ev = [kw for n, a, kw in bot.journal.rows
                if n == "write" and a and a[0] == "signal_paper"]
    check("paper: signal_paper записан", len(paper_ev) == 1, paper_ev)
    if paper_ev:
        check("paper: would_filter сохранён",
              paper_ev[0].get("would_filter") is True, paper_ev[0])
    check("paper: цикл не создан", bot.cycles == {}, bot.cycles)
    check("paper: ордер не выставлялся",
          not [c for c in bot.client.calls if c.get("order_link_id")],
          bot.client.calls)

    live = _signal("dmi5", "dmi5")
    bot._handle_signal(live, int(time.time() * 1000))
    check("dmi5: цикл создан", len(bot.cycles) == 1, bot.cycles)
    opened = [kw for n, a, kw in bot.journal.rows if n == "cycle_opened"]
    check("dmi5: cycle_opened есть", len(opened) == 1, opened)
    if opened:
        check("dmi5: would_filter в cycle_opened",
              opened[0].get("would_filter") is True, opened[0])


def main():
    test_shadow_extension()
    test_shadow_di_only()
    test_shadow_flat_not_filtered()
    test_shadow_insufficient_data()
    test_midcap_paper_and_dmi5_live()
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
