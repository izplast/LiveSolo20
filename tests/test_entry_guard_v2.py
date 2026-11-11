"""Entry-guard v2: фильтр vol_ratio и возраста сигнала (исправленные баги).

Проверяет:
  a) Возраст сигнала считается от времени ЗАКРЫТИЯ свечи (sig.ts + 1мин для M1),
     а не от времени открытия — иначе лимит 90 с режет почти все сигналы.
  b) Если volume_ratio нет ни в сигнале, ни в diagnostics — блок с
     reject_reason=vol_ratio_missing.
  c) В лог entry_blocked добавляется signal_age_sec для отладки рассинхрона часов.

Запуск:  python3 tests/test_entry_guard_v2.py   (код 0 = ок)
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
    recv_ts = int(time.time() * 1000)
    bot._handle_signal(sig, recv_ts)
    return recv_ts


def _setup_bot(p, min_vol_ratio=0.0, max_signal_age_sec=0):
    bot = make_bot(p=p)
    bot.max_signal_age = 300
    bot.entry_min_vol_ratio = float(min_vol_ratio)
    bot.entry_max_signal_age_sec = int(max_signal_age_sec)
    bot.processed = set()
    bot.risk_paused_until = 0
    bot.risk_max_daily_loss_usdt = 0.0
    bot.risk_daily_pnl_usdt = 0.0
    bot.risk_last_reset_date = ""
    bot.risk_day_reset_utc_hour = 0
    bot.risk_max_consecutive_stops = 0
    bot.risk_consecutive_stops = 0
    if not hasattr(bot.bp, "max_cycles"):
        bot.bp.max_cycles = 3
    return bot


def test_signal_age_from_candle_close():
    """Возраст считается от закрытия свечи (sig.ts + 60с для M1).
    Сигнал с ts = now-120с (открытие свечи 2 мин назад) — это actually now-60с
    от закрытия → должен пройти при лимите 90с."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = _setup_bot(p, min_vol_ratio=0.0, max_signal_age_sec=90)

    # sig.ts = now - 120с (время открытия M1-свечи 2 мин назад)
    # Закрытие свечи = now - 60с → возраст 60с < 90с → проходит
    old_ts = int(time.time() * 1000) - 120 * 1000
    sig = _make_signal(ts_ms=old_ts, vol_ratio=2.0)
    recv_ts = _handle_signal(bot, sig)

    sig_id = sig["signal_id"]
    rejected = [kw for n, a, kw in bot.journal.rows
                if n == "write" and a and a[0] == "signal_rejected"
                and kw.get("signal_id") == sig_id]
    check("сигнал от закрытия свечи (120с назад открытие) не отвергнут",
          len(rejected) == 0, f"отвергнут: {len(rejected)}")


def test_signal_age_stale_from_candle_close():
    """Сигнал старше 90с от закрытия свечи → signal_stale."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = _setup_bot(p, min_vol_ratio=0.0, max_signal_age_sec=90)

    # sig.ts = now - 200с (открытие свечи) → закрытие = now - 140с > 90с → blocked
    old_ts = int(time.time() * 1000) - 200 * 1000
    sig = _make_signal(ts_ms=old_ts, vol_ratio=2.0)
    recv_ts = _handle_signal(bot, sig)

    sig_id = sig["signal_id"]
    rejected = [kw for n, a, kw in bot.journal.rows
                if n == "write" and a and a[0] == "signal_rejected"
                and kw.get("signal_id") == sig_id
                and kw.get("reject_reason") == "signal_stale"]
    check("сигнал открыт 200с назад → signal_stale", len(rejected) == 1,
          len(rejected))


def test_vol_ratio_missing_blocks():
    """volume_ratio нет ни в сигнале, ни в diagnostics → entry_blocked vol_ratio_missing."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = _setup_bot(p, min_vol_ratio=1.5, max_signal_age_sec=0)

    sig = _make_signal(vol_ratio=0.0)
    sig["volume_ratio"] = 0.0
    sig["diagnostics"] = {"natr": 1.0, "adx": 30.0, "di_spread": 40.0}
    # нет vol_ratio нигде
    recv_ts = _handle_signal(bot, sig)

    sig_id = sig["signal_id"]
    rejected = [kw for n, a, kw in bot.journal.rows
                if n == "write" and a and a[0] == "signal_rejected"
                and kw.get("signal_id") == sig_id
                and kw.get("reject_reason") == "vol_ratio_missing"]
    check("vol_ratio отсутствует → entry_blocked vol_ratio_missing",
          len(rejected) == 1, len(rejected))


def test_signal_age_sec_in_log():
    """В логе entry_blocked есть signal_age_sec."""
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = _setup_bot(p, min_vol_ratio=0.0, max_signal_age_sec=90)

    old_ts = int(time.time() * 1000) - 200 * 1000
    sig = _make_signal(ts_ms=old_ts, vol_ratio=2.0)
    _handle_signal(bot, sig)

    sig_id = sig["signal_id"]
    blocked = [kw for n, a, kw in bot.journal.rows
               if n == "write" and a and a[0] == "signal_rejected"
               and kw.get("signal_id") == sig_id]
    check("signal_age_sec в логе", len(blocked) == 1
          and "signal_age_sec" in blocked[0], len(blocked))
    if blocked:
        age = blocked[0].get("signal_age_sec")
        check("signal_age_sec > 100 (200с - 60с коррекция)", age is not None and age > 100,
              f"got {age}")


def main() -> int:
    global FAILS
    test_signal_age_from_candle_close()
    test_signal_age_stale_from_candle_close()
    test_vol_ratio_missing_blocks()
    test_signal_age_sec_in_log()
    if FAILS:
        print(f"\nFAILED: {FAILS}")
        return 1
    print("\nALL ENTRY GUARD V2 TESTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())