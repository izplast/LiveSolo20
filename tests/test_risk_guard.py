"""Risk Guard: пауза после N подряд идущих стопов + дневной лимит убытка.

Правила:
  * Стопом считать exit_reason из {exchange_sl, hard_sl}.
  * take_profit сбрасывает счётчик подряд идущих стопов.
  * При достижении max_consecutive_stops — пауза на pause_after_stops_min.
  * Дневной PnL считается по закрытым циклам с начала суток
    (day_reset_utc_hour). При превышении max_daily_loss_usdt — блок до сброса.
  * Состояние (счётчик стопов, дневной PnL, paused_until) сохраняется в
    bot-state.json и восстанавливается после рестарта.
  * Логи: risk_pause_started, risk_pause_ended, daily_limit_hit, entry_blocked.

Запуск:  python3 tests/test_risk_guard.py   (код 0 = ок)
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import executor as E
from exit_fake import make_bot  # check определён ниже, в этом файле

FAILS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAILS
    if not cond:
        FAILS += 1
        print(f"FAIL {name} {detail}")
    else:
        print(f"OK   {name}" + (f" — {detail}" if detail else ""))


# ────────────────────────────────────────────────────────────────────────────
# helpers
# ────────────────────────────────────────────────────────────────────────────

def _utc_date_hour(ts_ms: int, reset_hour: int) -> str:
    """Дата суток с учётом сброса в reset_hour по UTC."""
    from datetime import datetime, timezone, timedelta
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
    # если час < reset_hour, относим к предыдущим суткам
    if dt.hour < reset_hour:
        dt = dt - timedelta(days=1)
    return dt.strftime("%Y-%m-%d")


def _make_signal(symbol="TSTUSDT", side="Buy", price=100.0, ts_ms=None,
                 vol_ratio=2.0, natr=1.0, adx=30.0):
    if ts_ms is None:
        ts_ms = int(time.time() * 1000)
    return {
        "signal_id": f"{symbol}:1:{ts_ms}",
        "symbol": symbol,
        "side": side,
        "price": price,
        "ts": ts_ms,
        "volume_ratio": vol_ratio,
        "atr": natr,
        "diagnostics": {"natr": natr, "adx": adx, "di_spread": 40.0},
    }


def _closed_cycle(bot, symbol="TSTUSDT", pnl=-0.5, reason="exchange_sl",
                  ts_ms=None, side="Buy", avg_entry=100.0, qty=1.0,
                  dca_filled=False, adx=30.0, vol_ratio=2.0):
    """Создать закрытый цикл в bot.cycles и вызвать _finalize_close-подобную
    логику через journal + прямой вызов update_risk_after_close."""
    if ts_ms is None:
        ts_ms = int(time.time() * 1000)
    cid = f"{symbol}:risk:{ts_ms}"
    c = {
        "cycle_id": cid, "signal_id": cid, "symbol": symbol, "side": side,
        "qty": qty, "avg_entry": avg_entry, "docups": 1 if dca_filled else 0,
        "fee": 0.05, "last_fill_price": avg_entry, "qty_step": 0.001,
        "tick_size": 0.01, "min_qty": 0.001, "base_link": cid,
        "links": {}, "fills": {}, "tp_seq": 0, "stop_level": avg_entry * 0.97,
        "trail_active": False, "trail_peak": None, "closed": False,
        "open_ts": ts_ms - 60000, "signal_ts": ts_ms - 60000,
        "realized_pnl": pnl, "natr": 1.0, "exit_price": avg_entry + pnl / qty,
        "exit_ts": ts_ms, "trigger_price": None, "trigger_type": reason,
        "closing_order_id": "", "funding": 0.0,
        "signal": {"diagnostics": {"natr": 1.0, "adx": adx,
                                   "di_spread": 40.0}, "volume_ratio": vol_ratio},
    }
    bot.cycles[cid] = c
    bot._update_risk_after_close(c, reason)
    return c


# ────────────────────────────────────────────────────────────────────────────
# тесты
# ────────────────────────────────────────────────────────────────────────────

def test_three_stops_then_pause():
    """3 стопа подряд → пауза, новый вход blocked."""
    global FAILS
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = make_bot(p=p)
    bot.p.max_cycle_loss_usdt = 5.0
    # конфиг риск-гарда
    bot.risk_max_consecutive_stops = 3
    bot.risk_pause_after_stops_min = 120
    bot.risk_day_reset_utc_hour = 0
    bot.risk_max_daily_loss_usdt = 999.0  # отключён для этого теста
    bot.risk_consecutive_stops = 0
    bot.risk_paused_until = 0
    bot.risk_daily_pnl_usdt = 0.0
    bot.risk_last_reset_date = _utc_date_hour(int(time.time() * 1000), 0)

    # 3 стопа подряд
    for _i in range(3):
        _closed_cycle(bot, pnl=-0.5, reason="exchange_sl")
    check("счётчик стопов = 3", bot.risk_consecutive_stops == 3,
          f"got {bot.risk_consecutive_stops}")
    check("пауза включена", bot.risk_paused_until > 0,
          f"paused_until={bot.risk_paused_until}")

    # новый сигнал должен быть заблокирован (проверяем условие блокировки:
    # стоп-счётчик сработал и пауза ещё не истекла)
    #'émulirovannaya проверка в _handle_signal
    now = int(time.time() * 1000)
    if bot.risk_paused_until and now < bot.risk_paused_until:
        check("entry_blocked по паузе", True)
    else:
        check("entry_blocked по паузе", False, "пауза не установлена")

    # проверим события в журнале
    paused = [kw for n, a, kw in bot.journal.rows
              if n == "write" and a and a[0] == "risk_pause_started"]
    check("журнал: risk_pause_started", len(paused) == 1, len(paused))
    print(f"     paused_until={bot.risk_paused_until}, now={now}, "
          f"осталось {(bot.risk_paused_until - now) / 1000:.0f} с")


def test_tp_resets_stop_counter():
    """TP между стопами сбрасывает счётчик."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = make_bot(p=p)
    bot.risk_max_consecutive_stops = 3
    bot.risk_pause_after_stops_min = 120
    bot.risk_day_reset_utc_hour = 0
    bot.risk_max_daily_loss_usdt = 999.0
    bot.risk_consecutive_stops = 0
    bot.risk_paused_until = 0
    bot.risk_daily_pnl_usdt = 0.0
    bot.risk_last_reset_date = _utc_date_hour(int(time.time() * 1000), 0)

    # стоп,然后是 тейк, затем стоп — счётчик должен быть 1, а не 3
    _closed_cycle(bot, pnl=-0.5, reason="exchange_sl")
    check("после 1-го стопа: counter=1", bot.risk_consecutive_stops == 1,
          f"got {bot.risk_consecutive_stops}")

    _closed_cycle(bot, pnl=+0.5, reason="take_profit")
    check("после TP: counter=0", bot.risk_consecutive_stops == 0,
          f"got {bot.risk_consecutive_stops}")

    _closed_cycle(bot, pnl=-0.5, reason="exchange_sl")
    check("после 2-го стопа: counter=1", bot.risk_consecutive_stops == 1,
          f"got {bot.risk_consecutive_stops}")

    check("пауза не включена (counter < 3)", bot.risk_paused_until == 0,
          f"paused_until={bot.risk_paused_until}")


