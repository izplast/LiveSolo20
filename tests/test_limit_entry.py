"""Лимитный вход: PostOnly, таймаут, частичный филл, отсутствие погони.

Правила (CHANGES.md, предрегистрация 2026-12-04):
- вход — PostOnly-лимитка по цене сигнала, а не маркет;
- нет филла за таймаут → ордер снимается, сигнал пропускается;
- частичный филл → остаток снимается, цикл на фактический объём;
- PostOnly отвергнут биржей → сигнал пропускается.

Запуск:  python3 tests/test_limit_entry.py   (код 0 = ок)
"""
import os
import time

from exit_fake import FakeClient, make_bot, check

import executor as E


NOW = int(time.time() * 1000)


def params(**kw):
    base = dict(entry_usdt=20.0, max_docups=0, multiplier=2.0,
                dca_step_pct=1.2, step_atr_mult=0.0, stop_pct=2.5,
                sl_atr_mult=0.0, tp_pct=1.2, max_hold_minutes=90,
                leverage=4.0)
    base.update(kw)
    return E.DcaParams(**base)


def make(**kw):
    client = FakeClient()
    bot = make_bot(client, p=params())
    bot.entry_maker_enabled = True
    bot.entry_maker_timeout_sec = 60.0
    bot.state_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "_tmp_limit_entry_state.json")
    for k, v in kw.items():
        setattr(bot, k, v)
    return bot, client


def sig(sid="SIG1", price=100.0):
    return {"signal_id": sid, "symbol": "TSTUSDT", "side": "Buy",
            "price": price, "ts": NOW, "natr": 1.0}


def events(bot, name):
    return [kw for n, a, kw in bot.journal.rows
            if n == "write" and a and a[0] == name]


def cycle_opened(bot):
    return [a for n, a, kw in bot.journal.rows if n == "cycle_opened"]


# ── 1. Вход выставляется лимиткой, а не маркетом ──────────────────────────
bot, client = make()
bot._open_cycle(sig(), NOW)
orders = [c for c in client.calls if c.get("order_type")]
check("вход: создан один ордер", len(orders) == 1, client.calls)
o = orders[0]
check("вход: Limit, а не Market", o.get("order_type") == "Limit", o)
check("вход: PostOnly", o.get("time_in_force") == "PostOnly", o)
check("вход: цена = цена сигнала", float(o.get("price")) == 100.0, o)
check("вход: маркет не отправлялся",
      not [c for c in client.calls if c.get("order_type") == "Market"],
      client.calls)
placed = events(bot, "entry_limit_placed")
check("вход: журнал entry_limit_placed", len(placed) == 1, bot.journal.rows)
cyc = bot.cycles["SIG1"]
check("вход: цикл ждёт филла", bool(cyc.get("entry_pending")), cyc)
check("вход: cycle_opened ещё нет", not cycle_opened(bot))

# ── 2. Полный филл: цикл открывается, остаток снимается ───────────────────
link = E._link("SIG1")
client.by_link[link] = {"orderId": "f1", "orderStatus": "Filled",
                        "orderLinkId": link, "cumExecQty": "0.2",
                        "avgPrice": "99.9", "cumExecFee": "0.01",
                        "qty": "0.2", "price": "100"}
bot._drive_pending_entries()
check("филл: цикл открыт", len(cycle_opened(bot)) == 1,
      bot.journal.rows)
check("филл: объём из ордера", abs(cyc["qty"] - 0.2) < 1e-9, cyc["qty"])
check("филл: средняя из ордера", abs(cyc["avg_entry"] - 99.9) < 1e-9,
      cyc["avg_entry"])
check("филл: ожидание снято", not cyc.get("entry_pending"), cyc)
check("филл: ордер снят", {"cancel": link} in client.calls, client.calls)
check("филл: журнал entry_limit_filled",
      len(events(bot, "entry_limit_filled")) == 1, bot.journal.rows)
check("филл: TP выставлен",
      [c for c in client.calls
       if c.get("order_type") == "Limit" and not c.get("reduce_only")])

# ── 3. Таймаут: ордер снят, сигнал пропущен, в маркет не догоняем ─────────
bot, client = make()
bot._open_cycle(sig("SIG2"), NOW)
link2 = E._link("SIG2")
bot.cycles["SIG2"]["entry_pending"]["deadline"] = time.time() - 1
bot._drive_pending_entries()
check("таймаут: цикл убран", "SIG2" not in bot.cycles, bot.cycles)
rej = events(bot, "signal_rejected")
check("таймаут: причина entry_unfilled",
      len(rej) == 1 and rej[0].get("reason") == "entry_unfilled", rej)
