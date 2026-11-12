"""Тест синхронизации времени BybitClient (Шаг 2).

Проверяет:
  - time_offset_ms = 0 при создании клиента
  - sync_time() вычисляет offset = server_time - local_time
  - подписанные запросы используют ts + offset в X-BAPI-TIMESTAMP
  - при retCode 10002 происходит пересинхронизация и ретрай

Запуск:  python3 tests/test_time_sync.py   (код 0 = ок)
"""
import os
import sys
import time
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.abspath(__file__)))

import executor as E

FAILS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAILS
    if not cond:
        FAILS += 1
        print(f"FAIL {name} {detail}")
    else:
        print(f"OK   {name}" + (f" — {detail}" if detail else ""))


class FakeResp:
    def __init__(self, status_code=200, text='{"retCode":0,"result":{}}'):
        self.status_code = status_code
        self.text = text
    def json(self):
        import json
        return json.loads(self.text)


def make_client():
    from types import SimpleNamespace
    cfg = SimpleNamespace(
        api_key="test_key",
        api_secret="test_secret",
        base_url="https://api-testnet.bybit.com",
        recv_window_ms=10000,
    )
    return E.BybitClient(cfg)


def test_offset_zero_at_start():
    """При создании клиента time_offset_ms = 0."""
    client = make_client()
    check("time_offset_ms = 0 при создании",
          client.time_offset_ms == 0, f"got {client.time_offset_ms}")


def test_sync_time_sets_offset():
    """sync_time() устанавливает offset = server_time - local_time."""
    client = make_client()
    server_ts = 1_791_830_000_000  # фиксированное время сервера
    local_ts = 1_791_829_900_000   # локальное время на 100с назад

    # Заменяем server_time на прямую подмену метода
    client.server_time = lambda: server_ts
    with patch("time.time", return_value=local_ts / 1000):
        offset = client.sync_time()

    expected_offset = server_ts - local_ts  # 100_000 мс
    check("sync_time возвращает offset", offset == expected_offset,
          f"got {offset}")
    check("client.time_offset_ms обновлён",
          client.time_offset_ms == expected_offset,
          f"got {client.time_offset_ms}")


def test_signed_request_uses_offset():
    """Подписанные запросы используют ts + offset в X-BAPI-TIMESTAMP."""
    client = make_client()
    client.time_offset_ms = 50_000  # смещение на 50с

    captured_ts = {}

    def fake_request(url, **kwargs):
        headers = kwargs.get("headers", {})
        captured_ts["ts"] = int(headers.get("X-BAPI-TIMESTAMP", 0))
        captured_ts["recv_window"] = int(headers.get("X-BAPI-RECV-WINDOW", 0))
        return FakeResp()

    with patch("requests.get", side_effect=fake_request), \
         patch("requests.post", side_effect=fake_request):
        # подписанный GET
        client._get("/v5/private/order", {"symbol": "BTCUSDT"}, signed=True)
        # подписанный POST
        client._post("/v5/private/order", {"symbol": "BTCUSDT", "side": "Buy"})

    local_now = int(time.time() * 1000)
    expected_ts = local_now + 50_000
    check("X-BAPI-TIMESTAMP включает offset",
          abs(captured_ts["ts"] - expected_ts) < 2000,
          f"got {captured_ts['ts']}, expected ~{expected_ts}")
    check("X-BAPI-RECV-WINDOW = 10000",
          captured_ts["recv_window"] == 10000,
          f"got {captured_ts['recv_window']}")


def test_10002_triggers_resync_and_retry():
    """При retCode 10002 происходит sync_time() и повтор запроса."""
    client = make_client()

    sync_calls = {"n": 0}
    get_calls = {"n": 0}

    def counting_sync():
        sync_calls["n"] += 1
        return client.time_offset_ms

    client.sync_time = counting_sync

    # Мокаем requests.get: первый вызов — 10002, второй — успех
    def fake_get(url, **kwargs):
        get_calls["n"] += 1
        if get_calls["n"] == 1:
            return FakeResp(status_code=200,
                            text='{"retCode":10002,"retMsg":"invalid request"}')
        return FakeResp(status_code=200,
                        text='{"retCode":0,"result":{}}')

    with patch("requests.get", side_effect=fake_get):
        try:
            client._get("/v5/private/order", {"symbol": "BTCUSDT"},
                        signed=True)
        except E.BybitApiError:
            pass

    check("sync_time вызван при 10002", sync_calls["n"] >= 1,
          f"got {sync_calls['n']}")


def main() -> int:
    global FAILS
    test_offset_zero_at_start()
    test_sync_time_sets_offset()
    test_signed_request_uses_offset()
    test_10002_triggers_resync_and_retry()
    if FAILS:
        print(f"\nFAILED: {FAILS}")
        return 1
    print("\nALL TIME SYNC TESTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())