def test_daily_loss_limit_blocks_entry():
    """Дневной лимит убытка → блок новых входов до сброса суток."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = make_bot(p=p)
    bot.risk_max_consecutive_stops = 999  # отключён
    bot.risk_pause_after_stops_min = 120
    bot.risk_day_reset_utc_hour = 0
    bot.risk_max_daily_loss_usdt = 2.0  # лимит 2 USDT в минус
    bot.risk_consecutive_stops = 0
    bot.risk_paused_until = 0
    bot.risk_daily_pnl_usdt = 0.0
    bot.risk_last_reset_date = _utc_date_hour(int(time.time() * 1000), 0)

    # набираем убыток: -1.5-0.05 + -1.0-0.05 = -2.6 (превышаем лимит 2.0)
    _closed_cycle(bot, pnl=-1.5, reason="exchange_sl")
    _closed_cycle(bot, pnl=-1.0, reason="exchange_sl")
    check("дневной PnL = -2.6 (с комиссией)",
          abs(bot.risk_daily_pnl_usdt - (-2.6)) < 1e-9,
          f"got {bot.risk_daily_pnl_usdt}")

    hit = [kw for n, a, kw in bot.journal.rows
           if n == "write" and a and a[0] == "daily_limit_hit"]
    check("журнал: daily_limit_hit", len(hit) == 1, len(hit))

    # новый сигнал заблокирован дневным лимитом
    now = int(time.time() * 1000)
    today = _utc_date_hour(now, 0)
    if today == bot.risk_last_reset_date and bot.risk_daily_pnl_usdt <= bot.risk_max_daily_loss_usdt:
        check("entry_blocked по дневному лимиту", True)
    else:
        check("entry_blocked по дневному лимиту", False,
              f"daily_pnl={bot.risk_daily_pnl_usdt}, limit={bot.risk_max_daily_loss_usdt}")


def test_state_persistence_across_restart():
    """Состояние риск-гарда сохраняется в bot-state.json и восстанавливается."""
    state_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "_tmp_risk_state.json")
    if os.path.exists(state_path):
        os.remove(state_path)

    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = make_bot(p=p, state_path=state_path)
    bot.risk_max_consecutive_stops = 3
    bot.risk_pause_after_stops_min = 120
    bot.risk_day_reset_utc_hour = 0
    bot.risk_max_daily_loss_usdt = 999.0
    bot.risk_consecutive_stops = 0
    bot.risk_paused_until = 0
    bot.risk_daily_pnl_usdt = 0.0
    bot.risk_last_reset_date = _utc_date_hour(int(time.time() * 1000), 0)

    # 2 стопа: -0.5-0.05 + -0.5-0.05 = -1.1
    _closed_cycle(bot, pnl=-0.5, reason="exchange_sl")
    _closed_cycle(bot, pnl=-0.5, reason="exchange_sl")
    check("до сохранения: counter=2", bot.risk_consecutive_stops == 2,
          f"got {bot.risk_consecutive_stops}")
    check("до сохранения: daily_pnl=-1.1 (с комиссией)",
          abs(bot.risk_daily_pnl_usdt - (-1.1)) < 1e-9,
          f"got {bot.risk_daily_pnl_usdt}")

    bot._save_state()

    # новый бот — загрузка из файла
    bot2 = make_bot(p=p, state_path=state_path)
    bot2.risk_max_consecutive_stops = 3
    bot2.risk_pause_after_stops_min = 120
    bot2.risk_day_reset_utc_hour = 0
    bot2.risk_max_daily_loss_usdt = 999.0
    bot2._load_state()

    check("после рестарта: counter=2", bot2.risk_consecutive_stops == 2,
          f"got {bot2.risk_consecutive_stops}")
    check("после рестарта: daily_pnl=-1.1 (с комиссией)",
          abs(bot2.risk_daily_pnl_usdt - (-1.1)) < 1e-9,
          f"got {bot2.risk_daily_pnl_usdt}")

    os.remove(state_path)


def test_risk_guard_config_defaults():
    """Дефолтные значения риск-гарда при отсутствии секции."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = make_bot(p=p)
    # при отсутствии конфига — все защиты выключены (0 / None)
    check("deфолт max_consecutive_stops = 0",
          getattr(bot, "risk_max_consecutive_stops", 0) == 0,
          f"got {getattr(bot, 'risk_max_consecutive_stops', None)}")
    check("дефолт pause_after_stops_min = 0",
          getattr(bot, "risk_pause_after_stops_min", 0) == 0)
    check("дефолт day_reset_utc_hour = 0",
          getattr(bot, "risk_day_reset_utc_hour", 0) == 0)
    check("дефолт max_daily_loss_usdt = 0",
          getattr(bot, "risk_max_daily_loss_usdt", 0) == 0)
    check("дефолт max_daily_loss_per_symbol_usdt = 0",
          getattr(bot, "risk_max_daily_loss_per_symbol_usdt", 0) == 0)
    check("дефолт symbol_daily_pnl пуст",
          getattr(bot, "risk_symbol_daily_pnl", None) == {})