check("таймаут: ордер снят", {"cancel": link2} in client.calls, client.calls)
check("таймаут: маркета нет",
      not [c for c in client.calls if c.get("order_type") == "Market"],
      client.calls)
check("таймаут: cycle_opened нет", not cycle_opened(bot))

# ── 4. Частичный филл: цикл на фактический объём, остаток снят ────────────
bot, client = make()
bot._open_cycle(sig("SIG3"), NOW)
link3 = E._link("SIG3")
client.by_link[link3] = {"orderId": "f3", "orderStatus": "PartiallyFilled",
                         "orderLinkId": link3, "cumExecQty": "0.1",
                         "avgPrice": "100", "cumExecFee": "0.005",
                         "qty": "0.2", "price": "100"}
bot._drive_pending_entries()
cyc3 = bot.cycles["SIG3"]
check("частичный: цикл открыт", len(cycle_opened(bot)) == 1,
      bot.journal.rows)
check("частичный: объём = исполненный", abs(cyc3["qty"] - 0.1) < 1e-9,
      cyc3["qty"])
check("частичный: остаток снят", {"cancel": link3} in client.calls,
      client.calls)
check("частичный: ожидание снято", not cyc3.get("entry_pending"), cyc3)

# ── 5. PostOnly отвергнут: сигнал пропущен, маркета нет ──────────────────
class RejectPostOnly(FakeClient):
    def create_order(self, **kw):
        if kw.get("time_in_force") == "PostOnly":
            self.calls.append(kw)
            raise E.BybitApiError(110004, "PostOnly order would take "
                                          "liquidity")
        return super().create_order(**kw)


client = RejectPostOnly()
bot = make_bot(client, p=params())
bot.entry_maker_enabled = True
bot.entry_maker_timeout_sec = 60.0
bot.state_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "_tmp_limit_entry_state.json")
bot._open_cycle(sig("SIG4"), NOW)
check("отказ PostOnly: цикл убран", "SIG4" not in bot.cycles, bot.cycles)
rej = events(bot, "signal_rejected")
check("отказ PostOnly: причина entry_limit_rejected",
      len(rej) == 1 and rej[0].get("reason") == "entry_limit_rejected", rej)
check("отказ PostOnly: маркета нет",
      not [c for c in client.calls if c.get("order_type") == "Market"],
      client.calls)

# ── 6. Выключенный лимитный вход возвращает маркет (rollback) ─────────────
bot, client = make(entry_maker_enabled=False)
bot._open_cycle(sig("SIG5"), NOW)
check("rollback: вход маркетом",
      [c for c in client.calls if c.get("order_type") == "Market"],
      client.calls)
check("rollback: cycle_opened есть", len(cycle_opened(bot)) == 1,
      bot.journal.rows)

# ── 7. Рестарт посреди окна: лимитка снимается, сигнал пропускается ────────
bot, client = make()
bot._open_cycle(sig("SIG6"), NOW)
link6 = E._link("SIG6")
bot._drop_stale_pending_entries()
check("рестарт: цикл убран", "SIG6" not in bot.cycles, bot.cycles)
check("рестарт: ордер снят", {"cancel": link6} in client.calls, client.calls)
rej = events(bot, "signal_rejected")
check("рестарт: причина entry_stale_restart",
      len(rej) == 1 and rej[0].get("reason") == "entry_stale_restart", rej)

# ── 8. Рестарт после филла: цикл принимается, а не теряется ───────────────
bot, client = make()
bot._open_cycle(sig("SIG7"), NOW)
link7 = E._link("SIG7")
client.by_link[link7] = {"orderId": "f7", "orderStatus": "Filled",
                         "orderLinkId": link7, "cumExecQty": "0.2",
                         "avgPrice": "100", "cumExecFee": "0.01",
                         "qty": "0.2", "price": "100"}
bot._drop_stale_pending_entries()
check("рестарт+филл: цикл остался", "SIG7" in bot.cycles, bot.cycles)
check("рестарт+филл: цикл открыт", len(cycle_opened(bot)) == 1,
      bot.journal.rows)
check("рестарт+филл: объём учтён",
      abs(bot.cycles["SIG7"]["qty"] - 0.2) < 1e-9,
      bot.cycles["SIG7"]["qty"])

print("test_limit_entry: OK")
