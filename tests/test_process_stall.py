"""process_stall и короткий таймаут REST — измерение заморозок процесса.

Запуск:  python3 tests/test_process_stall.py   (код 0 = ок)
"""
import io
import json
import logging
import os
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import executor as E
import live_screener_midcap as ls
from exit_fake import make_bot, check

TMP = Path("/tmp/opencode/process-stall-test")
TMP.mkdir(parents=True, exist_ok=True)


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.msgs = []

    def emit(self, rec):
        self.msgs.append(rec.getMessage())


def journal_kinds(path):
    return [json.loads(line)["kind"]
            for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_executor_stall():
    jpath = TMP / "bot-stall.jsonl"
    jpath.unlink(missing_ok=True)
    bot = make_bot()
    bot.journal = E.CycleJournal(str(jpath))
    bot._last_monitor_tick = None

    check("executor: первый такт не считается паузой",
          bot._check_process_stall(100.0) is None)
    check("executor: 12с — не пауза",
          bot._check_process_stall(112.0) is None)

    h = Capture()
    E.logger.addHandler(h)
    try:
        gap = bot._check_process_stall(145.0)
    finally:
        E.logger.removeHandler(h)

    check("executor: gap=33с обнаружен", gap == 33.0, gap)
    rows = [json.loads(line)
            for line in jpath.read_text(encoding="utf-8").splitlines()
            if line]
    check("executor: process_stall в журнале",
          [r["kind"] for r in rows] == ["process_stall"], rows)
    check("executor: gap_sec в событии", rows[0]["gap_sec"] == 33.0, rows[0])
    warns = [m for m in h.msgs if m.startswith("process_stall:")]
    check("executor: WARNING в лог", len(warns) == 1, h.msgs)
    bot.journal.close()
    print("test_executor_stall OK")


def test_screener_stall():
    jpath = TMP / "screener-stall.jsonl"
    jpath.unlink(missing_ok=True)
    s = ls.MidcapScreener(dry_run=True)
    s.journal = ls.Journal(str(jpath))
    s._last_monitor_tick = None

    check("screener: первый такт не считается паузой",
          s._check_process_stall(100.0) is None)
    check("screener: 20с — не пауза",
          s._check_process_stall(120.0) is None)

    out = io.StringIO()
    with redirect_stdout(out):
        gap = s._check_process_stall(152.0)

    check("screener: gap=32с обнаружен", gap == 32.0, gap)
    rows = [json.loads(line)
            for line in jpath.read_text(encoding="utf-8").splitlines()
            if line]
    check("screener: process_stall в журнале",
          [r["kind"] for r in rows] == ["process_stall"], rows)
    check("screener: gap_sec в событии", rows[0]["gap_sec"] == 32.0, rows[0])
    check("screener: WARNING в лог", "WARNING process_stall" in out.getvalue(),
          out.getvalue())
    s.journal.close()
    print("test_screener_stall OK")


def test_host_boot_info():
    """Uptime устройства считается по CLOCK_BOOTTIME, а не по /proc/uptime.

    Внутри proot /proc/uptime — статический файл контейнера, поэтому опираться
    на него нельзя. Проверяем, что значение живое (растёт).
    """
    info = E._host_boot_info()
    check("boot_id прочитан",
          isinstance(info.get("boot_id"), str) and len(info["boot_id"]) == 36,
          info)
    up1 = info.get("host_uptime_sec")
    check("host_uptime_sec положительный", (up1 or 0) > 0, info)
    time.sleep(0.3)
    up2 = E._host_boot_info().get("host_uptime_sec")
    check("host_uptime_sec растёт", 0.2 <= (up2 - up1) < 5.0, (up1, up2))
    boot_epoch = time.time() - up2
    check("boot_ts в разумном прошлом",
          time.time() - 400 * 86400 < boot_epoch <= time.time(), boot_epoch)
    print("test_host_boot_info OK")


def test_bot_started_event():
    jpath = TMP / "bot-started.jsonl"
    jpath.unlink(missing_ok=True)
    bot = make_bot(mode="live")
    bot.journal = E.CycleJournal(str(jpath))
    before = int(time.time())
    bot._journal_start()
    bot.journal.close()

    rows = [json.loads(line)
            for line in jpath.read_text(encoding="utf-8").splitlines() if line]
    check("bot_started: одно событие", len(rows) == 1, rows)
    rec = rows[0]
    check("bot_started: kind", rec["kind"] == "bot_started", rec)
    check("bot_started: pid", rec["pid"] == os.getpid(), rec)
    check("bot_started: mode", rec["mode"] == "live", rec)
    check("bot_started: boot_id", len(rec.get("boot_id") or "") == 36, rec)
    up = rec.get("host_uptime_sec")
    check("bot_started: uptime", (up or 0) > 0, rec)
    boot_ts = rec.get("boot_ts")
    check("bot_started: boot_ts = старт − uptime",
          boot_ts is not None and abs(before - up - boot_ts) <= 3,
          (before, up, boot_ts))
    check("bot_started: открытых циклов 0", rec.get("open_cycles") == 0, rec)
    print("test_bot_started_event OK")


def test_executor_stall_exit():
    jpath = TMP / "bot-stall-exit.jsonl"
    jpath.unlink(missing_ok=True)
    bot = make_bot(mode="live")
    bot.journal = E.CycleJournal(str(jpath))
    bot.cycles = {"c1": {"closed": False}, "c2": {"closed": True}}

    exits = []
    orig = E._exit_process
    E._exit_process = lambda code: exits.append(code)
    try:
        bot._last_monitor_tick = None
        check("executor: первый такт", bot._check_process_stall(1000.0) is None)
        # 200 с — ещё «задумчивость»: только warning, процесс живёт.
        gap = bot._check_process_stall(1200.0)
        check("executor: 200 с не повод выходить", gap == 200.0 and not exits,
              (gap, exits))
        # 301 с — стойка: process_stall_exit + выход кодом 1.
        gap = bot._check_process_stall(1501.0)
    finally:
        E._exit_process = orig

    check("executor: выход кодом 1", exits == [1], exits)
    check("executor: gap вернулся", gap == 301.0, gap)
    rows = [json.loads(line)
            for line in jpath.read_text(encoding="utf-8").splitlines() if line]
    check("executor: события журнала",
          [r["kind"] for r in rows]
          == ["process_stall", "process_stall", "process_stall_exit"], rows)
    check("executor: gap_sec в process_stall_exit",
          rows[2]["gap_sec"] == 301.0, rows[2])
    check("executor: порог в событии",
          rows[2]["threshold_sec"] == E.PROCESS_STALL_EXIT_SEC, rows[2])
    check("executor: открытых циклов 1", rows[2]["open_cycles"] == 1, rows[2])
    bot.journal.close()
    print("test_executor_stall_exit OK")


def test_screener_stall_exit():
    jpath = TMP / "screener-stall-exit.jsonl"
    jpath.unlink(missing_ok=True)
    s = ls.MidcapScreener(dry_run=True)
    s.journal = ls.Journal(str(jpath))
    s._last_monitor_tick = None
    s._exit_code = 0
    s._fatal_reason = None
    s._stop.clear()

    out = io.StringIO()
    with redirect_stdout(out):
        s._check_process_stall(1000.0)
        gap = s._check_process_stall(1000.0 + ls.PROCESS_STALL_EXIT_SEC + 1)

    check("screener: gap 301 с", gap == 301.0, gap)
    check("screener: код выхода 1", s._exit_code == 1, s._exit_code)
    check("screener: причина выхода",
          s._fatal_reason == "process_stall_exit", s._fatal_reason)
    check("screener: цикл остановлен", s._stop.is_set())
    rows = [json.loads(line)
            for line in jpath.read_text(encoding="utf-8").splitlines() if line]
    check("screener: события журнала",
          [r["kind"] for r in rows] == ["process_stall", "process_stall_exit"],
          rows)
    check("screener: CRITICAL в лог",
          "CRITICAL process_stall" in out.getvalue(), out.getvalue())
    s.journal.close()
    print("test_screener_stall_exit OK")


def test_rest_timeout():
    client = E.BybitClient(E.BybitConfig(api_key="k", api_secret="s"))
    calls = []

    class Resp:
        status_code = 200
        text = "{}"

        def json(self):
            return {"retCode": 0, "result": {"time": "0"}}

    def fake_get(url, params=None, timeout=None, headers=None):
        calls.append(timeout)
        return Resp()

    def fake_post(url, data=None, timeout=None, headers=None):
        calls.append(timeout)
        return Resp()

    orig_get, orig_post = E.requests.get, E.requests.post
    E.requests.get, E.requests.post = fake_get, fake_post
    try:
        client._get("/v5/p")
        client._get("/v5/p", signed=True)
        client._post("/v5/p", {})
        client.server_time()
    finally:
        E.requests.get, E.requests.post = orig_get, orig_post

    check("REST: 4 запроса", len(calls) == 4, calls)
    check("REST: timeout=(3,7) у connect/read",
          all(t == (3, 7) for t in calls), calls)
    print("test_rest_timeout OK")


if __name__ == "__main__":
    test_executor_stall()
    test_screener_stall()
    test_host_boot_info()
    test_bot_started_event()
    test_executor_stall_exit()
    test_screener_stall_exit()
    test_rest_timeout()
    print("PROCESS_STALL OK")
