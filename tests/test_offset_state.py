"""Тест хранения offset в состоянии бота (Шаг 4).

Проверяет:
  - При первом запуске (нет файла состояния) чтение начинается с конца файла
  - При ротации/усечении файла (size < offset) чтение начинается с 0
  - Offset сохраняется в bot-state.json и восстанавливается при рестарте

Запуск:  python3 tests/test_offset_state.py   (код 0 = ок)
"""
import json
import os
import sys
import tempfile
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


def write_journal_lines(path, lines):
    """Записывает строки в JSONL файл."""
    with open(path, "w", encoding="utf-8") as f:
        for line in lines:
            f.write(line + "\n")


def read_offset(state_path):
    """Читает offset из файла состояния."""
    if not os.path.exists(state_path):
        return None
    with open(state_path, encoding="utf-8") as f:
        st = json.load(f)
    return st.get("offset")


def test_first_run_starts_from_end():
    """При первом запуске (нет bot-state.json) чтение начинается с конца файла."""
    tmpdir = tempfile.mkdtemp()
    try:
        journal_path = os.path.join(tmpdir, "screener-events.jsonl")
        state_path = os.path.join(tmpdir, "bot-state.json")

        # Пишем 5 сигналов в журнал
        lines = [
            json.dumps({"kind": "signal_sent", "signal": {
                "signal_id": f"SYM{i}:1:{int(time.time()*1000)+i}",
                "symbol": f"SYM{i}", "side": "Buy", "price": 1.0,
                "ts": int(time.time()*1000)+i, "volume_ratio": 2.0,
                "diagnostics": {"natr": 1.0, "adx": 30, "di_spread": 40}}})
            for i in range(5)
        ]
        write_journal_lines(journal_path, lines)

        # Создаем бота без существующего state файла
        p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                        stop_pct=2.5, sl_atr_mult=0.0,
                        step_atr_mult=0.0, step_min_pct=0.0,
                        step_max_pct=0.0, fee_rate=0.00055,
                        tp_pct=1.2, max_hold_minutes=90)
        bot = make_bot(client=None, p=p, state_path=state_path,
                       screener_path=journal_path)

        # Вызываем _poll_signals, чтобы инициализировать offset в конец файла
        bot._poll_signals()

        # Проверяем, что offset установлен в конец файла
        expected_offset = os.path.getsize(journal_path)
        actual_offset = bot.offset
        check("первый запуск: offset = конец файла",
              actual_offset == expected_offset,
              f"got {actual_offset}, expected {expected_offset}")

        # Проверяем, что _poll_signals не обрабатывает старые сигналы
        processed_count = len(bot.processed)
        check("первый запуск: не обработано старых сигналов",
              processed_count == 0, f"got {processed_count}")

        # Сохраняем состояние и проверяем, что offset записан
        bot._save_state()
        saved_offset = read_offset(state_path)
        check("сохранение: offset в state-файле",
              saved_offset == expected_offset,
              f"got {saved_offset}, expected {expected_offset}")
    finally:
        import shutil
        shutil.rmtree(tmpdir)