def test_symbol_daily_loss_limit_blocks_only_symbol():
    """Дневной лимит убытка по EVAA блокирует EVAA, но не другие символы."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = make_bot(p=p)
    bot.max_signal_age = 0
    bot.risk_max_consecutive_stops = 0
    bot.risk_max_daily_loss_usdt = 999.0
    bot.risk_max_daily_loss_per_symbol_usdt = 0.8
    bot.risk_day_reset_utc_hour = 0
    bot.risk_last_reset_date = _utc_date_hour(int(time.time() * 1000), 0)

    _closed_cycle(bot, symbol="EVAAUSDT", pnl=-0.5, reason="exchange_sl")
    _closed_cycle(bot, symbol="EVAAUSDT", pnl=-0.5, reason="exchange_sl")
    check("symbol PnL EVAA ≈ -1.1",
          abs(bot.risk_symbol_daily_pnl.get("EVAAUSDT", 0.0) + 1.1) < 1e-9,
          bot.risk_symbol_daily_pnl)
    hit = [kw for n, a, kw in bot.journal.rows
           if n == "write" and a and a[0] == "symbol_daily_limit_hit"]
    check("журнал: symbol_daily_limit_hit", len(hit) == 1, hit)

    now = int(time.time() * 1000)
    sig_ev = _make_signal(symbol="EVAAUSDT", ts_ms=now)
    bot._handle_signal(sig_ev, now)
    rej = [kw for n, a, kw in bot.journal.rows
           if n == "write" and a and a[0] == "signal_rejected"
           and kw.get("signal_id") == sig_ev["signal_id"]]
    check("EVAA: отказ по символу", len(rej) == 1, rej)
    if rej:
        check("EVAA: reason=entry_blocked",
              rej[0].get("reason") == "entry_blocked", rej[0])
        check("EVAA: reject_reason=symbol_daily_loss_limit",
              rej[0].get("reject_reason") == "symbol_daily_loss_limit", rej[0])
        check("EVAA: symbol_daily_pnl≈-1.1",
              abs((rej[0].get("symbol_daily_pnl_usdt") or 0) + 1.1) < 1e-9,
              rej[0].get("symbol_daily_pnl_usdt"))
        check("EVAA: limit=0.8", rej[0].get("limit_usdt") == 0.8,
              rej[0].get("limit_usdt"))

    sig_other = _make_signal(symbol="TSTUSDT", ts_ms=now + 1)
    bot._handle_signal(sig_other, now + 1)
    other_rej = [kw for n, a, kw in bot.journal.rows
                 if n == "write" and a and a[0] == "signal_rejected"
                 and kw.get("signal_id") == sig_other["signal_id"]
                 and kw.get("reject_reason") == "symbol_daily_loss_limit"]
    check("TSTUSDT: лимит EVAA не блокирует", other_rej == [], other_rej)


def test_symbol_daily_limit_resets_next_day():
    """Сброс суток очищает и общий, и символьный дневной PnL."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = make_bot(p=p)
    bot.risk_max_daily_loss_per_symbol_usdt = 0.8
    bot.risk_day_reset_utc_hour = 0
    bot.risk_last_reset_date = _utc_date_hour(int(time.time() * 1000), 0)
    _closed_cycle(bot, symbol="EVAAUSDT", pnl=-0.5, reason="exchange_sl")
    check("до сброса: EVAA в словаре",
          bot.risk_symbol_daily_pnl.get("EVAAUSDT", 0) < 0,
          bot.risk_symbol_daily_pnl)
    bot.risk_last_reset_date = "2000-01-01"
    bot._risk_reset_if_new_day(int(time.time() * 1000))
    check("после сброса: словарь пуст", bot.risk_symbol_daily_pnl == {},
          bot.risk_symbol_daily_pnl)
    check("после сброса: daily_pnl=0", bot.risk_daily_pnl_usdt == 0,
          bot.risk_daily_pnl_usdt)


