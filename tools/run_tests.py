"""
tools/run_tests.py — единый автораннер проверок проекта.

Одна команда вместо ручного запуска каждого скрипта. Три секции (по умолчанию
все включены, каждая отключается флагом):

  --unit      все автотесты reference/: юнит-, интеграционные и A/B
              (reference/test_*.py), без сети, без pytest; сводка по фазам;
  --config    валидация config/config.yml на совпадение параметров с логикой
              бэктеста/бота: секция dca → DcaParams (build_params), секция
              screener → Config скринера (load_screener_cfg), согласованность
              leverage и границ NATR;
  --journal   разбор журналов Testnet (logs/bot-events.jsonl,
              logs/screener-events.jsonl и опционально logs/app.log):
              сводка reference/report.py, вердикты SC-001..SC-005, отчёт об
              ошибках (битые строки) и простоях (слепые интервалы);
  --journal-sim  прогон синтетических сценариев журналов (reference/
               journal_sim.py): stable/violations/downtime/short — сводка
               report.py по детерминированной генерации (seed) и сверка
               вердиктов SC с ожидаемыми для каждого сценария.

Каждый прогон дописывается в logs/test_runs.jsonl (история: дата, версия —
git-hash, ok/fail по секциям); сводку истории показывает --history-summary.

Запуск:

    python3 tools/run_tests.py                          # всё
    python3 tools/run_tests.py --unit                   # только тесты
    python3 tools/run_tests.py --config                 # только config
    python3 tools/run_tests.py --journal                # только журналы
    python3 tools/run_tests.py --journal-sim            # только симуляция журналов
    python3 tools/run_tests.py --json                   # машиночитаемый вывод
    python3 tools/run_tests.py --ref-dir specs/001-bybit-dca-testnet/reference
    python3 tools/run_tests.py --config-path config/config.yml
    python3 tools/run_tests.py --journal logs/bot-events.jsonl logs/screener-events.jsonl
    python3 tools/run_tests.py --app-log logs/app.log
    python3 tools/run_tests.py --history-summary

Код выхода: 0 — все включённые секции прошли (или «нет данных»), 1 — есть
провалы или ошибки исполнения.

Зависимостей нет: только стандартная библиотека. Модули reference-каталога
(ab_common, report) импортируются через importlib по пути, как в test_*.py,
и подменяют внешние зависимости заглушками (см. reference/backtest.py).
"""

from __future__ import annotations

import argparse
import glob
import importlib.util
import json
import os
import re
import subprocess
import sys
from typing import Any, Sequence

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_SCRIPT_DIR)
DEFAULT_REF_DIR = os.path.join(_REPO_ROOT, "specs", "001-bybit-dca-testnet",
                               "reference")
DEFAULT_CONFIG = os.path.join(_REPO_ROOT, "config", "config.yml")
DEFAULT_JOURNALS = [
    os.path.join(_REPO_ROOT, "logs", "bot-events.jsonl"),
    os.path.join(_REPO_ROOT, "logs", "screener-events.jsonl"),
]
DEFAULT_APP_LOG = os.path.join(_REPO_ROOT, "logs", "app.log")

# Критерии приёмки, проверяемые по журналам (остальные SC-* требуют ручной
# проверки или истории счёта и в автораннере только перечисляются).
SC_JOURNAL_CODES = ("SC-001", "SC-002", "SC-003", "SC-004", "SC-005")

# Сценарии синтетических журналов для секции journal-sim.
JOURNAL_SIM_SCENARIOS = ("stable", "violations", "downtime", "short")

# Фазы для сводки: тест → категория по имени файла.
def _phase(name: str) -> str:
    low = name.lower()
    if "ab" in low:
        return "A/B"
    if any(k in low for k in ("pipeline", "integration", "run_sim", "dca_integration")):
        return "интеграционные"
    return "юнит"


# ---------------------------------------------------------------------------
# Загрузка reference-модулей
# ---------------------------------------------------------------------------

def load_reference(name: str):
    """Загружает модуль reference-каталога по имени (без установки в sys.path)."""
    path = os.path.join(_REF_DIR, f"{name}.py")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader, f"{name}.py не найден в reference-каталоге"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_REF_DIR = DEFAULT_REF_DIR


