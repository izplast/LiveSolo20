"""Screener: код выхода при штатном завершении (регресс от bab4f0b).

Симптом, который поймал этот тест: `amain()` — модульная функция, но
возвращала `self._exit_code`, чего в её области видимости нет. Любое штатное
завершение (duration истёк, stale-watchdog, WS-реконнект исчерпан) давало
`NameError: name 'self' is not defined`, traceback в лог и код выхода 1 вместо
задуманного. runsv видит код 1 и перезапускает процесс.

Регресс: в логе
    NameError: name 'self' is not defined
    File "/root/my-project/live_screener_midcap.py", line 1800, in amain
        return self._exit_code

Запуск:  python3 tests/test_screener_exit_code.py   (код 0 = ок)
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FAILS = []


def check(name, cond, got=None):
    if cond:
        print(f"ok   {name}")
    else:
        print(f"FAIL {name} got={got}")
        FAILS.append(name)


def run_short_dry_run(duration=1):
    """Штатное завершение dry-run без сети: run() -> amain() -> код выхода."""
    tmp = tempfile.mkdtemp(prefix="screener_exit_")
    cwd = os.getcwd()
    os.chdir(tmp)
    try:
        import live_screener_midcap as M

        argv = [
            "--dry-run", "--duration", str(duration), "--interval", "1",
            "--csv", "sig.csv", "--timeline", "tl.csv", "--config", "/dev/null",
            "--rank-start", "1", "--rank-end", "2",
        ]
        return asyncio.run(M.amain(argv))
    finally:
        os.chdir(cwd)


def safe_run():
    try:
        return run_short_dry_run(), None
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"


code, err = safe_run()
check("amain returns int exit code (no NameError)", err is None and isinstance(code, int),
      err or code)
check("clean dry-run shutdown returns 0", code == 0, code)

# Второй прогон: код возврата должен быть повторяемым, а не «случайный 1».
code2, err2 = safe_run()
check("exit code is deterministic", err2 is None and code2 == code, err2 or code2)

print()
if FAILS:
    print(f"FAILED: {len(FAILS)} -> {FAILS}")
    raise SystemExit(1)
print("all screener exit-code checks passed")