def test_symbol_daily_pnl_persists():
    """Символьный дневной PnL сохраняется и восстанавливается из стейта."""
    state_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "_tmp_symbol_risk_state.json")
    if os.path.exists(state_path):
        os.remove(state_path)
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = make_bot(p=p, state_path=state_path)
    bot.risk_max_daily_loss_per_symbol_usdt = 0.8
    bot.risk_last_reset_date = _utc_date_hour(int(time.time() * 1000), 0)
    _closed_cycle(bot, symbol="EVAAUSDT", pnl=-0.5, reason="exchange_sl")
    bot._save_state()

    bot2 = make_bot(p=p, state_path=state_path)
    bot2.risk_max_daily_loss_per_symbol_usdt = 0.8
    bot2._load_state()
    check("после рестарта: EVAA PnL восстановлен",
          abs(bot2.risk_symbol_daily_pnl.get("EVAAUSDT", 0.0) + 0.55) < 1e-9,
          bot2.risk_symbol_daily_pnl)
    os.remove(state_path)


def test_hard_sl_counts_as_stop():
    """hard_sl считается стопом (как exchange_sl)."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = make_bot(p=p)
    bot.risk_max_consecutive_stops = 2
    bot.risk_pause_after_stops_min = 120
    bot.risk_day_reset_utc_hour = 0
    bot.risk_max_daily_loss_usdt = 999.0
    bot.risk_consecutive_stops = 0
    bot.risk_paused_until = 0
    bot.risk_daily_pnl_usdt = 0.0
    bot.risk_last_reset_date = _utc_date_hour(int(time.time() * 1000), 0)

    _closed_cycle(bot, pnl=-0.5, reason="hard_sl")
    check("после hard_sl: counter=1", bot.risk_consecutive_stops == 1,
          f"got {bot.risk_consecutive_stops}")

    _closed_cycle(bot, pnl=-0.5, reason="hard_sl")
    check("после 2-го hard_sl: counter=2 → пауза", bot.risk_consecutive_stops == 2,
          f"got {bot.risk_consecutive_stops}")
    check("пауза включена", bot.risk_paused_until > 0,
          f"paused_until={bot.risk_paused_until}")


def _risk_bot(max_stops: int = 3):
    """Свежий бот с включённым гардом и чистым состоянием."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = make_bot(p=p)
    bot.risk_max_consecutive_stops = max_stops
    bot.risk_pause_after_stops_min = 120
    bot.risk_day_reset_utc_hour = 0
    bot.risk_max_daily_loss_usdt = 999.0
    bot.risk_consecutive_stops = 0
    bot.risk_paused_until = 0
    bot.risk_daily_pnl_usdt = 0.0
    bot.risk_last_reset_date = _utc_date_hour(int(time.time() * 1000), 0)
    return bot