# ---------------------------------------------------------------------------
# Секция unit: прогон reference/test_*.py
# ---------------------------------------------------------------------------

def discover_tests(ref_dir: str) -> list[str]:
    """Список автотестов reference/ в алфавитном порядке."""
    return sorted(glob.glob(os.path.join(ref_dir, "test_*.py")))


def discover_project_tests() -> list[str]:
    """Список автотестов проекта (tests/test_*.py) в алфавитном порядке."""
    tests_dir = os.path.join(_REPO_ROOT, "tests")
    if not os.path.isdir(tests_dir):
        return []
    return sorted(glob.glob(os.path.join(tests_dir, "test_*.py")))


def run_test_file(path: str, timeout: int = 600) -> dict[str, Any]:
    """Запускает один автотест subprocess-ом, возвращает результат."""
    try:
        proc = subprocess.run(
            [sys.executable, path],
            capture_output=True, text=True, timeout=timeout,
        )
        return {"name": os.path.basename(path), "path": path,
                "rc": proc.returncode, "output": proc.stdout + proc.stderr}
    except subprocess.TimeoutExpired:
        return {"name": os.path.basename(path), "path": path,
                "rc": -1, "output": f"TIMEOUT (> {timeout} c)"}


def parse_test_totals(output: str) -> tuple[int | None, int | None]:
    """Итог теста из вывода: 'итог: N ok, M fail' → (N, M)."""
    m = re.search(r"итог:\s*(\d+)\s+ok,\s*(\d+)\s+fail", output, re.IGNORECASE)
    if not m:
        return None, None
    return int(m.group(1)), int(m.group(2))


def unit_section(ref_dir: str, timeout: int = 600) -> list[dict[str, Any]]:
    """Прогоняет все reference/test_*.py и tests/test_*.py и возвращает результаты."""
    results = []
    for path in discover_tests(ref_dir):
        res = run_test_file(path, timeout)
        ok, fail = parse_test_totals(res["output"])
        res["ok"], res["fail"] = ok, fail
        res["passed"] = res["rc"] == 0
        results.append(res)
    # Также прогоняем тесты проекта (tests/test_*.py) — фаза «юнит».
    for path in discover_project_tests():
        res = run_test_file(path, timeout)
        ok, fail = parse_test_totals(res["output"])
        res["ok"], res["fail"] = ok, fail
        res["passed"] = res["rc"] == 0
        results.append(res)
    return results


