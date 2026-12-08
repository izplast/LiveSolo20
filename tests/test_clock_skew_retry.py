"""Монитор должен делать один повтор после 10002 (timestamp вне окна).

Регрессия: телефон иногда замораживает процесс на 5-25 с. Подпись считается до
отправки, поэтому запрос приходит с устаревшим timestamp и Bybit отвечает
10002. `_check` уже пересеивает часы, но у monitor-контура 1 попытка — тик
терялся целиком (reconcile_positions + monitor). За сутки 24.11 таких отказов
накопилось 148.

Правило: на monitor после 10002 — ровно один повтор без паузы (timestamp уже
свежий). На trade поведение не меняется (4 попытки). Остальные ошибки монитора
по-прежнему падают с первой попытки: следующий тик через 3 с, ждать незачем.

Запуск:  python3 tests/test_clock_skew_retry.py   (код 0 = ок)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import executor as E
from resilience import MaxRetriesError

FAILS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAILS
    if not cond:
        FAILS += 1
        print(f"FAIL {name} {detail}")
    else:
        print(f"OK   {name}" + (f" — {detail}" if detail else ""))


def make_client() -> E.BybitClient:
    c = E.BybitClient(E.BybitConfig(api_key="k", api_secret="s", demo=True))
    # Ретраи не должны спать в тесте.
    for caller in c.callers.values():
        caller._sleep = lambda _d: None
    return c


def try_call(c: E.BybitClient, fn, purpose: str):
    """Вернуть (результат|None, исключение|None)."""
    try:
        return c._call_resilient(fn, purpose=purpose), None
    except Exception as e:  # noqa: BLE001
        return None, e


def main() -> int:
    # ── распознавание 10002 в цепочке причин ────────────────────────────────
    skew = E.BybitApiError(10002, "timestamp", retryable=True)
    check("_is_clock_skew видит прямой 10002", E._is_clock_skew(skew))
    wrapped = MaxRetriesError("исчерпаны попытки (1)")
    wrapped.__cause__ = skew
    check("_is_clock_skew видит 10002 внутри MaxRetriesError",
          E._is_clock_skew(wrapped))
    check("_is_clock_skew не срабатывает на 10001",
          not E._is_clock_skew(E.BybitApiError(10001, "qty")))
    check("_is_clock_skew не срабатывает на ValueError",
          not E._is_clock_skew(ValueError("x")))

    # ── monitor: 10002 один раз → повтор и успех ───────────────────────────
    c = make_client()
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise E.BybitApiError(10002, "timestamp", retryable=True)
        return {"ok": 1}

    res, err = try_call(c, flaky, "monitor")
    check("monitor: повтор после 10002", res == {"ok": 1} and err is None, str(err))
    check("monitor: ровно 2 запроса", len(calls) == 2, len(calls))
    check("monitor: деградации нет", "monitor" not in c._degraded_since)

    # ── monitor: 10002 дважды → ровно один повтор, дальше ошибка ───────────
    c = make_client()
    calls = []

    def always_skew():
        calls.append(1)
        raise E.BybitApiError(10002, "timestamp", retryable=True)

    res, err = try_call(c, always_skew, "monitor")
    check("monitor: повтор не бесконечный", res is None and err is not None)
    check("monitor: всего 2 запроса при повторном 10002", len(calls) == 2, len(calls))
    # Исчерпание повторов даёт MaxRetriesError (сам не retryable), но внутри
    # лежит 10002 — деградацию помечаем: иначе blind_block_sec не сработает.
    check("monitor: повторный отказ помечает деградацию",
          "monitor" in c._degraded_since)

    # ── monitor: обычный таймаут по-прежнему без повтора ───────────────────
    c = make_client()
    calls = []

    def dead():
        calls.append(1)
        raise ConnectionError("read timed out")

    res, err = try_call(c, dead, "monitor")
    check("monitor: таймаут падает с первой попытки",
          res is None and isinstance(err, Exception) and len(calls) == 1, len(calls))
    check("monitor: таймаут помечает деградацию",
          "monitor" in c._degraded_since)

    # ── trade: 10002 по-прежнему 4 попытки ─────────────────────────────────
    c = make_client()
    calls = []

    def trade_skew():
        calls.append(1)
        raise E.BybitApiError(10002, "timestamp", retryable=True)

    res, err = try_call(c, trade_skew, "trade")
    check("trade: 4 попытки не изменились", len(calls) == 4, len(calls))
    check("trade: ошибка пробрасывается", res is None and err is not None)

    # ── trade: успех после одного 10002 ────────────────────────────────────
    c = make_client()
    calls = []

    def trade_recover():
        calls.append(1)
        if len(calls) == 1:
            raise E.BybitApiError(10002, "timestamp", retryable=True)
        return {"ok": 2}

    res, err = try_call(c, trade_recover, "trade")
    check("trade: восстановление после 10002", res == {"ok": 2} and err is None)

    # ── 10001 не ретраится ни на monitor, ни на trade ─────────────────────
    c = make_client()
    calls = []

    def bad_qty():
        calls.append(1)
        raise E.BybitApiError(10001, "qty invalid")

    res, err = try_call(c, bad_qty, "trade")
    check("trade: детерминированный 10001 без повторов", len(calls) == 1, len(calls))
    check("trade: детерминированный 10001 не помечает деградацию",
          "trade" not in c._degraded_since)

    # ── подавленный контекст не считается причиной ─────────────────────────
    suppressed = None
    try:
        raise ConnectionError("прошлая ошибка")
    except ConnectionError:
        try:
            raise E.BybitApiError(10001, "qty invalid") from None
        except E.BybitApiError as exc:
            suppressed = exc
    assert suppressed is not None
    check("подавленный контекст не делает ошибку retryable",
          not E._chain_has(suppressed, E._bybit_retryable))
    check("подавленный контекст не выглядит как 10002",
          not E._is_clock_skew(suppressed))

    # ── успех снимает флаг деградации ──────────────────────────────────────
    c = make_client()
    c._degraded_since["monitor"] = 0.0
    res, err = try_call(c, lambda: {"ok": 3}, "monitor")
    check("monitor: успешный вызов снимает деградацию",
          res == {"ok": 3} and "monitor" not in c._degraded_since)

    if FAILS:
        print(f"\nFAILED: {FAILS}")
        return 1
    print("\nВсе проверки пройдены.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