def test_state_restores_offset():
    """При рестарте offset восстанавливается из файла состояния."""
    tmpdir = tempfile.mkdtemp()
    try:
        journal_path = os.path.join(tmpdir, "screener-events.jsonl")
        state_path = os.path.join(tmpdir, "bot-state.json")

        # Пишем 10 сигналов, вычисляя размер после 3-й строки
        all_lines = []
        for i in range(10):
            line = json.dumps({"kind": "signal_sent", "signal": {
                "signal_id": f"SYM{i}:1:{int(time.time()*1000)+i}",
                "symbol": f"SYM{i}", "side": "Buy", "price": 1.0,
                "ts": int(time.time()*1000)+i, "volume_ratio": 2.0,
                "diagnostics": {"natr": 1.0, "adx": 30, "di_spread": 40}}})
            all_lines.append(line)
        write_journal_lines(journal_path, all_lines)
        full_size = os.path.getsize(journal_path)

        # Вычисляем offset после первых 3-х строк
        offset_after_3 = sum(len(line) + 1 for line in all_lines[:3])  # +1 для \n

        p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                        stop_pct=2.5, sl_atr_mult=0.0,
                        step_atr_mult=0.0, step_min_pct=0.0,
                        step_max_pct=0.0, fee_rate=0.00055,
                        tp_pct=1.2, max_hold_minutes=90)
        bot = make_bot(client=None, p=p, state_path=state_path,
                       screener_path=journal_path)

        # Искусственно устанавливаем offset как после 3-х сигналов
        bot.offset = offset_after_3

        # Сохраняем состояние
        bot._save_state()

        # Создаем новый бота с тем же state файлом (имитация рестарта)
        bot2 = make_bot(client=None, p=p, state_path=state_path,
                        screener_path=journal_path)

        check("рестарт: offset восстановлен из файла",
              bot2.offset == offset_after_3,
              f"got {bot2.offset}, expected {offset_after_3}")

        # Новые сигналы, добавленные после рестарта, должны быть обработаны
        with open(journal_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"kind": "signal_sent", "signal": {
                "signal_id": "NEW:1:999999",
                "symbol": "NEW", "side": "Sell", "price": 2.0,
                "ts": int(time.time()*1000), "volume_ratio": 2.0,
                "diagnostics": {"natr": 1.0, "adx": 30, "di_spread": 40}}}) + "\n")

        bot2._poll_signals()
        check("рестарт: новые сигналы после рестарта обработаны",
              "NEW:1:999999" in bot2.processed,
          f"processed={bot2.processed}")
    finally:
        import shutil
        shutil.rmtree(tmpdir)


def test_file_truncation_resets_offset():
    """При усечении файла (size < offset) чтение начинается с 0."""
    tmpdir = tempfile.mkdtemp()
    try:
        journal_path = os.path.join(tmpdir, "screener-events.jsonl")
        state_path = os.path.join(tmpdir, "bot-state.json")

        # Пишем 5 сигналов
        lines = [
            json.dumps({"kind": "signal_sent", "signal": {
                "signal_id": f"SYM{i}:1:{int(time.time()*1000)+i}",
                "symbol": f"SYM{i}", "side": "Buy", "price": 1.0,
                "ts": int(time.time()*1000)+i, "volume_ratio": 2.0,
                "diagnostics": {"natr": 1.0, "adx": 30, "di_spread": 40}}})
            for i in range(5)
        ]
        write_journal_lines(journal_path, lines)
        full_size = os.path.getsize(journal_path)

        p = E.DcaParams(entry_usdt=20.0, max_docups=1, multiplier=2.0,
                        stop_pct=2.5, sl_atr_mult=0.0,
                        step_atr_mult=0.0, step_min_pct=0.0,
                        step_max_pct=0.0, fee_rate=0.00055,
                        tp_pct=1.2, max_hold_minutes=90)
        bot = make_bot(client=None, p=p, state_path=state_path,
                       screener_path=journal_path)

        # Устанавливаем offset больше текущего размера файла (имитация усечения)
        bot.offset = full_size + 1000
        bot._offset_seeded = True  # имитируем загрузку из файла состояния

        # Вызываем _poll_signals - offset должен сброситься в 0 из-за усечения,
        # а затем прочитать все доступные строки и установиться в конец файла
        bot._poll_signals()
        check("усечение файла: offset сбросился в 0, затем прочитал весь файл",
              bot.offset == full_size, f"got {bot.offset}, expected {full_size}")
    finally:
        import shutil
        shutil.rmtree(tmpdir)


def main() -> int:
    global FAILS
    test_first_run_starts_from_end()
    test_state_restores_offset()
    test_file_truncation_resets_offset()
    if FAILS:
        print(f"\nFAILED: {FAILS}")
        return 1
    print("\nALL OFFSET STATE TESTS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())