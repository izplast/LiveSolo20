"""Возраст сигнала на входе (единый параметр max_signal_age = 90 с).

Правила:
  * Возраст считается от ЗАКРЫТИЯ M1-свечи: sig.ts — время открытия,
    сигнал пишется на закрытии, т.е. sig.ts + 60 с.
  * Сигнал старше max_signal_age секунд отклоняется (reason=stale,
    reject_reason=signal_stale) с полями signal_age_sec / max_age_sec.
  * Отрицательный возраст (сигнал «из будущего» из-за рассинхрона часов)
    не блокирует вход.
  * Порога volume_ratio в боте больше нет — он живёт в скринере.

Запуск:  python3 tests/test_entry_guard.py   (код 0 = ок)
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import executor as E
from exit_fake import make_bot

FAILS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAILS
    if not cond:
        FAILS += 1
        print(f"FAIL {name} {detail}")
    else:
        print(f"OK   {name}" + (f" — {detail}" if detail else ""))


def _make_signal(symbol="TSTUSDT", side="Buy", price=100.0, ts_ms=None,
                 vol_ratio=2.0, natr=1.0, adx=30.0, tag="1", source=None):
    if ts_ms is None:
        ts_ms = int(time.time() * 1000)
    sig = {
        "signal_id": f"{symbol}:{tag}:{ts_ms}",
        "symbol": symbol,
        "side": side,
        "price": price,
        "ts": ts_ms,
        "volume_ratio": vol_ratio,
        "atr": natr,
        "diagnostics": {"natr": natr, "adx": adx, "di_spread": 40.0},
    }
    if source is not None:
        sig["source"] = source
    return sig


def _setup_bot(max_age=90, p=None, per_source=None):
    """Бот с заданным порогом возраста сигнала и базовыми атрибутами."""
    p = p or E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                         stop_pct=2.5, sl_atr_mult=0.0)
    bot = make_bot(p=p)
    bot.max_signal_age = int(max_age)
    bot.max_signal_age_per_source = dict(per_source or {})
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


def _rejections(bot, sig_id):
    return [kw for n, a, kw in bot.journal.rows
            if n == "write" and a and a[0] == "signal_rejected"
            and kw.get("signal_id") == sig_id]


def test_fresh_signal_passes():
    """Свежий сигнал проходит (возраст ~0 от закрытия свечи)."""
    bot = _setup_bot(90)
    # ts = now - 10 с (открытие) → закрытие 50 с в будущем? нет: закрытие = ts+60
    # значит для свежей свечи берём ts = now - 65 с → возраст 5 с.
    sig = _make_signal(ts_ms=int(time.time() * 1000) - 65 * 1000)
    bot._handle_signal(sig, int(time.time() * 1000))
    check("свежий сигнал не отклонён", _rejections(bot, sig["signal_id"]) == [])
    check("сигнал помечен обработанным", sig["signal_id"] in bot.processed)


def test_age_from_candle_close():
    """sig.ts = now-120 с (открытие 2 мин назад) → от закрытия 60 с < 90 → ок."""
    bot = _setup_bot(90)
    sig = _make_signal(ts_ms=int(time.time() * 1000) - 120 * 1000)
    bot._handle_signal(sig, int(time.time() * 1000))
    check("возраст от закрытия свечи (60 с) проходит порог 90 с",
          _rejections(bot, sig["signal_id"]) == [])


def test_stale_signal_blocked():
    """Сигнал старше порога отклоняется с reason=stale."""
    bot = _setup_bot(90)
    sig = _make_signal(ts_ms=int(time.time() * 1000) - 200 * 1000)
    bot._handle_signal(sig, int(time.time() * 1000))
    rej = _rejections(bot, sig["signal_id"])
    check("сигнал открыт 200 с назад → отклонён", len(rej) == 1, len(rej))
    if not rej:
        return
    kw = rej[0]
    check("reason=stale", kw.get("reason") == "stale", f"got {kw.get('reason')}")
    check("reject_reason=signal_stale",
          kw.get("reject_reason") == "signal_stale",
          f"got {kw.get('reject_reason')}")
    check("max_age_sec=90", kw.get("max_age_sec") == 90,
          f"got {kw.get('max_age_sec')}")
    age = kw.get("signal_age_sec")
    check("signal_age_sec ≈ 140 (200 − 60)", age is not None and 130 <= age <= 150,
          f"got {age}")
    check("сигнал помечен обработанным", sig["signal_id"] in bot.processed)


def test_negative_age_not_blocked():
    """sig.ts из будущего (рассинхрон часов) → вход не блокируется."""
    bot = _setup_bot(90)
    sig = _make_signal(ts_ms=int(time.time() * 1000) + 300 * 1000)
    bot._handle_signal(sig, int(time.time() * 1000))
    check("сигнал «из будущего» не отклонён",
          _rejections(bot, sig["signal_id"]) == [])


def test_age_threshold_can_be_disabled():
    """max_signal_age = 0 — проверка возраста выключена."""
    bot = _setup_bot(0)
    sig = _make_signal(ts_ms=int(time.time() * 1000) - 3600 * 1000)
    bot._handle_signal(sig, int(time.time() * 1000))
    check("старый сигнал проходит при пороге 0",
          _rejections(bot, sig["signal_id"]) == [])


def test_per_source_age_dmi5_is_longer():
    """dmi5: порог 300 с (открытие −200 с → возраст 140 с) проходит, а по
    midcap-порогу 90 с тот же сигнал был бы отклонён."""
    per = {"midcap": 90, "dmi5": 300}
    ts = int(time.time() * 1000) - 200 * 1000

    bot_dmi = _setup_bot(90, per_source=per)
    sig_dmi = _make_signal(ts_ms=ts, tag="dmi5", source="dmi5")
    bot_dmi._handle_signal(sig_dmi, int(time.time() * 1000))
    check("dmi5 с возрастом 140 с проходит порог 300 с",
          _rejections(bot_dmi, sig_dmi["signal_id"]) == [])

    bot_mid = _setup_bot(90, per_source=per)
    sig_mid = _make_signal(ts_ms=ts, tag="1")
    bot_mid._handle_signal(sig_mid, int(time.time() * 1000))
    rej = _rejections(bot_mid, sig_mid["signal_id"])
    check("midcap с тем же возрастом режется порогом 90 с",
          len(rej) == 1, len(rej))
    if rej:
        check("в отказе max_age_sec=90 (порог источника)",
              rej[0].get("max_age_sec") == 90, f"got {rej[0].get('max_age_sec')}")
        check("в отказе source=midcap", rej[0].get("source") == "midcap",
              f"got {rej[0].get('source')}")


def test_per_source_age_dmi5_stale_beyond_300():
    """dmi5 старше 300 с от закрытия отклоняется, max_age_sec в отказе = 300."""
    per = {"midcap": 90, "dmi5": 300}
    bot = _setup_bot(90, per_source=per)
    sig = _make_signal(ts_ms=int(time.time() * 1000) - 400 * 1000,
                       tag="dmi5", source="dmi5")
    bot._handle_signal(sig, int(time.time() * 1000))
    rej = _rejections(bot, sig["signal_id"])
    check("dmi5 возрастом 340 с отклонён", len(rej) == 1, len(rej))
    if rej:
        check("max_age_sec=300", rej[0].get("max_age_sec") == 300,
              f"got {rej[0].get('max_age_sec')}")
        check("signal_age_sec ≈ 340",
              340 - 10 <= (rej[0].get("signal_age_sec") or 0) <= 350,
              f"got {rej[0].get('signal_age_sec')}")


def test_unknown_source_uses_fallback_age():
    """Для источника вне карты действует fallback max_signal_age."""
    bot = _setup_bot(90, per_source={"midcap": 90, "dmi5": 300})
    bot.max_signal_age = 90
    sig = _make_signal(ts_ms=int(time.time() * 1000) - 200 * 1000,
                       tag="weird9")
    bot._handle_signal(sig, int(time.time() * 1000))
    rej = _rejections(bot, sig["signal_id"])
    check("неизвестный источник режется fallback-порогом", len(rej) == 1,
          len(rej))
    if rej:
        check("max_age_sec=90 (fallback)", rej[0].get("max_age_sec") == 90,
              f"got {rej[0].get('max_age_sec')}")


def test_no_vol_ratio_guard():
    """В боте нет vol_ratio-фильтра (порог живёт в скринере)."""
    bot = _setup_bot(90)
    check("нет атрибута entry_min_vol_ratio",
          not hasattr(bot, "entry_min_vol_ratio"))
    check("нет атрибута entry_max_signal_age_sec",
          not hasattr(bot, "entry_max_signal_age_sec"))
    sig = _make_signal(vol_ratio=0.1)  # низкий vol_ratio
    bot._handle_signal(sig, int(time.time() * 1000))
    check("низкий vol_ratio не блокирует вход (фильтр в скринере)",
          _rejections(bot, sig["signal_id"]) == [])


def test_default_max_age_is_90():
    """Дефолт конструктора и CLI-флага — 90 секунд (fallback)."""
    import inspect
    sig = inspect.signature(E.DcaBot.__init__)
    check("дефолт max_signal_age = 90",
          sig.parameters["max_signal_age"].default == 90,
          f"got {sig.parameters['max_signal_age'].default}")
    check("дефолты по источникам midcap 90 / dmi5 300",
          E.DEFAULT_SIGNAL_MAX_AGE_PER_SOURCE
          == {"midcap": 90, "dmi5": 300},
          E.DEFAULT_SIGNAL_MAX_AGE_PER_SOURCE)
    check("entry_guard-параметров в конструкторе нет",
          "entry_min_vol_ratio" not in sig.parameters
          and "entry_max_signal_age_sec" not in sig.parameters)


def main() -> int:
    test_fresh_signal_passes()
    test_age_from_candle_close()
    test_stale_signal_blocked()
    test_negative_age_not_blocked()
    test_age_threshold_can_be_disabled()
    test_per_source_age_dmi5_is_longer()
    test_per_source_age_dmi5_stale_beyond_300()
    test_unknown_source_uses_fallback_age()
    test_no_vol_ratio_guard()
    test_default_max_age_is_90()
    if FAILS:
        print(f"\nFAILED: {FAILS}")
        return 1
    print("\nALL ENTRY GUARD TESTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
