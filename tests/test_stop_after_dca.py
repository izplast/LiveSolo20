"""Стоп после докупки: подтяжка к фактической средней (sl_after_dca_pct).

Правила:
  * уровень 0 (докупок не было) — стоп не трогаем;
  * уровень >= 1 и sl_after_dca_pct > 0 — стоп = avg_entry - pct (Buy),
    но только если это ужесточение, и он остаётся ниже цены докупки;
  * sl_after_dca_pct = 0 — поведение прежнее (стоп от worst-case средней).

Запуск:  python3 tests/test_stop_after_dca.py   (код 0 = ок)
"""
import time

from exit_fake import FakeClient, make_bot, cyc, check

import executor as E


class RespClient(FakeClient):
    def set_trading_stop(self, symbol, stop_loss, trigger="MarkPrice"):
        self.calls.append({"trading_stop": stop_loss, "trigger": trigger})
        self.stop_loss = stop_loss if stop_loss and stop_loss != "0" else None
        return {"retCode": 0, "result": {"stopLoss": stop_loss}}


def run(p, entry=100.0, entry_qty=0.2, dca_price=98.8, dca_qty=0.404):
    client = RespClient()
    bot = make_bot(client, p=p)
    c = cyc()
    c["price_testnet"] = 100.0
    c["tp_link"] = None
    c["so_seq"] = 0
    bot.cycles[c["cycle_id"]] = c
    now = int(time.time() * 1000)
    bot._on_fill(c, "t1", "entry", entry_qty, entry, 0.01, now, {})
    before = c["stop_level"]
    bot._on_fill(c, "t1_so1", "dca", dca_qty, dca_price, 0.01, now,
                 {"price": str(dca_price)})
    return bot, c, before


PLAN = dict(entry_usdt=20.0, max_docups=1, dca_step_pct=1.2, multiplier=2.0,
            tp_pct=1.2, tp_escalation=(1.2, 1.5), stop_pct=2.5)

# 1. Включено: после докупки стоп подтягивается к средней.
p = E.DcaParams(**PLAN, sl_after_dca_pct=1.5)
bot, c, before = run(p)
expected = round(c["avg_entry"] * 0.985, 2)
check("docups == 1", c["docups"] == 1, c["docups"])
check("стоп подтянут", abs(c["stop_level"] - expected) < 1e-9,
      f"{before} -> {c['stop_level']}, ждали {expected}")
check("стоп ближе к цене, чем был", c["stop_level"] > before,
      f"{before} -> {c['stop_level']}")
check("стоп ниже цены докупки", c["stop_level"] < 98.8, c["stop_level"])
check("stop_avg_entry = фактическая средняя",
      abs(c["stop_avg_entry"] - c["avg_entry"]) < 1e-9, c["stop_avg_entry"])

tight = [kw for n, a, kw in bot.journal.rows
         if n == "write" and a and a[0] == "stop_tightened_after_dca"]
check("журнал: 1 stop_tightened_after_dca", len(tight) == 1, len(tight))
check("журнал: old/new уровни",
      tight and round(tight[0].get("old_stop_level"), 2) == round(before, 2)
      and round(tight[0].get("stop_level"), 2) == expected,
      tight[0] if tight else None)

armed = [kw for n, a, kw in bot.journal.rows
         if n == "write" and a and a[0] == "stop_armed"]
rearmed = [kw for n, a, kw in bot.journal.rows
           if n == "write" and a and a[0] == "stop_rearmed"]
check("stop_armed один раз (вход)", len(armed) == 1, len(armed))
check("stop_rearmed один раз (после DCA)", len(rearmed) == 1, len(rearmed))
check("на бирже новый stopLoss",
      rearmed and round(float(rearmed[-1].get("stop_price")), 2) == expected,
      rearmed[-1] if rearmed else None)

risk_new = (c["avg_entry"] - c["stop_level"]) * c["qty"]
risk_old = (c["avg_entry"] - before) * c["qty"]
check("риск после докупки меньше прежнего",
      risk_new < risk_old, f"{risk_old:.3f} -> {risk_new:.3f}")
print(f"     риск цикла: {risk_old:.3f} -> {risk_new:.3f} USDT")

# 2. Ужесточение не откатывает более близкий стоп (план строже правила).
p2 = E.DcaParams(**{**PLAN, "stop_pct": 1.0}, sl_after_dca_pct=1.5)
bot2, c2, before2 = run(p2)
check("строгий план не ослаблен", abs(c2["stop_level"] - before2) < 1e-9,
      f"{before2} -> {c2['stop_level']}")
armed2 = [kw for n, a, kw in bot2.journal.rows
          if n == "write" and a and a[0] == "stop_armed"]
check("лишнего stop_armed нет", len(armed2) == 1, len(armed2))

# 3. Выключено (0): поведение прежнее — докупка стоп не двигает.
p3 = E.DcaParams(**PLAN)
bot3, c3, before3 = run(p3)
check("выключено: стоп не изменился",
      abs(c3["stop_level"] - before3) < 1e-9, f"{before3} -> {c3['stop_level']}")
armed3 = [kw for n, a, kw in bot3.journal.rows
          if n == "write" and a and a[0] == "stop_armed"]
check("выключено: один stop_armed", len(armed3) == 1, len(armed3))

print("STOP_AFTER_DCA OK")
