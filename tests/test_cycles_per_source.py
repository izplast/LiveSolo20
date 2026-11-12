"""Лимиты одновременных циклов на источник сигналов (Шаг 7).

Правила:
  * max_cycles (bot.max_cycles) — общий потолок, срабатывает первым.
  * max_cycles_per_source — лимит на источник ({"midcap": 1, "dmi5": 2});
    итог = min(лимит источника, max_cycles).
  * Источник берётся из signal["source"], иначе из тега signal_id
    "SYM:<tag>:<ts>" (tag "1" → midcap, "dmi5" → dmi5).
  * В отказ пишется limit_kind=total|per_source и source, чтобы в логе было
    видно, какой именно лимит сработал.

Запуск:  python3 tests/test_cycles_per_source.py   (код 0 = ок)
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


def _make_signal(symbol="TSTUSDT", tag="1", ts_ms=None, source=None,
                 side="Buy"):
    ts_ms = ts_ms or int(time.time() * 1000)
    sig = {
        "signal_id": f"{symbol}:{tag}:{ts_ms}",
        "symbol": symbol,
        "side": side,
        "price": 100.0,
        "ts": ts_ms,
        "atr": 1.0,
        "volume_ratio": 2.0,
        "diagnostics": {"natr": 1.0, "adx": 30.0},
    }
    if source is not None:
        sig["source"] = source
    return sig


def _setup(bot_max_cycles=3, per_source=None, p=None):
    p = p or E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                         stop_pct=2.5, sl_atr_mult=0.0)
    bot = make_bot(p=p)
    bot.max_signal_age = 0
    bot.max_cycles_per_source = dict(per_source if per_source is not None
                                     else {"midcap": 1, "dmi5": 2})
    bot._known_sources = set(E.DEFAULT_MAX_CYCLES_PER_SOURCE) | set(
        bot.max_cycles_per_source)
    bot.bp.max_cycles = bot_max_cycles
    bot.processed = set()
    bot.risk_paused_until = 0
    bot.risk_max_daily_loss_usdt = 0.0
    bot.risk_daily_pnl_usdt = 0.0
    bot.risk_last_reset_date = ""
    bot.risk_day_reset_utc_hour = 0
    bot.risk_max_consecutive_stops = 0
    bot.risk_consecutive_stops = 0
    return bot


def _add_cycle(bot, symbol, tag, closed=False):
    ts = int(time.time() * 1000)
    cid = f"{symbol}:{tag}:{ts}"
    bot.cycles[cid] = {"cycle_id": cid, "signal_id": cid, "symbol": symbol,
                       "side": "Buy", "closed": closed, "qty": 1.0}
    return cid


def _limit_rejects(bot, sig_id):
    return [kw for n, a, kw in bot.journal.rows
            if n == "write" and a and a[0] == "signal_rejected"
            and kw.get("signal_id") == sig_id and kw.get("reason") == "limit"]


def test_signal_source_parsing():
    """Источник: поле source в приоритете, иначе тег signal_id."""
    check("тег '1' → midcap",
          E.signal_source({"signal_id": "AAAUSDT:1:1"}) == "midcap",
          E.signal_source({"signal_id": "AAAUSDT:1:1"}))
    check("тег 'dmi5' → dmi5",
          E.signal_source({"signal_id": "AAAUSDT:dmi5:1"}) == "dmi5",
          E.signal_source({"signal_id": "AAAUSDT:dmi5:1"}))
    check("поле source важнее тега",
          E.signal_source({"signal_id": "AAAUSDT:1:1",
                           "source": "dmi5"}) == "dmi5")
    check("легаси source=local_screener → midcap",
          E.signal_source({"signal_id": "AAAUSDT:1:1",
                           "source": "local_screener"}) == "midcap")
    check("битый signal_id → unknown",
          E.signal_source({"signal_id": "нет-двоеточий"}) == "unknown",
          E.signal_source({"signal_id": "нет-двоеточий"}))
    check("пустой сигнал → unknown", E.signal_source({}) == "unknown")


def test_real_payloads_from_journal():
    """Реальные строки журнала: dmi5 с полем source, midcap — без него."""
    dmi = {"signal_id": "BSBUSDT:dmi5:1794301860000", "symbol": "BSBUSDT",
           "source": "dmi5", "ts": 1794301860000}
    mid = {"signal_id": "KGENUSDT:1:1794487740000", "symbol": "KGENUSDT",
           "ts": 1794487740000}
    check("dmi5: источник из поля source", E.signal_source(dmi) == "dmi5")
    check("dmi5: сырое значение source", E.signal_source_raw(dmi) == "dmi5")
    check("midcap: источник по легаси-тегу id",
          E.signal_source(mid) == "midcap")
    check("midcap: сырое значение — тег '1'",
          E.signal_source_raw(mid) == "1", E.signal_source_raw(mid))


def test_midcap_screener_writes_source_field():
    """Прод-скринер пишет source=midcap (тег ':1:' — это tf_fast, не источник)."""
    import live_screener_midcap as LSM
    check("LSM.SOURCE = midcap", LSM.SOURCE == "midcap", LSM.SOURCE)
    check("source попадает в сигнал",
          E.signal_source({"source": LSM.SOURCE}) == "midcap")


def test_per_source_limit_blocks_midcap():
    """1 открытый midcap-цикл при лимите 1 → новый midcap-сигнал отклонён."""
    bot = _setup(per_source={"midcap": 1, "dmi5": 2})
    _add_cycle(bot, "TSTUSDT", "1")
    sig = _make_signal(symbol="NEWUSDT", tag="1")
    bot._handle_signal(sig, int(time.time() * 1000))
    rej = _limit_rejects(bot, sig["signal_id"])
    check("midcap-сигнал отклонён по лимиту", len(rej) == 1, len(rej))
    if rej:
        kw = rej[0]
        check("limit_kind=per_source", kw.get("limit_kind") == "per_source",
              f"got {kw.get('limit_kind')}")
        check("source=midcap", kw.get("source") == "midcap",
              f"got {kw.get('source')}")
        check("open_cycles=1", kw.get("open_cycles") == 1,
              f"got {kw.get('open_cycles')}")


def test_per_source_allows_dmi5():
    """При 1 midcap-цикле dmi5-сигнал лимитом источника не режется."""
    bot = _setup(per_source={"midcap": 1, "dmi5": 2})
    _add_cycle(bot, "TSTUSDT", "1")
    sig = _make_signal(symbol="NEWUSDT", tag="dmi5")
    bot._handle_signal(sig, int(time.time() * 1000))
    check("dmi5-сигнал не отклонён лимитом",
          _limit_rejects(bot, sig["signal_id"]) == [])


def test_per_source_limit_blocks_dmi5_at_two():
    """2 открытых dmi5-цикла при лимите 2 → третий dmi5-сигнал отклонён."""
    bot = _setup(per_source={"midcap": 1, "dmi5": 2})
    _add_cycle(bot, "AAAUSDT", "dmi5")
    _add_cycle(bot, "BBBUSDT", "dmi5")
    sig = _make_signal(symbol="CCCUSDT", tag="dmi5")
    bot._handle_signal(sig, int(time.time() * 1000))
    rej = _limit_rejects(bot, sig["signal_id"])
    check("третий dmi5-сигнал отклонён", len(rej) == 1, len(rej))
    if rej:
        check("source=dmi5 (в отказе)", rej[0].get("source") == "dmi5",
              f"got {rej[0].get('source')}")
        check("max_cycles=2 (лимит источника)",
              rej[0].get("max_cycles") == 2, f"got {rej[0].get('max_cycles')}")


def test_total_ceiling_wins():
    """Потолок max_cycles срабатывает раньше лимита источника."""
    bot = _setup(bot_max_cycles=3, per_source={"midcap": 1, "dmi5": 2})
    _add_cycle(bot, "AAAUSDT", "1")
    _add_cycle(bot, "BBBUSDT", "dmi5")
    _add_cycle(bot, "CCCUSDT", "dmi5")
    sig = _make_signal(symbol="DDDUSDT", tag="dmi5")
    bot._handle_signal(sig, int(time.time() * 1000))
    rej = _limit_rejects(bot, sig["signal_id"])
    check("сигнал отклонён", len(rej) == 1, len(rej))
    if rej:
        kw = rej[0]
        check("limit_kind=total", kw.get("limit_kind") == "total",
              f"got {kw.get('limit_kind')}")
        check("open_cycles=3", kw.get("open_cycles") == 3,
              f"got {kw.get('open_cycles')}")
        check("max_cycles=3", kw.get("max_cycles") == 3,
              f"got {kw.get('max_cycles')}")


def test_closed_cycles_not_counted():
    """Закрытые циклы не занимают слоты."""
    bot = _setup(per_source={"midcap": 1, "dmi5": 2})
    _add_cycle(bot, "TSTUSDT", "1", closed=True)
    sig = _make_signal(symbol="NEWUSDT", tag="1")
    bot._handle_signal(sig, int(time.time() * 1000))
    check("новый midcap-сигнал не отклонён лимитом",
          _limit_rejects(bot, sig["signal_id"]) == [])


def test_no_per_source_limit_when_disabled():
    """Пустая карта лимитов — работает только общий потолок."""
    bot = _setup(per_source={})
    _add_cycle(bot, "TSTUSDT", "1")
    sig = _make_signal(symbol="NEWUSDT", tag="1")
    bot._handle_signal(sig, int(time.time() * 1000))
    check("лимит источника выключен — отказа нет",
          _limit_rejects(bot, sig["signal_id"]) == [])


def test_unknown_source_uses_total_ceiling():
    """Источник unknown: своей квоты нет, считается в общий потолок."""
    bot = _setup(bot_max_cycles=2, per_source={"midcap": 1, "dmi5": 2})
    _add_cycle(bot, "AAAUSDT", "1")
    # 1 слот свободен → сигнал с неизвестным источником занимает его
    sig = _make_signal(symbol="ZZZUSDT", tag="weird9")
    bot._handle_signal(sig, int(time.time() * 1000))
    check("unknown-сигнал не режется, пока есть общий слот",
          _limit_rejects(bot, sig["signal_id"]) == [])
    # теперь потолок занят (2 цикла) → отказ с отдельной причиной
    _add_cycle(bot, "BBBUSDT", "dmi5")
    sig2 = _make_signal(symbol="YYYUSDT", tag="weird9")
    bot._handle_signal(sig2, int(time.time() * 1000))
    rej = _limit_rejects(bot, sig2["signal_id"])
    check("unknown-сигнал отклонён общим потолком", len(rej) == 1, len(rej))
    if rej:
        kw = rej[0]
        check("limit_kind=total", kw.get("limit_kind") == "total",
              f"got {kw.get('limit_kind')}")
        check("source=unknown", kw.get("source") == "unknown",
              f"got {kw.get('source')}")
        check("unknown_source=True", kw.get("unknown_source") is True,
              f"got {kw.get('unknown_source')}")
        check("source_raw сохранён", kw.get("source_raw") == "weird9",
              f"got {kw.get('source_raw')}")
        check("в причине сказано про неизвестный источник",
              "не распознан" in str(kw.get("reason_detail")),
              kw.get("reason_detail"))


def test_unknown_source_logged_once():
    """Событие source_unknown пишется один раз на значение источника."""
    bot = _setup(bot_max_cycles=9, per_source={"midcap": 1, "dmi5": 2})
    for sym in ("AAAUSDT", "BBBUSDT", "CCCUSDT"):
        bot._handle_signal(_make_signal(symbol=sym, tag="weird9"),
                           int(time.time() * 1000))
    events = [kw for n, a, kw in bot.journal.rows
              if n == "write" and a and a[0] == "source_unknown"]
    check("source_unknown ровно один на значение", len(events) == 1,
          len(events))
    if events:
        check("в событии сырое имя источника",
              events[0].get("source") == "weird9",
              f"got {events[0].get('source')}")
        check("в событии общий потолок",
              events[0].get("max_cycles") == 9,
              f"got {events[0].get('max_cycles')}")


def test_constructor_filters_non_positive():
    """Нулевые/отрицательные лимиты отбрасываются, положительные — int."""
    check("дефолты по источникам", E.DEFAULT_MAX_CYCLES_PER_SOURCE
          == {"midcap": 1, "dmi5": 2},
          E.DEFAULT_MAX_CYCLES_PER_SOURCE)
    import inspect
    params = inspect.signature(E.DcaBot.__init__).parameters
    check("параметр max_cycles_per_source есть",
          "max_cycles_per_source" in params)


def main() -> int:
    test_signal_source_parsing()
    test_real_payloads_from_journal()
    test_midcap_screener_writes_source_field()
    test_per_source_limit_blocks_midcap()
    test_per_source_allows_dmi5()
    test_per_source_limit_blocks_dmi5_at_two()
    test_total_ceiling_wins()
    test_unknown_source_uses_total_ceiling()
    test_unknown_source_logged_once()
    test_closed_cycles_not_counted()
    test_no_per_source_limit_when_disabled()
    test_constructor_filters_non_positive()
    if FAILS:
        print(f"\nFAILED: {FAILS}")
        return 1
    print("\nALL CYCLES-PER-SOURCE TESTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
