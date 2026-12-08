"""WS: подключение не должно ставить всё на первый адрес из getaddrinfo.

asyncio без `happy_eyeballs_delay` перебирает адреса ПОСЛЕДОВАТЕЛЬНО и
переходит к следующему только по OSError. Зависший connect (SYN уходит в
никуда) не даёт OSError — он висит, и весь `open_timeout` уходит на него.

`stream.bybit.com` отдаёт 8 адресов IPv6 раньше первого IPv4 (10 резолвов
из 10), поэтому при мёртвом IPv6-пути шанса дойти до IPv4 нет: каждая
попытка падает ровно по open_timeout. 17.11 06:31–06:49 так прошло 19
попыток подряд, а REST по IPv4-only хосту (api-demo.bybit.com) в те же
минуты работал.

Тест оффлайн: поднимает локальный ws-сервер, рядом — «чёрный ход»
(слушающий сокет с забитой очередью accept) и подменяет резолв так, чтобы
чёрный ход оказался ПЕРВЫМ адресом. Без правки — таймаут, с правкой —
успех за доли секунды.

Запуск:  python3 tests/test_ws_happy_eyeballs.py   (код 0 = ок)
"""
import asyncio
import socket
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import websockets  # noqa: E402
from websockets.asyncio.server import serve  # noqa: E402

import live_screener_midcap as ls  # noqa: E402
import executor  # noqa: E402

FAILS = []


def check(name, cond, got=None):
    if cond:
        print(f"ok   {name}")
    else:
        print(f"FAIL {name} got={got}")
        FAILS.append(name)


# ---------------------------------------------------------------------------
# 1. Оба клиента передают задержку в websockets.connect
# ---------------------------------------------------------------------------
def test_screener_passes_delay():
    s = ls.MidcapScreener(dry_run=True)
    s.symbols = []
    s.ws_url = "wss://example.invalid/v5/public/linear"
    captured = {}

    def fake_connect(url, **kw):
        captured.update(kw)
        captured["url"] = url
        s._stop.set()          # выходим из цикла после первой же попытки
        raise RuntimeError("captured")

    orig = ls.websockets.connect
    ls.websockets.connect = fake_connect
    try:
        asyncio.run(s._ws_loop())
    finally:
        ls.websockets.connect = orig

    check("скринер: happy_eyeballs_delay передан в connect",
          captured.get("happy_eyeballs_delay") == ls.WS_HAPPY_EYEBALLS_DELAY,
          captured)
    check("скринер: задержка в разумных пределах (0; 1]",
          isinstance(ls.WS_HAPPY_EYEBALLS_DELAY, float)
          and 0 < ls.WS_HAPPY_EYEBALLS_DELAY <= 1.0,
          ls.WS_HAPPY_EYEBALLS_DELAY)
    check("скринер: open_timeout остался прежним",
          captured.get("open_timeout") == ls.WS_OPEN_TIMEOUT,
          captured.get("open_timeout"))


def test_executor_passes_delay():
    feed = executor.MainnetQuoteFeed()
    captured = {}

    class FakeWebsockets:
        @staticmethod
        def connect(url, **kw):
            captured.update(kw)
            captured["url"] = url
            feed._stop_evt.set()
            raise RuntimeError("captured")

    asyncio.run(feed._main(FakeWebsockets))

    check("исполнитель: happy_eyeballs_delay передан в connect",
          captured.get("happy_eyeballs_delay")
          == executor.MainnetQuoteFeed.WS_HAPPY_EYEBALLS_DELAY,
          captured)
    check("исполнитель: задержка в разумных пределах (0; 1]",
          0 < executor.MainnetQuoteFeed.WS_HAPPY_EYEBALLS_DELAY <= 1.0,
          executor.MainnetQuoteFeed.WS_HAPPY_EYEBALLS_DELAY)


# ---------------------------------------------------------------------------
# 2. Функциональная проверка: первый адрес висит
# ---------------------------------------------------------------------------
def _blackhole(host):
    """Слушающий сокет с забитой очередью accept: новые SYN не проходят."""
    fam = socket.AF_INET6 if ":" in host else socket.AF_INET
    srv = socket.socket(fam, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    fillers = []
    for _ in range(4):
        c = socket.socket(fam, socket.SOCK_STREAM)
        c.setblocking(False)
        try:
            c.connect((host, port))
        except (BlockingIOError, OSError):
            pass
        fillers.append(c)
    return srv, port, fillers


def _patch_resolver(host, entries):
    """Подменяет резолв одного хоста на заданный список адресов."""
    real = socket.getaddrinfo

    def fake(h, port, family=0, type=0, proto=0, flags=0):
        if h != host:
            return real(h, port, family, type, proto, flags)
        return [(fam, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sa)
                for fam, sa in entries]

    socket.getaddrinfo = fake
    return real


async def _scenario():
    host = "hop.test"
    async def handler(ws):
        await ws.wait_closed()          # держим соединение, клиенту больше нечего ждать

    server = await serve(handler, "127.0.0.1", 0)
    srv_port = server.sockets[0].getsockname()[1]
    # «первый» адрес — IPv6, если он есть в системе (как у stream.bybit.com),
    # иначе тот же IPv4: проверяется порядок, а не семья.
    bh_host, bh_srv, fillers = None, None, []
    try:
        bh_host = "::1"
        bh_srv, bh_port, fillers = _blackhole(bh_host)
        entries = [(socket.AF_INET6, ("::1", bh_port, 0, 0)),
                   (socket.AF_INET, ("127.0.0.1", srv_port))]
    except OSError:
        bh_host = "127.0.0.1"
        bh_srv, bh_port, fillers = _blackhole(bh_host)
        entries = [(socket.AF_INET, ("127.0.0.1", bh_port)),
                   (socket.AF_INET, ("127.0.0.1", srv_port))]

    url = f"ws://{host}:{srv_port}/v5/public/linear"
    real = _patch_resolver(host, entries)
    try:
        # A. как было: без happy eyeballs — ставка на первый адрес
        t0 = time.time()
        err = None
        try:
            async with websockets.connect(url, ping_interval=None,
                                          open_timeout=2) as ws:
                pass
        except Exception as e:  # noqa: BLE001
            err = e
        dt_a = time.time() - t0
        check("без happy eyeballs: провал по таймауту, а не переход на второй адрес",
              err is not None and "opening handshake" in str(err)
              and 1.9 <= dt_a <= 2.6, f"{dt_a:.2f}s {type(err).__name__}: {err}")

        # B. с правкой — адрес пробуется веером
        t0 = time.time()
        peer = None
        async with websockets.connect(url, ping_interval=None, open_timeout=2,
                                      happy_eyeballs_delay=0.25) as ws:
            peer = ls._peer_label(ws)
        dt_b = time.time() - t0
        check("с happy eyeballs: подключились к живому адресу",
              dt_b < 1.5, f"{dt_b:.2f}s")
        check("_peer_label показывает семью и адрес живого пира",
              peer is not None and peer.startswith("IPv4 127.0.0.1"), peer)
    finally:
        socket.getaddrinfo = real
        server.close()
        await server.wait_closed()
        for c in fillers:
            c.close()
        bh_srv.close()


def test_falls_over_to_second_address():
    asyncio.run(_scenario())


if __name__ == "__main__":
    test_screener_passes_delay()
    test_executor_passes_delay()
    test_falls_over_to_second_address()
    if FAILS:
        print(f"FAILED: {len(FAILS)}")
        sys.exit(1)
    print("ALL OK: happy eyeballs")
