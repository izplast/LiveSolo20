"""Entry-guard: фильтр сигналов на входе (vol_ratio + возраст сигнала).

Правила:
  * min_vol_ratio: сигнал с volume_ratio ниже порога → entry_blocked
  * max_signal_age_sec: сигнал старше N секунд → entry_blocked
  * Логирование: entry_blocked с причиной (low_vol_ratio / signal_stale)

Запуск:  python3 tests/test_entry_guard.py   (код 0 = ок)
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import executor as E
from exit_fake import make_bot, cyc, check

FAILS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAILS
    if not cond:
        FAILS += 1
        print(f"FAIL {name} {detail}")
    else:
        print(f"OK   {name}" + (f" — {detail}" if detail else ""))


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


def _handle_signal(bot, sig):
    """Вызываем _handle_signal напрямую с текущим временем."""
    recv_ts = int(time.time() * 1000)
    bot._handle_signal(sig, recv_ts)
    return recv_ts


def _setup_entry_guard_bot(p, min_vol_ratio=0.0, max_signal_age_sec=0):
    """Создать бота с entry-guard и базовыми атрибутами."""
    bot = make_bot(p=p)
    bot.max_signal_age = 300
    bot.entry_min_vol_ratio = float(min_vol_ratio)
    bot.entry_max_signal_age_sec = int(max_signal_age_sec)
    bot.processed = set()
    # bp.max_cycles (нужно для _handle_signal)
    if not hasattr(bot.bp, "max_cycles"):
        bot.bp.max_cycles = 3
    # риск-гард атрибуты (нужны для _handle_signal)
    bot.risk_paused_until = 0
    bot.risk_max_daily_loss_usdt = 0.0
    bot.risk_daily_pnl_usdt = 0.0
    bot.risk_last_reset_date = ""
    bot.risk_day_reset_utc_hour = 0
    bot.risk_max_consecutive_stops = 0
    bot.risk_consecutive_stops = 0
    return bot


def test_low_vol_ratio_blocked():
    """Сигнал с vol_ratio < min_vol_ratio отклоняется."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = _setup_entry_guard_bot(p, min_vol_ratio=1.5, max_signal_age_sec=0)

    sig = _make_signal(vol_ratio=0.61)  # ниже 1.5
    recv_ts = _handle_signal(bot, sig)

    sig_id = sig["signal_id"]
    rejected = [kw for n, a, kw in bot.journal.rows
                if n == "write" and a and a[0] == "signal_rejected"
                and kw.get("signal_id") == sig_id
                and kw.get("reason") == "entry_blocked"
                and kw.get("reject_reason") == "low_vol_ratio"]
    check("entry_blocked: low_vol_ratio", len(rejected) == 1, len(rejected))
    if rejected:
        check("vol_ratio в причинах",
              rejected[0].get("vol_ratio") == 0.61,
              f"got {rejected[0].get('vol_ratio')}")


def test_vol_ratio_from_diagnostics():
    """vol_ratio берётся из diagnostics, если нет на верхнем уровне."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = _setup_entry_guard_bot(p, min_vol_ratio=1.5, max_signal_age_sec=0)

    sig = _make_signal(vol_ratio=0.0)  # 0 на верхнем уровне
    sig["volume_ratio"] = 0.0
    sig["diagnostics"]["vol_ratio"] = 0.39  # ниже 1.5
    recv_ts = _handle_signal(bot, sig)

    sig_id = sig["signal_id"]
    rejected = [kw for n, a, kw in bot.journal.rows
                if n == "write" and a and a[0] == "signal_rejected"
                and kw.get("signal_id") == sig_id
                and kw.get("reason") == "entry_blocked"
                and kw.get("reject_reason") == "low_vol_ratio"]
    check("entry_blocked: low_vol_ratio из diagnostics", len(rejected) == 1,
          len(rejected))


def test_stale_signal_blocked():
    """Сигнал старше max_signal_age_sec отклоняется."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = _setup_entry_guard_bot(p, min_vol_ratio=0.0, max_signal_age_sec=90)

    # сигнал старше 90 сек но моложе 300 сек (с поправкой +60с на закрытие свечи)
    old_ts = int(time.time() * 1000) - 200 * 1000  # 200 сек назад открытие → 140с после закрытия
    sig = _make_signal(ts_ms=old_ts, vol_ratio=2.0)
    recv_ts = int(time.time() * 1000)

    # эмулируем вызов _handle_signal с этим recv_ts
    bot._handle_signal(sig, recv_ts)

    sig_id = sig["signal_id"]
    rejected = [kw for n, a, kw in bot.journal.rows
                if n == "write" and a and a[0] == "signal_rejected"
                and kw.get("signal_id") == sig_id
                and kw.get("reason") == "entry_blocked"
                and kw.get("reject_reason") == "signal_stale"]
    check("entry_blocked: signal_stale", len(rejected) == 1, len(rejected))


def test_valid_signal_passes():
    """Валидный сигнал (vol_ratio OK, не устарел) проходит фильтр."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = _setup_entry_guard_bot(p, min_vol_ratio=1.5, max_signal_age_sec=90)

    sig = _make_signal(vol_ratio=2.0)
    recv_ts = _handle_signal(bot, sig)

    sig_id = sig["signal_id"]
    rejected = [kw for n, a, kw in bot.journal.rows
                if n == "write" and a and a[0] == "signal_rejected"
                and kw.get("signal_id") == sig_id]
    check("валидный сигнал не отклонён", len(rejected) == 0, len(rejected))
    check("сигнал в processed", sig_id in bot.processed, sig_id in bot.processed)


def test_entry_guard_defaults_disabled():
    """По умолчанию entry-guard выключен (все пороги 0)."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = make_bot(p=p)
    bot.max_signal_age = 300
    if not hasattr(bot.bp, "max_cycles"):
        bot.bp.max_cycles = 3
    bot.risk_paused_until = 0
    bot.risk_max_daily_loss_usdt = 0.0
    bot.risk_daily_pnl_usdt = 0.0
    bot.risk_last_reset_date = ""
    bot.risk_day_reset_utc_hour = 0
    bot.risk_max_consecutive_stops = 0
    bot.risk_consecutive_stops = 0
    # entry_min_vol_ratio и entry_max_signal_age_sec не существуют,
    # если __init__ не вызывался (make_bot использует __new__)
    has_evr = hasattr(bot, "entry_min_vol_ratio")
    has_emas = hasattr(bot, "entry_max_signal_age_sec")
    check("entry_min_vol_ratio отсутствует (make_bot не вызывает __init__)",
          not has_evr, f"hasattr={has_evr}")
    check("entry_max_signal_age_sec отсутствует (make_bot не вызывает __init__)",
          not has_emas, f"hasattr={has_emas}")


def main() -> int:
    global FAILS
    test_low_vol_ratio_blocked()
    test_vol_ratio_from_diagnostics()
    test_stale_signal_blocked()
    test_valid_signal_passes()
    test_entry_guard_defaults_disabled()
    if FAILS:
        print(f"\nFAILED: {FAILS}")
        return 1
    print("\nALL ENTRY GUARD TESTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())