def unit_summary(results: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Сводка по прогону: счётчики по фазам, всего ok/fail, провалы."""
    phases: dict[str, dict[str, int]] = {}
    total_ok = total_fail = 0
    failed: list[str] = []
    for r in results:
        phase = _phase(r["name"])
        ph = phases.setdefault(phase, {"files": 0, "ok": 0, "fail": 0})
        ph["files"] += 1
        if r.get("ok") is not None:
            ph["ok"] += r["ok"]
            ph["fail"] += r["fail"]
            total_ok += r["ok"]
            total_fail += r["fail"]
        if r.get("rc") != 0:
            out = (r.get("output") or "").strip()
            failed.append(f"{r['name']} (rc={r.get('rc')}, "
                          f"{out.splitlines()[-1] if out else ''})")
    return {"по_фазам": phases, "всего_ok": total_ok, "всего_fail": total_fail,
            "провалы": failed}


# ---------------------------------------------------------------------------
# Секция config: валидация config.yml против логики бэктеста/бота
# ---------------------------------------------------------------------------

def validate_config(config_path: str) -> list[dict[str, Any]]:
    """Проверки config.yml: парсинг секций, DcaParams, Config скринера,
    согласованность. Возвращает список {name, ok, detail}.

    Единый источник — bot_config.validate_config (T027): полнота обязательных
    ключей, маппинг секций dca/bot/screener в объекты логики, консистентность
    leverage и NATR. Фолбэки на дефолты допустимы только при отсутствии файла.
    """
    bc = load_reference("bot_config")
    return bc.validate_config(config_path)


# ---------------------------------------------------------------------------
# Секция journal: разбор журналов Testnet и SC-вердикты
# ---------------------------------------------------------------------------

def scan_text_log(path: str) -> dict[str, Any]:
    """Грубая проверка текстового лога: ошибки и упоминания простоев."""
    if not os.path.exists(path):
        return {"file": path, "found": False}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return {"file": path, "found": False}
    text = "\n".join(lines)
    return {
        "file": path, "found": True, "строк": len(lines),
        "error_строк": sum(1 for l in lines if any(
            k in l for k in ("ERROR", "CRITICAL", "Traceback"))),
        "stream_down": text.count("stream_down"),
        "stream_up": text.count("stream_up"),
    }


def journal_section(journal_paths: Sequence[str],
                    app_log: str | None = None) -> dict[str, Any]:
    """Сводка по журналам Testnet: SC-вердикты, ошибки, простои."""
    rp = load_reference("report")
    scanned = scan_text_log(app_log) if app_log else None
    existing = [p for p in journal_paths if os.path.exists(p)]
    if not existing:
        return {"journals": list(journal_paths), "found": False, "error": None,
                "verdicts": [], "broken": 0, "app_log": scanned, "summary": None}
    events, broken = rp.read_events(existing)
    summary = rp.build_summary(events)
    verdicts = [v for v in summary.get("критерии", [])
                if v["код"] in SC_JOURNAL_CODES]
    return {
        "journals": existing, "found": True, "error": summary.get("error"),
        "verdicts": verdicts, "broken": broken,
        "app_log": scanned,
        "summary": summary,
    }


def journal_ok(res: dict[str, Any]) -> bool:
    """Секция journal прошла: журналы найдены, сводка построена, ни один
    проверяемый SC-критерий не «НЕ выполнен»."""
    if not res["found"]:
        return True  # нет журналов — «нет данных», а не провал
    if res["error"]:
        return False
    return all(v["вердикт"] != "НЕ выполнен" for v in res["verdicts"])


# ---------------------------------------------------------------------------
# Секция journal-sim: синтетические сценарии журналов
# ---------------------------------------------------------------------------

def journal_sim_section(scenarios: Sequence[str] = JOURNAL_SIM_SCENARIOS,
                        seed: int = 0) -> dict[str, Any]:
    """Прогон сценариев journal_sim.py и сверка вердиктов SC с ожидаемыми.

    Возвращает {scenario: {ok, details}}; каждый detail — {код, ожидалось,
    получено, ok}. Ошибка загрузки генератора помечается флагом error."""
    js = load_reference("journal_sim")
    results: dict[str, Any] = {}
    for name in scenarios:
        try:
            ok, details = js.check_scenario(name, seed=seed)
            results[name] = {"ok": bool(ok), "details": details}
        except Exception as e:
            results[name] = {"ok": False, "error": str(e)}
    return results


def journal_sim_ok(res: dict[str, Any]) -> bool:
    """Секция journal-sim прошла: каждый сценарий сошёлся с ожидаемым."""
    return all(r.get("ok") for r in res.values())


# ---------------------------------------------------------------------------
# История прогонов: logs/test_runs.jsonl
# ---------------------------------------------------------------------------

def git_version() -> str:
    """Короткий хэш HEAD (для записи в историю); 'unknown', если не git."""
    try:
        proc = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=5,
                              cwd=_REPO_ROOT)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def section_record(results: dict[str, Any]) -> dict[str, Any]:
    """Сводка по каждой запущенной секции для истории: {ok, fail, files}."""
    out: dict[str, Any] = {}
    if "unit" in results:
        u = unit_summary(results["unit"])
        out["unit"] = {"ok": u["всего_ok"], "fail": u["всего_fail"],
                       "files": sum(p["files"] for p in u["по_фазам"].values())}
    if "config" in results:
        checks = results["config"]
        out["config"] = {"ok": sum(c["ok"] for c in checks),
                         "fail": sum(not c["ok"] for c in checks)}
    if "journal" in results:
        j = results["journal"]
        out["journal"] = {"ok": 0 if j["error"] else sum(
            v["вердикт"] != "НЕ выполнен" for v in j["verdicts"]),
            "fail": 0 if not j["found"] else sum(
                v["вердикт"] == "НЕ выполнен" for v in j["verdicts"])}
        if not j["found"]:
            out["journal"] = {"ok": 0, "fail": 0, "нет_данных": True}
    if "journal_sim" in results:
        sim = results["journal_sim"]
        out["journal_sim"] = {"ok": sum(r.get("ok") for r in sim.values()),
                              "fail": sum(not r.get("ok") for r in sim.values()),
                              "files": len(sim)}
    return out


def build_history_record(results: dict[str, Any], rc: int,
                         version: str | None = None) -> dict[str, Any]:
    """Запись одного прогона для logs/test_runs.jsonl.

    Поля: ts (ISO-UTC), version (git-hash по умолчанию), rc, sections
    (ok/fail по каждой запущенной секции), ok_total/fail_total.
    """
    import datetime
    sec = section_record(results)
    total_ok = sum(s.get("ok", 0) for s in sec.values())
    total_fail = sum(s.get("fail", 0) for s in sec.values())
    return {
        "ts": datetime.datetime.now(datetime.timezone.utc)
              .strftime("%Y-%m-%dT%H:%M:%S%z"),
        "version": version or git_version(),
        "rc": rc,
        "sections": sec,
        "ok_total": total_ok,
        "fail_total": total_fail,
    }


def write_history(path: str, record: dict[str, Any]) -> None:
    """Дописывает запись прогона в JSONL-историю (создаёт каталог/файл)."""
    dirname = os.path.dirname(path)
    if dirname:
        os.makedirs(dirname, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def read_history(path: str) -> list[dict[str, Any]]:
    """Читает историю прогонов; битые строки пропускает."""
    records: list[dict[str, Any]] = []
    if not os.path.exists(path):
        return records
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def summarize_history(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Агрегация истории: счётчики, последний прогон, проходимость секций."""
    if not records:
        return {"прогонов": 0, "последний": None}
    ok_total = sum(r.get("ok_total", 0) for r in records)
    fail_total = sum(r.get("fail_total", 0) for r in records)
    failed = [r for r in records if r.get("rc")]
    sections: dict[str, dict[str, int]] = {}
    for r in records:
        for name, s in (r.get("sections") or {}).items():
            sec = sections.setdefault(name, {"прогонов": 0, "ok": 0, "fail": 0})
            sec["прогонов"] += 1
            sec["ok"] += s.get("ok", 0)
            sec["fail"] += s.get("fail", 0)
    last = records[-1]
    return {
        "прогонов": len(records),
        "последний": last,
        "ok_total": ok_total,
        "fail_total": fail_total,
        "прогонов_с_провалом": len(failed),
        "секции": sections,
    }


# ---------------------------------------------------------------------------
# Вывод
# ---------------------------------------------------------------------------

def _mark(ok: bool) -> str:
    return "ok" if ok else "FAIL"


def render_unit(results: Sequence[dict[str, Any]]) -> str:
    s = unit_summary(results)
    lines = ["Юнит / интеграционные / A-B тесты (reference/test_*.py)"]
    for r in results:
        counts = f"{r['ok']} ok, {r['fail']} fail" if r["ok"] is not None else "нет итога"
        lines.append(f"  [{_mark(r['passed'])}] {r['name']:<40} {counts}")
    lines.append("")
    for phase, ph in sorted(s["по_фазам"].items()):
        lines.append(f"  {phase:<18} файлов {ph['files']:>2}, "
                     f"{ph['ok']} ok, {ph['fail']} fail")
    lines.append(f"  Итого: {s['всего_ok']} ok, {s['всего_fail']} fail")
    if s["провалы"]:
        lines.append("  Провалы:")
        for f in s["провалы"]:
            lines.append(f"    {f}")
    return "\n".join(lines)


def render_config(checks: Sequence[dict[str, Any]]) -> str:
    lines = ["Валидация config/config.yml (параметры vs логика бэктеста/бота)"]
    for c in checks:
        tail = f"  [{c['detail']}]" if c["detail"] else ""
        lines.append(f"  [{_mark(c['ok'])}] {c['name']}{tail}")
    return "\n".join(lines)


def render_journal(res: dict[str, Any]) -> str:
    lines = ["Журналы Testnet (SC-001..SC-005)"]
    if not res["found"]:
        lines.append("  журналы не найдены — «нет данных» по прогону")
        for p in res["journals"]:
            lines.append(f"    не найден: {p}")
        if res["app_log"] and res["app_log"]["found"]:
            a = res["app_log"]
            lines.append(f"  app.log: {a['строк']} строк, ошибок {a['error_строк']}, "
                         f"stream_down/up {a['stream_down']}/{a['stream_up']}")
        return "\n".join(lines)
    if res["error"]:
        lines.append(f"  [FAIL] сводка не построена: {res['error']}")
        return "\n".join(lines)
    if res["broken"]:
        lines.append(f"  [FAIL] битых строк в журналах: {res['broken']}")
    for v in res["verdicts"]:
        mark = {"выполнен": "ok", "НЕ выполнен": "FAIL",
                "нет данных": "нет данных"}.get(v["вердикт"], "?")
        lines.append(f"  [{mark}] {v['код']}  {v['порог']}")
        lines.append(f"           измерено: {v['измерено']}")
    d = (res["summary"] or {}).get("недоступность_потока")
    if d:
        lines.append(f"  Простои: интервалов {d['интервалов']} "
                     f"(незакрытых {d['незакрытых']}), суммарно {d['суммарно_мс']} мс "
                     f"= {d['доля_прогона'] * 100:.3f}% прогона")
    if res["app_log"] and res["app_log"]["found"]:
        a = res["app_log"]
        lines.append(f"  app.log: {a['строк']} строк, ошибок {a['error_строк']}, "
                     f"stream_down/up {a['stream_down']}/{a['stream_up']}")
    return "\n".join(lines)


def render_journal_sim(res: dict[str, Any]) -> str:
    lines = ["Симуляция журналов Testnet (journal_sim.py, вердикты SC)"]
    for name, r in sorted(res.items()):
        if "error" in r:
            lines.append(f"  [{_mark(False)}] {name}: {r['error']}")
            continue
        status = "ok" if r["ok"] else "FAIL"
        lines.append(f"  [{status}] {name}")
        for d in r["details"]:
            mark = _mark(d["ok"])
            lines.append(f"       [{mark}] {d['код']}: ожидалось "
                         f"{d['ожидалось']}, получено {d['получено']}")
    return "\n".join(lines)


def render_history(hist: dict[str, Any]) -> str:
    lines = ["История прогонов автораннера (logs/test_runs.jsonl)"]
    if hist["прогонов"] == 0:
        lines.append("  история пуста — прогоны ещё не записывались")
        return "\n".join(lines)
    last = hist["последний"]
    lines.append(f"  Прогонов: {hist['прогонов']} "
                 f"(с провалами: {hist['прогонов_с_провалом']})")
    lines.append(f"  Итого по всем прогонам: {hist['ok_total']} ok, "
                 f"{hist['fail_total']} fail")
    lines.append(f"  Последний: {last.get('ts')} v{last.get('version')} "
                 f"rc={last.get('rc')} ({last.get('ok_total')} ok, "
                 f"{last.get('fail_total')} fail)")
    for name, s in sorted(hist["секции"].items()):
        lines.append(f"  {name:<12} прогонов {s['прогонов']:>2}, "
                     f"{s['ok']} ok, {s['fail']} fail")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def run_sections(args: argparse.Namespace) -> dict[str, Any]:
    global _REF_DIR
    _REF_DIR = args.ref_dir
    out: dict[str, Any] = {}
    if args.unit:
        out["unit"] = unit_section(args.ref_dir, timeout=args.timeout)
    if args.config:
        out["config"] = validate_config(args.config_path)
    if args.journal:
        out["journal"] = journal_section(args.journals, app_log=args.app_log)
    if args.journal_sim:
        out["journal_sim"] = journal_sim_section(seed=args.journal_sim_seed)
    return out


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Единый автораннер проверок проекта")
    ap.add_argument("--unit", action="store_true",
                    help="прогнать все reference/test_*.py")
    ap.add_argument("--config", action="store_true",
                    help="валидировать config.yml против логики бэктеста/бота")
    ap.add_argument("--journal", action="store_true",
                    help="разобрать журналы Testnet, вердикты SC-001..SC-005")
    ap.add_argument("--journal-sim", action="store_true",
                    help="прогнать синтетические сценарии журналов "
                         "(journal_sim.py) и сверить вердикты SC")
    ap.add_argument("--journal-sim-seed", type=int, default=0,
                    help="seed генерации сценариев (по умолчанию 0)")
    ap.add_argument("--history-path", default=None,
                    help=f"JSONL-история прогонов (по умолчанию "
                         f"{os.path.join('logs', 'test_runs.jsonl')})")
    ap.add_argument("--no-history", action="store_true",
                    help="не дописывать итог прогона в историю")
    ap.add_argument("--history-version", default=None,
                    help="версия для записи в историю (по умолчанию git-hash)")
    ap.add_argument("--history-summary", action="store_true",
                    help="показать сводку истории прогонов и выйти")
    ap.add_argument("--ref-dir", default=DEFAULT_REF_DIR,
                    help=f"reference-каталог (по умолчанию {DEFAULT_REF_DIR})")
    ap.add_argument("--config-path", default=DEFAULT_CONFIG,
                    help=f"путь к config.yml (по умолчанию {DEFAULT_CONFIG})")
    ap.add_argument("--journal-files", nargs="+", default=None,
                    help="файлы журналов JSONL (по умолчанию из config)")
    ap.add_argument("--app-log", default=None,
                    help="текстовый лог процесса (например logs/app.log)")
    ap.add_argument("--timeout", type=int, default=600,
                    help="таймаут одного теста, секунд (по умолчанию 600)")
    ap.add_argument("--json", action="store_true", help="машиночитаемый вывод")
    args = ap.parse_args(argv)

    # Если секции не указаны — запускаем автономный набор. Анализ живых
    # журналов (SC-001..SC-005) недетерминирован и включается явно --journal.
    if not (args.unit or args.config or args.journal or args.journal_sim):
        args.unit = args.config = args.journal_sim = True
        args.journal = False

    # Журналы по умолчанию: из config.yml, иначе стандартные пути.
    if args.journal_files is None:
        args.journals = list(DEFAULT_JOURNALS)
        if os.path.exists(args.config_path):
            bc = load_reference("bot_config")
            bot = bc.read_section(args.config_path, "bot")
            sc = bc.read_section(args.config_path, "screener")
            args.journals = []
            for raw in (bot.get("journal_path"), sc.get("journal_path")):
                if isinstance(raw, str):
                    args.journals.append(os.path.join(_REPO_ROOT, raw))
            if not args.journals:
                args.journals = list(DEFAULT_JOURNALS)
    else:
        args.journals = list(args.journal_files)

    # История прогонов.
    if args.history_path is None:
        args.history_path = os.path.join(_REPO_ROOT, "logs", "test_runs.jsonl")
    if args.history_summary:
        hist = summarize_history(read_history(args.history_path))
        print(render_history(hist))
        return 0

    results = run_sections(args)

    if args.json:
        payload: dict[str, Any] = {}
        if "unit" in results:
            payload["unit"] = unit_summary(results["unit"])
        if "config" in results:
            payload["config"] = results["config"]
        if "journal" in results:
            j = results["journal"]
            payload["journal"] = {
                "found": j["found"], "error": j["error"],
                "broken": j["broken"], "verdicts": j["verdicts"],
                "app_log": j["app_log"],
            }
        if "journal_sim" in results:
            payload["journal_sim"] = {
                name: {"ok": r["ok"], "details": r.get("details")}
                for name, r in results["journal_sim"].items()
            }
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        sections = [("unit", render_unit), ("config", render_config),
                    ("journal", render_journal),
                    ("journal_sim", render_journal_sim)]
        for key, render in sections:
            if key in results:
                print(render(results[key]))
                print()

    # Итоговый код выхода.
    failed = False
    if "unit" in results:
        failed |= any(not r["passed"] for r in results["unit"])
    if "config" in results:
        failed |= any(not c["ok"] for c in results["config"])
    if "journal" in results:
        failed |= not journal_ok(results["journal"])
    if "journal_sim" in results:
        failed |= not journal_sim_ok(results["journal_sim"])

    if not args.no_history:
        record = build_history_record(results, 1 if failed else 0,
                                      version=args.history_version)
        try:
            write_history(args.history_path, record)
        except OSError as e:
            sys.stderr.write(f"[run_tests] предупреждение: история не записана "
                             f"({e})\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())