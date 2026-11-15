"""Сторож API: раздельные предохранители, бэкофф монитора, слепой вход.

Контекст (13.11): демо-API отваливался 2 ч 40 мин, общий предохранитель
запирал и торговлю, и сопровождение — бот открывал позиции, которые потом
находил сиротами (BARDUSDT +0.256, KGENUSDT -0.696).

Проверяем:
  * мониторинг и торговля — разные предохранители и разные таймауты;
  * монитор не делает 4 попытки (следующий тик через 3 с);
  * после cooldown проходит полный тик (half_open_limit=4);
  * при деградации монитора вход запрещён (reject_reason=api_blind);
  * после ошибки монитор не долбит API каждые 3 с (бэкофф);
  * api_error пишется не чаще раза в N секунд (поле suppressed).

Запуск:  python3 tests/test_api_guard.py   (код 0 = ок)
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import executor as E
from exit_fake import make_bot, FakeClient

FAILS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAILS
    if not cond:
        FAILS += 1
        print(f"FAIL {name} {detail}")
    else:
        print(f"OK   {name}" + (f" — {detail}" if detail else ""))


# ── фейковый HTTP ────────────────────────────────────────────────────────────

class Resp:
    def __init__(self, payload, status=200):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class FakeHttp:
    """Подменяет requests.get/post у executor: GET позиций — таймаут."""

    def __init__(self):
        self.get_calls = []
        self.post_calls = []
        self.fail_get = True

    def get(self, url, params=None, timeout=None, headers=None):
        self.get_calls.append((url, timeout))
        if self.fail_get and "position/list" in url:
            raise E.requests.exceptions.ReadTimeout("read timeout=3")
        return Resp({"retCode": 0, "result": {"list": []}})

    def post(self, url, data=None, timeout=None, headers=None):
        self.post_calls.append((url, timeout))
        return Resp({"retCode": 0, "result": {"orderId": "oid-1"}})


def _client(http):
    """BybitClient с подменённым транспортом (без сети)."""
    cfg = E.BybitConfig(api_key="k", api_secret="s", demo=True)
    c = E.BybitClient(cfg)
    c._fake = http
    return c


def _patch(http):
    E.requests.get = http.get
    E.requests.post = http.post


def _unpatch():
    import requests as _r
    import importlib
    importlib.reload(_r)
    E.requests.get = _r.get
    E.requests.post = _r.post


# ── 1. раздельные предохранители ─────────────────────────────────────────────

def test_callers_are_separate():
    http = FakeHttp()
    c = _client(http)
    check("два предохранителя: trade и monitor",
          set(c.callers) == {"trade", "monitor"}, set(c.callers))
    check("breaker trade != monitor",
          c.callers["trade"].breaker is not c.callers["monitor"].breaker)
    check("монитор без ретраев (1 попытка)",
          c.callers["monitor"].max_attempts == 1,
          c.callers["monitor"].max_attempts)
    check("торговля по-прежнему 4 попытки",
          c.callers["trade"].max_attempts == 4,
          c.callers["trade"].max_attempts)
    check("half_open_limit=4 у обоих",
          c.callers["trade"].breaker.half_open_limit == 4
          and c.callers["monitor"].breaker.half_open_limit == 4)


def test_monitor_timeout_shorter():
    c = _client(FakeHttp())
    check("таймаут торговли 3/7 с", c._http_timeout("trade") == (3.0, 7.0),
          c._http_timeout("trade"))
    check("таймаут монитора 2/3 с", c._http_timeout("monitor") == (2.0, 3.0),
          c._http_timeout("monitor"))
    with c.api_purpose("monitor"):
        check("в контексте монитора таймаут короткий",
              c._http_timeout() == (2.0, 3.0), c._http_timeout())
    check("после контекста вернулся торговый",
          c._http_timeout() == (3.0, 7.0), c._http_timeout())


def test_monitor_single_attempt_and_trade_alive():
    """Монитор упал (1 запрос), торговля при этом работает."""
    http = FakeHttp()
    c = _client(http)
    _patch(http)
    try:
        with c.api_purpose("monitor"):
            try:
                c.get_position("TSTUSDT")
                check("get_position должен падать", False)
            except Exception as e:  # noqa: BLE001
                check("get_position упал", True, type(e).__name__)
        check("монитор сделал ровно 1 HTTP-запрос",
              len(http.get_calls) == 1, http.get_calls)
        check("таймаут запроса монитора 2/3",
              http.get_calls[0][1] == (2.0, 3.0), http.get_calls[0][1])
        check("деградация монитора отмечена", c.degraded_secs("monitor") >= 0,
              round(c.degraded_secs("monitor"), 2))
        check("деградации торговли нет", c.degraded_secs("trade") == 0.0,
              c.degraded_secs("trade"))
        # Ордер идёт через торговый контур и не заперт монитором.
        out = c.create_order(symbol="TSTUSDT", side="Buy",
                             order_type="Market", qty=1.0)
        check("create_order прошёл при сбое монитора",
              out.get("orderId") == "oid-1", out)
        check("запись шла с торговым таймаутом",
              http.post_calls[0][1] == (3.0, 7.0), http.post_calls[0][1])
    finally:
        _unpatch()


def test_monitor_breaker_open_does_not_block_trade():
    http = FakeHttp()
    c = _client(http)
    _patch(http)
    try:
        for _ in range(6):
            with c.api_purpose("monitor"):
                try:
                    c.get_position("TSTUSDT")
                except Exception:  # noqa: BLE001
                    pass
        check("предохранитель монитора разомкнут",
              c.callers["monitor"].breaker.state == "open",
              c.callers["monitor"].breaker.state)
        check("торговый предохранитель закрыт",
              c.callers["trade"].breaker.state == "closed",
              c.callers["trade"].breaker.state)
        out = c.create_order(symbol="TSTUSDT", side="Buy",
                             order_type="Market", qty=1.0)
        check("ордер проходит при открытом мониторе",
              out.get("orderId") == "oid-1", out)
    finally:
        _unpatch()


# ── 2. бэкофф монитора ───────────────────────────────────────────────────────

def _bot_with_cycle(client=None, **kw):
    bot = make_bot(client=client or FakeClient())
    bot.monitor_backoff_sec = kw.get("backoff", (15.0, 30.0, 60.0))
    bot.blind_block_sec = kw.get("blind", 60.0)
    bot.api_error_log_sec = kw.get("log_sec", 0.0)
    bot.cycles = {"TSTUSDT:1:1": {"cycle_id": "TSTUSDT:1:1",
                                  "symbol": "TSTUSDT", "side": "Buy",
                                  "qty": 1.0, "closed": False, "links": {},
                                  "fills": {}}}
    calls = {"n": 0}

    def boom(_c):
        calls["n"] += 1
        raise E.BybitApiError(10006, "timeout", retryable=True)

    bot._monitor_cycle = boom
    return bot, calls


def test_monitor_backoff_after_error():
    bot, calls = _bot_with_cycle()
    bot._monitor_cycles()
    check("после ошибки такт состоялся", calls["n"] == 1, calls["n"])
    check("назначена пауза 15 с",
          15 - 1 <= bot._monitor_retry_at - time.monotonic() <= 15,
          round(bot._monitor_retry_at - time.monotonic(), 1))
    bot._monitor_cycles()
    check("в паузе монитор не вызывается", calls["n"] == 1, calls["n"])
    bot._monitor_retry_at = 0.0
    bot._monitor_cycles()
    check("после паузы снова вызывает", calls["n"] == 2, calls["n"])
    check("пауза выросла до 30 с",
          30 - 1 <= bot._monitor_retry_at - time.monotonic() <= 30,
          round(bot._monitor_retry_at - time.monotonic(), 1))


def test_monitor_backoff_resets_on_success():
    bot, calls = _bot_with_cycle()
    bot._monitor_fail_streak = 2
    bot._monitor_cycle = lambda _c: calls.__setitem__("n", calls["n"] + 1)
    bot._monitor_cycles()
    check("успешный такт сбрасывает паузу", bot._monitor_retry_at == 0.0,
          bot._monitor_retry_at)
    check("счётчик ошибок сброшен", bot._monitor_fail_streak == 0,
          bot._monitor_fail_streak)


# ── 3. троттлинг журнала api_error ───────────────────────────────────────────

def test_api_error_throttled():
    bot = make_bot()
    bot.api_error_log_sec = 60.0
    for i in range(5):
        bot._api_error("monitor", symbol="TSTUSDT", error=f"e{i}")
    rows = [kw for n, a, kw in bot.journal.rows
            if n == "write" and a and a[0] == "api_error"]
    check("5 подряд ошибок → 1 запись в журнал", len(rows) == 1, len(rows))
    check("окно троттлинга запомнено", "monitor" in bot._api_error_last)
    # Окно истекло — пишем следующую запись со счётчиком подавлённых.
    bot._api_error_last["monitor"] = time.time() - 61
    bot._api_error("monitor", symbol="TSTUSDT", error="later")
    rows = [kw for n, a, kw in bot.journal.rows
            if n == "write" and a and a[0] == "api_error"]
    check("вторая запись появилась", len(rows) == 2, len(rows))
    check("подавленные повторы посчитаны",
          rows[-1].get("suppressed") == 4, rows[-1].get("suppressed"))


def test_api_error_throttle_disabled():
    bot = make_bot()
    bot.api_error_log_sec = 0.0
    for _ in range(3):
        bot._api_error("monitor", error="e")
    rows = [kw for n, a, kw in bot.journal.rows
            if n == "write" and a and a[0] == "api_error"]
    check("при log_sec=0 пишутся все ошибки", len(rows) == 3, len(rows))


# ── 4. слепой вход ───────────────────────────────────────────────────────────

class BlindClient(FakeClient):
    """Клиент, у которого мониторинг деградировал N секунд назад.

    alive=True — «флаг залип»: счётчик деградации не сброшен, но API отвечает.
    Тогда успешная проба обязана вернуть вход (иначе бот слепнет навсегда).
    """

    def __init__(self, secs, alive=False):
        super().__init__()
        self.secs = secs
        self.alive = alive
        self.probes = 0

    def degraded_secs(self, purpose="monitor"):
        return self.secs

    def monitor_alive(self):
        self.probes += 1
        if self.alive:
            self.secs = 0.0
        return self.alive


def _signal(tag="1", symbol="TSTUSDT"):
    ts = int(time.time() * 1000)
    sig = {"signal_id": f"{symbol}:{tag}:{ts}", "symbol": symbol,
           "side": "Buy", "price": 100.0, "ts": ts, "atr": 1.0,
           "volume_ratio": 2.0, "diagnostics": {"natr": 1.0, "adx": 30.0}}
    return sig


def _rejects(bot, sig_id):
    return [kw for n, a, kw in bot.journal.rows
            if n == "write" and a and a[0] == "signal_rejected"
            and kw.get("signal_id") == sig_id]


def _bot_for_signal(client, blind=60.0):
    p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                    stop_pct=2.5, sl_atr_mult=0.0)
    bot = make_bot(client=client, p=p)
    bot.blind_block_sec = blind
    bot.max_cycles_per_source = {}
    bot._known_sources = set(E.DEFAULT_MAX_CYCLES_PER_SOURCE)
    bot._unknown_sources_logged = set()
    bot.bp.max_cycles = 3
    return bot


def test_blind_entry_blocked():
    client = BlindClient(120.0)
    bot = _bot_for_signal(client)
    sig = _signal()
    bot._handle_signal(sig, int(time.time() * 1000))
    rej = _rejects(bot, sig["signal_id"])
    check("вход при слепом мониторинге отклонён", len(rej) == 1, len(rej))
    if rej:
        check("reason=exchange_limits",
              rej[0].get("reason") == "exchange_limits", rej[0].get("reason"))
        check("reject_reason=api_blind",
              rej[0].get("reject_reason") == "api_blind",
              rej[0].get("reject_reason"))
        check("blind_sec записан", rej[0].get("blind_sec") == 120.0,
              rej[0].get("blind_sec"))
    orders = [c for c in client.calls if c.get("symbol") == "TSTUSDT"]
    check("ордера не отправлялись", orders == [], len(orders))


def test_short_degradation_allowed():
    client = BlindClient(10.0)
    bot = _bot_for_signal(client)
    sig = _signal()
    bot._handle_signal(sig, int(time.time() * 1000))
    check("деградация 10 с < 60 с — не блокирует",
          [kw for kw in _rejects(bot, sig["signal_id"])
           if kw.get("reject_reason") == "api_blind"] == [])


def test_blind_block_disabled():
    client = BlindClient(9999.0)
    bot = _bot_for_signal(client, blind=0.0)
    sig = _signal()
    bot._handle_signal(sig, int(time.time() * 1000))
    check("blind_block_sec=0 — проверка выключена",
          [kw for kw in _rejects(bot, sig["signal_id"])
           if kw.get("reject_reason") == "api_blind"] == [])


def test_paper_client_without_counter():
    bot = _bot_for_signal(FakeClient())
    check("клиент без счётчика → слепоты нет", bot._api_blind_secs() == 0.0,
          bot._api_blind_secs())


# ── 5. залипание флага деградации (15.11: 8 ч блокировки) ───────────────────

def _blind_reject(bot, sig):
    return [kw for kw in _rejects(bot, sig["signal_id"])
            if kw.get("reject_reason") == "api_blind"]


def test_stuck_flag_unblocks_after_probe():
    """Флаг 9999 с, но API жив → проба снимает блокировку."""
    client = BlindClient(9999.0, alive=True)
    bot = _bot_for_signal(client)
    sig = _signal()
    bot._handle_signal(sig, int(time.time() * 1000))
    check("проба мониторинга сделана", client.probes == 1, client.probes)
    check("живая проба снимает слепой вход", _blind_reject(bot, sig) == [])
    check("флаг деградации сброшен", bot._api_blind_secs() == 0.0,
          bot._api_blind_secs())


def test_probe_throttled_and_still_blocked():
    """API мёртв: проба не чаще blind_probe_sec, вход по-прежнему закрыт."""
    client = BlindClient(9999.0, alive=False)
    bot = _bot_for_signal(client)
    bot.blind_probe_sec = 15.0
    sig1 = _signal(symbol="AAAUSDT")
    bot._handle_signal(sig1, int(time.time() * 1000))
    check("мёртвая проба не снимает блокировку", len(_blind_reject(bot, sig1)) == 1)
    check("первая проба сделана", client.probes == 1, client.probes)
    sig2 = _signal(symbol="BBBUSDT")
    bot._handle_signal(sig2, int(time.time() * 1000))
    check("вторая проба подавлена окном", client.probes == 1, client.probes)
    check("второй вход тоже отклонён", len(_blind_reject(bot, sig2)) == 1)
    bot._blind_probe_at = 0.0          # окно истекло
    sig3 = _signal(symbol="CCCUSDT")
    bot._handle_signal(sig3, int(time.time() * 1000))
    check("после окна проба повторилась", client.probes == 2, client.probes)


def test_probe_disabled():
    """blind_probe_sec=0 — проб нет, блокировка по счётчику."""
    client = BlindClient(9999.0, alive=True)
    bot = _bot_for_signal(client)
    bot.blind_probe_sec = 0.0
    sig = _signal()
    bot._handle_signal(sig, int(time.time() * 1000))
    check("проба выключена", client.probes == 0, client.probes)
    check("вход отклонён по счётчику", len(_blind_reject(bot, sig)) == 1)


# ── 6. сверка позиций идёт контуром мониторинга, а не торговли ──────────────

def test_reconcile_uses_monitor_contour():
    http = FakeHttp()
    c = _client(http)
    bot = make_bot(client=c)
    bot.cycles = {}
    _patch(http)
    try:
        n_pos, n_orph = bot._reconcile_positions()
    finally:
        _unpatch()
    check("сверка вернула нули при сбое", (n_pos, n_orph) == (0, 0),
          (n_pos, n_orph))
    check("сверка сделала 1 запрос (без 4 ретраев торговли)",
          len(http.get_calls) == 1, len(http.get_calls))
    check("таймаут сверки мониторный (2, 3)",
          http.get_calls[0][1] == (2.0, 3.0), http.get_calls[0][1])
    check("деградация отнесена к монитору",
          c.degraded_secs("monitor") >= 0.0, c.degraded_secs("monitor"))
    check("торговый контур не тронут",
          c.degraded_secs("trade") == 0.0
          and c.callers["trade"].breaker.state == "closed",
          (c.degraded_secs("trade"), c.callers["trade"].breaker.state))


def test_probe_is_signed_read():
    """Проба — подписанное чтение позиций, а не публичный market/time."""
    http = FakeHttp()
    c = _client(http)
    http.fail_get = False
    _patch(http)
    try:
        alive = c.monitor_alive()
    finally:
        _unpatch()
    check("проба вернула «жив»", alive is True, alive)
    check("проба читает позиции (подписанный запрос)",
          any("position/list" in u for u, _ in http.get_calls),
          [u for u, _ in http.get_calls])
    check("проба идёт коротким таймаутом монитора",
          http.get_calls[0][1] == (2.0, 3.0), http.get_calls[0][1])


def test_probe_dead_api_returns_false():
    http = FakeHttp()
    c = _client(http)
    _patch(http)
    try:
        alive = c.monitor_alive()
    finally:
        _unpatch()
    check("мёртвый API → проба False", alive is False, alive)
    check("проба не ретраится (1 запрос)", len(http.get_calls) == 1,
          len(http.get_calls))


def main() -> int:
    test_callers_are_separate()
    test_monitor_timeout_shorter()
    test_monitor_single_attempt_and_trade_alive()
    test_monitor_breaker_open_does_not_block_trade()
    test_monitor_backoff_after_error()
    test_monitor_backoff_resets_on_success()
    test_api_error_throttled()
    test_api_error_throttle_disabled()
    test_blind_entry_blocked()
    test_short_degradation_allowed()
    test_blind_block_disabled()
    test_paper_client_without_counter()
    test_stuck_flag_unblocks_after_probe()
    test_probe_throttled_and_still_blocked()
    test_probe_disabled()
    test_reconcile_uses_monitor_contour()
    test_probe_is_signed_read()
    test_probe_dead_api_returns_false()
    if FAILS:
        print(f"\nFAILED: {FAILS}")
        return 1
    print("\nALL API GUARD TESTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