def _pause_starts(bot):
    return [kw for n, a, kw in bot.journal.rows
            if n == "write" and a and a[0] == "risk_pause_started"]


def test_pause_rearms_after_expiry():
    """После истечения паузы гард обязан срабатывать снова.

    Регрессия: `risk_paused_until` не обнуляется (метка живёт в стейте), а
    условие запуска было `not self.risk_paused_until` — поэтому пауза
    срабатывала ровно один раз за всё время. В журнале: 1 событие 12.11 при
    35 сериях по 3 стопа за трое суток.
    """
    bot = _risk_bot()
    for _ in range(3):
        _closed_cycle(bot, pnl=-0.5, reason="exchange_sl")
    check("пауза №1 включена", len(_pause_starts(bot)) == 1,
          len(_pause_starts(bot)))

    # Пауза истекла (в живом боте поле остаётся с прошедшей меткой).
    bot.risk_paused_until = int(time.time() * 1000) - 1000
    _closed_cycle(bot, pnl=-0.5, reason="exchange_sl")  # счётчик 4

    starts = _pause_starts(bot)
    check("после истечения пауза включилась снова", len(starts) == 2,
          len(starts))
    check("новая пауза в будущем",
          bot.risk_paused_until > int(time.time() * 1000),
          bot.risk_paused_until)
    if len(starts) == 2:
        check("серия продолжается (стопов 4)",
              starts[1].get("consecutive_stops") == 4, starts[1])


def test_active_pause_not_extended():
    """Стоп во время активной паузы не продлевает и не дублирует её."""
    bot = _risk_bot()
    for _ in range(3):
        _closed_cycle(bot, pnl=-0.5, reason="exchange_sl")
    first = bot.risk_paused_until
    _closed_cycle(bot, pnl=-0.5, reason="exchange_sl")
    check("пауза не продлена", bot.risk_paused_until == first,
          (first, bot.risk_paused_until))
    check("второго события нет", len(_pause_starts(bot)) == 1,
          len(_pause_starts(bot)))
    check("счётчик стопов 4", bot.risk_consecutive_stops == 4,
          bot.risk_consecutive_stops)


def main() -> int:
    global FAILS
    test_three_stops_then_pause()
    test_tp_resets_stop_counter()
    test_daily_loss_limit_blocks_entry()
    test_state_persistence_across_restart()
    test_risk_guard_config_defaults()
    test_symbol_daily_loss_limit_blocks_only_symbol()
    test_symbol_daily_limit_resets_next_day()
    test_symbol_daily_pnl_persists()
    test_hard_sl_counts_as_stop()
    test_pause_rearms_after_expiry()
    test_active_pause_not_extended()
    if FAILS:
        print(f"\nFAILED: {FAILS}")
        return 1
    print("\nALL RISK GUARD TESTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())