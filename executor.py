"""
executor.py — исполнительный модуль DCA-бота на Bybit Testnet.

Вычитывает новые сигналы из журнала скринера (`logs/screener-events.jsonl`,
ключ `screener.journal_path` в config/config.yml), дедуплицирует их по
`signal_id`, проверяет лимиты (максимум одновременных циклов, суммарный
номинал лестницы, биржевые шаги инструмента) и выставляет реальные DCA-ордера
на Bybit Testnet, а затем сопровождает открытые циклы: докупки по лестнице
Мартингейла, поуровневый тейк-профит, аварийный стоп и выход по времени.

Логика ордеров берётся из reference-слоя (specs/001-bybit-dca-testnet/reference):
  * bot.py        — режимы ENTRY/ADJUST/CLOSE, tp_price, take_profit_pct_at,
                     set_leverage_once;
  * pricing.py    — квантование цены/размера к шагам инструмента (FR-017);
  * backtest.py   — DcaParams, effective_step_pct/effective_stop_pct (адаптив
                     от NATR), planned_ladder_notional;
  * bot_config.py — маппинг config/config.yml в DcaParams/BotParams;
  * resilience.py — ретраи с экспоненциальной задержкой + circuit breaker;
  * cycle_journal.py — журнал циклов (logs/bot-events.jsonl);
  * reconcile.py  — сверка локального стейта с биржей на старте (T029).

Сетевой слой — собственный тонкий клиент Bybit v5 (REST, только stdlib +
requests), без ccxt. В live-режиме ордера идут на Testnet (demo-контур);
в paper-режиме исполнение симулируется по публичным котировкам Mainnet
(реальное движение рынка), ордера на биржу не уходят.

Два режима:
  * paper (по умолчанию) — проверка конвейера «журнал → решение → журнал»,
    ордера не выставляются; нужен только публичный API;
  * --live — реальные ордера на Bybit Testnet (нужны API-ключи).

Запуск:
    python3 executor.py --check-config                 # валидация config.yml
    python3 executor.py --self-test                    # самопроверка чистой логики
    python3 executor.py --once                         # один такт (paper)
    python3 executor.py                                # непрерывный цикл (paper)
    python3 executor.py --live --once                  # одна итерация, реальные ордера
    python3 executor.py --live                         # реальные ордера Testnet

Пошаговая инструкция по запуску — в конце этого docstring и в README.md.

---
Пошаговый запуск:

1. Установить зависимости:      pip install requests
   (websockets/pyyaml нужны скринеру, не боту; бот использует только requests.)

2. Настроить config/config.yml:
   - секция dca/bot/screener — уже заполнены (параметры v3);
   - добавить секцию bybit с ключами Testnet:
         bybit:
           testnet: true
           api_key: ""            # либо переменная окружения BYBIT_API_KEY
           api_secret: ""         # либо переменная окружения BYBIT_API_SECRET
           recv_window_ms: 5000
     Ключи берутся с https://testnet.bybit.com → API → Create New Key
     (разрешения: Spot/Contract trade — Read-Write).

3. Проверить конфиг и чистую логику:
         python3 executor.py --check-config
         python3 executor.py --self-test

4. Скринер должен работать и писать signal_sent/signal_dry_run в
   logs/screener-events.jsonl (ключ screener.journal_path). Бот догоняет
   журнал с конца (offset хранится в logs/bot-state.json) и пропускает
   сигналы, у которых с закрытия M1-свечи прошло больше порога из
   bot.max_signal_age_per_source (midcap 90 с, dmi5 300 с; fallback —
   bot.max_signal_age_sec или --max-signal-age).

5. Paper-прогон без ордеров (проверка конвейера):
         python3 executor.py --once
         python3 executor.py                 # непрерывный режим, Ctrl+C — остановка

6. Боевой прогон на Testnet (реальные ордера):
         python3 executor.py --live           # непрерывный режим
   В терминале, для фоновой работы:
         nohup python3 executor.py --live >> logs/executor.out 2>&1 &

7. Смотреть события: logs/bot-events.jsonl (cycle_opened / cycle_closed /
   order_filled / signal_rejected), логи — logs/bot.log.
   Сводка по прогону: python3 tools/report.py logs/screener-events.jsonl logs/bot-events.jsonl

Примечания:
  * Бот торгует ТОЛЬКО на Testnet (api-testnet.bybit.com). Для mainnet нужно
    выставить bybit.testnet: false — не делайте этого без причины.
  * Стейт (обработанные сигналы, открытые циклы, offset) хранится в
    logs/bot-state.json; при первом запуске после перерыва сверяет стейт с
    биржей и закрывает циклы, которых нет на бирже (exchange_take_profit).
  * При старте проверяется расхождение часов с Testnet (FR-032); при
    превышении bot.max_clock_skew_ms старт запрещается (обход — --force).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import math
import os
import random
import re
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, TYPE_CHECKING

import requests

# Sprint 3: tenacity для ретраев Bybit API (нормальное логирование через before_sleep)
try:
    import tenacity  # type: ignore
    from tenacity import (  # type: ignore
        before_sleep_log,
        retry,
        retry_if_exception,
        stop_after_attempt,
        wait_exponential_jitter,
    )

    HAS_TENACITY = True
except ImportError:  # pragma: no cover
    HAS_TENACITY = False
    tenacity = None  # type: ignore

    def retry(*a, **kw):  # type: ignore
        def deco(fn):
            return fn

        return deco

    def retry_if_exception(*a, **kw):  # type: ignore
        return None

    def stop_after_attempt(*a, **kw):  # type: ignore
        return None

    def wait_exponential_jitter(*a, **kw):  # type: ignore
        return None

    def before_sleep_log(*a, **kw):  # type: ignore
        return None

# ── reference-слой ───────────────────────────────────────────────────────────

_REF = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    "specs", "001-bybit-dca-testnet", "reference")
if _REF not in sys.path:
    sys.path.insert(0, _REF)

_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tools import tradability  # noqa: E402

# Отказы биржи, которые означают «символ больше не торгуется для нас».
_TRADABILITY_RETCODES = {
    "30228": "delisting",           # No new positions during delisting
    "110126": "agreement_required",  # You must sign the required agreement
}

# retCode берём только из привязки к ключу: «Bybit retCode 110126: ...»,
# {'retCode': 30228, ...}, "retcode=110126". Поиск голой подстроки нельзя —
# цифры из orderId/qty/цены дали бы ложную блокировку символа на 7 дней.
_TRADABILITY_RETCODE_RE = re.compile(r"""retcode["']?\s*[:=]?\s*["']?(\d+)""",
                                     re.IGNORECASE)

# Возраст сигнала считаем от закрытия свечи: sig.ts — время её ОТКРЫТИЯ,
# сигнал пишется на закрытии, т.е. через 60 с для M1. Поэтому фактический
# порог «от открытия» = max_signal_age + SIGNAL_BAR_AGE_MS.
SIGNAL_BAR_AGE_MS = 60_000

# Источник сигнала: поле signal["source"] (dmi5 и midcap пишут его явно) либо,
# для старых записей, тег в signal_id "SYM:<tag>:<ts>". ВАЖНО: у прод-скринера
# тег — это tf_fast ("1" = M1), а не имя источника; у dmi-скринера в теге
# лежит "dmi5". Поэтому тег используем только как легаси-фолбэк.
_SOURCE_ALIASES = {
    # TODO: удалить алиас "1"→midcap, когда в журнале не останется
    # midcap-строк без поля source (сейчас старые записи идут без него).
    "1": "midcap",              # легаси: тег tf_fast в signal_id
    "local_screener": "midcap",  # легаси: source из reference/screener.py
}
# Лимиты циклов на источник по умолчанию: 1 midcap + 2 dmi5 = потолок 3.
DEFAULT_MAX_CYCLES_PER_SOURCE = {"midcap": 1, "dmi5": 2}
# Источники, которые бот умеет различать, даже если лимит для них не задан.
_KNOWN_SOURCES = frozenset(DEFAULT_MAX_CYCLES_PER_SOURCE)
# Порог возраста сигнала по источникам (секунд от закрытия свечи).
# dmi5 тикает 2–4 мин по 451 символу, поэтому 90 с отсекало бы почти всё.
DEFAULT_SIGNAL_MAX_AGE_PER_SOURCE = {"midcap": 90, "dmi5": 300}



def signal_source_raw(sig: dict) -> str:
    """Сырое значение источника: поле source, иначе тег signal_id, иначе ""."""
    src = str(sig.get("source") or "").strip()
    if not src:
        parts = str(sig.get("signal_id") or "").split(":")
        src = parts[1].strip() if len(parts) >= 3 else ""
    return src


def signal_source(sig: dict) -> str:
    """Нормализованный источник сигнала ("midcap"/"dmi5"/"unknown")."""
    src = signal_source_raw(sig)
    return _SOURCE_ALIASES.get(src, src) if src else "unknown"


def denylist_if_untradable(symbol: str, exc: BaseException | str) -> str | None:
    """Записать символ в data/untradable.json, если биржа отказала по 30228/110126.

    Метаданные instruments-info такие ограничения не показывают (у делистингуемой
    монеты status=Trading), поэтому единственный источник — отказ на ордере.
    Возвращает причину, если записали.
    """
    if not symbol:
        return None
    for code in _TRADABILITY_RETCODE_RE.findall(str(exc)):
        reason = _TRADABILITY_RETCODES.get(code)
        if reason is None:
            continue
        tradability.add(symbol, reason, retcode=code)
        _logger.warning("tradability: %s помечен как %s (retCode %s) — "
                        "скринер перестанет по нему сигналить", symbol, reason, code)
        return reason
    return None

# Логирование настраиваем только при запуске как скрипта (см. __main__):
# импорт executor из тестов/утилит не должен дописывать живой logs/bot.log.
# Внутри процесса setup идёт до торговли, поэтому обработчики успевают встать
# раньше первой сделки; в тестах сообщения уходят в root/stderr.
_logger = logging.getLogger("executor")


def _setup_logging() -> None:
    if _logger.handlers:
        return
    os.makedirs("logs", exist_ok=True)
    _logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        fh = logging.FileHandler("logs/bot.log", encoding="utf-8")
        fh.setFormatter(fmt)
        _logger.addHandler(fh)
    except OSError:
        pass
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    _logger.addHandler(sh)
    _logger.propagate = False


from pricing import quantize_price, quantize_qty  # noqa: E402
import bot as rbot  # noqa: E402
import bot_config  # noqa: E402
from resilience import (  # noqa: E402
    CircuitBreaker, ExponentialBackoff, ResilientCaller, ResponseError,
)
from cycle_journal import CycleJournal  # noqa: E402
import reconcile as rcon  # noqa: E402

backtest = bot_config.backtest
if TYPE_CHECKING:  # для mypy: класс, а не динамический алиас
    from backtest import DcaParams
else:
    DcaParams = backtest.DcaParams
effective_step_pct = backtest.effective_step_pct
effective_stop_pct = backtest.effective_stop_pct
planned_ladder_notional = backtest.planned_ladder_notional

logger = _logger

# Порог паузы между тактами монитора: больше — процесс был заморожен
# (Android wake-lock/doze), пишем process_stall для последующего разбора.
PROCESS_STALL_GAP_SEC = 30.0
# Пауза больше этого порога означает, что процесс не «задумался», а стоит:
# живой бот так не тормозит (наблюдаемый максимум за 7 дней — 199 с, это
# голодание proot по CPU). Тогда выходим кодом 1, и runsv поднимает чистый
# процесс: старт восстанавливает циклы с биржи (`_startup_reconcile`), а
# стоп/TP к этому моменту уже стоят на бирже. Так зависший процесс не
# притворяется живым сутками, оставаясь без сопровождения.
PROCESS_STALL_EXIT_SEC = 300.0

# Сколько живёт кэш тикерной цены символа. Кэш нужен, чтобы не дёргать тикер
# дважды на один сигнал (_handle_signal + _open_cycle), но «навсегда» он врал:
# цена запоминалась при первом упоминании символа и больше не обновлялась.
# Тогда размер входа считался от протухшей цены (наблюдалось до 2.3x номинала:
# MMT входил на 46 USDT вместо 20), а проверка расхождения цен сравнивала
# свежую цену скринера с этим же кэшем. 10 с — сигналы приходят не чаще
# одного в минуту, так что лишних запросов не будет, а цена всегда свежая.
PRICE_CACHE_TTL_SEC = 10.0

# Выход процесса — отдельной ссылкой, чтобы тесты могли его подменить и не
# убивать прогон тестов.
_exit_process = os._exit

# ── вспомогательное ──────────────────────────────────────────────────────────


def _host_boot_info() -> dict[str, Any]:
    """Идентификатор загрузки устройства и секунды, прошедшие с неё.

    Uptime берём из `CLOCK_BOOTTIME` (системный вызов, а не файл): он считает
    и время сна и совпадает с `SystemClock.elapsedRealtime` в Android. Внутри
    proot-distro `/proc/uptime` — статический файл контейнера, сгенерированный
    один раз (всегда показывает одно и то же «up N min»), поэтому опираться на
    него нельзя; он остался только запасным путём для не-Linux.

    `boot_id` из `/proc/sys/kernel/random/boot_id` отличает перезагрузку
    устройства от рестарта процесса: после ребута он меняется, после рестарта
    (runsv) — нет.

    22.11: именно так и выяснилось, что «простой бота» был выключением
    телефона (загрузка 11:20:55, сервисы поднялись 11:27:30), а не падением
    процесса.
    """
    info: dict[str, Any] = {}
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as f:
            info["boot_id"] = f.read().strip()[:36] or None
    except OSError:
        pass
    up: float | None = None
    try:
        up = time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        try:
            with open("/proc/uptime", encoding="utf-8") as f:
                up = float(f.read().split()[0])
        except (OSError, ValueError, IndexError):
            up = None
    if up is not None:
        info["host_uptime_sec"] = round(up, 1)
    return info


def _f(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _diag_float(sig: dict, key: str) -> float | None:
    d = sig.get("diagnostics") or {}
    v = d.get(key)
    return _f(v) if v is not None else None


def _link(sig_id: str, suffix: str = "") -> str:
    """orderLinkId из signal_id: допустимы только [0-9A-Za-z_-], лимит 36."""
    base = re.sub(r"[^0-9A-Za-z_-]", "_", str(sig_id))
    return (base + suffix)[:36]


class BybitOrderError(Exception):
    """Ордер не исполнился (rejected/expired/нулевой филл)."""


# ── конфиг Bybit ─────────────────────────────────────────────────────────────


@dataclass
class BybitConfig:
    api_key: str = ""
    api_secret: str = ""
    testnet: bool = True
    demo: bool = False
    recv_window_ms: int = 10000

    @property
    def base_url(self) -> str:
        if self.demo:
            return "https://api-demo.bybit.com"
        return ("https://api-testnet.bybit.com" if self.testnet
                else "https://api.bybit.com")

    @property
    def venue_label(self) -> str:
        if self.demo:
            return "bybit_demo"
        return "bybit_testnet" if self.testnet else "bybit_mainnet"

    @classmethod
    def from_dict(cls, d: dict, env: dict | None = None) -> "BybitConfig":
        env = env if env is not None else {}
        demo = str(env.get("BYBIT_DEMO", d.get("demo", "false"))).lower() in (
            "1", "true", "yes", "y", "on", "4")
        testnet = str(env.get("BYBIT_TESTNET", d.get("testnet", "true"))).lower() in (
            "1", "true", "yes")
        return cls(
            api_key=str(env.get("BYBIT_API_KEY") or d.get("api_key") or ""),
            api_secret=str(env.get("BYBIT_API_SECRET") or d.get("api_secret") or ""),
            testnet=testnet,
            demo=demo,
            recv_window_ms=int(d.get("recv_window_ms") or 5000),
        )


class BybitApiError(Exception):
    """Ненулевой retCode из ответа Bybit v5."""

    def __init__(self, ret_code: int, message: str = "", retryable: bool = False):
        super().__init__(f"Bybit retCode {ret_code}: {message}".strip())
        self.ret_code = ret_code
        self.retryable = retryable


# Коды, которые стоит ретраить: rate limit / временная недоступность.
_RETRYABLE_CODES = {10002, 10004, 10016, 10024}


def _bybit_retryable(exc: BaseException) -> bool:
    if isinstance(exc, BybitApiError):
        return exc.retryable
    return isinstance(exc, (ConnectionError, TimeoutError, OSError)) or (
        isinstance(exc, ResponseError) and exc.retryable)


def _chain_has(exc: BaseException, pred) -> bool:
    """Есть ли исключение, удовлетворяющее pred, в цепочке причин.

    Монитор оборачивает исходную ошибку в MaxRetriesError, поэтому смотрим и
    `__cause__`, и `__context__`. Подавленный контекст (`raise ... from None`)
    не считаем: он относится к предыдущей ошибке, а не к этой.
    """
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        if pred(cur):
            return True
        seen.add(id(cur))
        if cur.__cause__ is not None:
            cur = cur.__cause__
        elif not cur.__suppress_context__:
            cur = cur.__context__
        else:
            cur = None
    return False


def _is_clock_skew(exc: BaseException) -> bool:
    """10002 (timestamp вне recv_window) в цепочке причин."""
    return _chain_has(
        exc, lambda e: isinstance(e, BybitApiError) and e.ret_code == 10002)


# Sprint 3: tenacity-обёртка с нормальным логированием (поверх ResilientCaller)
# Если tenacity не установлен — no-op, работает только circuit breaker.
if HAS_TENACITY:

    def _tenacity_retry(fn, *, max_attempts: int = 4):
        dec = retry(
            retry=retry_if_exception(_bybit_retryable),
            stop=stop_after_attempt(max_attempts),
            wait=wait_exponential_jitter(initial=0.4, max=8, jitter=2),
            before_sleep=before_sleep_log(logger, logging.WARNING),
            reraise=True,
        )
        return dec(fn)

else:  # fallback

    def _tenacity_retry(fn, *, max_attempts: int = 4):  # type: ignore
        return fn


# ── клиент Bybit v5 ──────────────────────────────────────────────────────────


class BybitClient:
    """Тонкий REST-клиент Bybit v5 (Testnet). Публичные и подписанные вызовы.

    Подпись запроса (HMAC SHA256): timestamp + api_key + recv_window + query/body.
    Ретраи и предохранитель — через reference/resilience.py (ResilientCaller).
    """

    def __init__(self, cfg: BybitConfig):
        self.cfg = cfg
        self.base = cfg.base_url
        self.time_offset_ms = 0      # серверное время − локальное, мс
        self._last_sync_ms = 0       # когда последний раз синхронизировали
        # ── предохранители раздельно по назначению ────────────────────────
        # Раньше был один общий breaker: сбой мониторинга запирал торговлю,
        # а входы продолжали открываться при мёртвом мониторинге (сироты).
        # Теперь:
        #   trade   — ордера и сверки, ретраи как раньше (4 попытки);
        #   monitor — только чтения сопровождения: 1 попытка и короткий
        #             таймаут, т.к. следующий тик всё равно через 3 с.
        # half_open_limit=4: после cooldown проходит полный тик мониторинга
        # (get_position + open_orders + get_order по ссылкам), а не один вызов.
        self.callers: dict[str, ResilientCaller] = {
            p: ResilientCaller(
                backoff=ExponentialBackoff(base=0.4, factor=2.0,
                                           max_delay=8.0, jitter=0.2),
                breaker=CircuitBreaker(failure_threshold=5, cooldown=20.0,
                                       half_open_limit=4),
                max_attempts=(1 if p == "monitor" else 4),
            )
            for p in ("trade", "monitor")
        }
        self._purpose = "trade"          # текущий контекст вызова
        self._force = False              # аварийный режим: мимо предохранителя
        self._degraded_since: dict[str, float] = {}  # purpose → когда сбой

    # ── контекст вызова: торговля или сопровождение ───────────────────────
    def _resolve_purpose(self, purpose: str | None) -> str:
        return purpose or self._purpose or "trade"

    @contextlib.contextmanager
    def force_calls(self):
        """Аварийный режим: вызовы идут мимо предохранителей.

        Нужен для выхода из позиции: если breaker разомкнут, обычный путь
        получает CircuitOpenError и позиция остаётся голой. Внутри контекста
        ретраи по-прежнему работают для сетевых ошибок, но разомкнутый
        предохранитель не блокирует вызов и не учитывает его сбои.
        """
        prev = self._force
        self._force = True
        try:
            yield
        finally:
            self._force = prev

    def _http_timeout(self, purpose: str | None = None) -> tuple[float, float]:
        """(connect, read). Монитору хватит 2/3 с: ретрай — следующий тик."""
        return (2.0, 3.0) if self._resolve_purpose(purpose) == "monitor" \
            else (3.0, 7.0)

    @contextlib.contextmanager
    def api_purpose(self, purpose: str):
        """Временный контекст вызовов: внутри — свой breaker и таймаут."""
        prev = self._purpose
        self._purpose = purpose
        try:
            yield
        finally:
            self._purpose = prev

    def degraded_secs(self, purpose: str = "monitor") -> float:
        """Сколько секунд подряд контур в деградации (0 — всё в порядке)."""
        since = self._degraded_since.get(purpose)
        return 0.0 if since is None else max(0.0, time.monotonic() - since)

    def monitor_alive(self) -> bool:
        """Пробный вызов контура сопровождения: жив ли он прямо сейчас.

        Нужен, потому что флаг деградации снимается только успешным вызовом
        этого контура. При нуле открытых циклов монитор не делает вызовов, и
        флаг «залипает» на часы: 15.11 после единственного сбоя в 22:04 бот
        восемь часов отклонял входы как api_blind (68 отказов).

        Проба — подписанное чтение (тот же /v5/position/list, что и сверка):
        публичный /v5/market/time мог бы отвечать, пока приватный контур лежит.
        Успешный вызов сам снимает флаг (см. _call_resilient).
        """
        try:
            with self.api_purpose("monitor"):
                self.all_positions()
            return True
        except Exception:  # noqa: BLE001 — проба не должна ронять вход
            return False

    def _sign(self, ts: int, payload: str) -> str:
        msg = f"{ts}{self.cfg.api_key}{self.cfg.recv_window_ms}{payload}"
        return hmac.new(self.cfg.api_secret.encode("utf-8"), msg.encode("utf-8"),
                        hashlib.sha256).hexdigest()

    def sync_time(self) -> int:
        """Синхронизировать локальные часы с сервером Bybit.

        Вызывает /v5/market/time, вычисляет offset = server_time − local_time
        и сохраняет его. Последующие подписанные запросы используют
        local_time + offset в заголовке X-BAPI-TIMESTAMP.
        """
        server_ts = self.server_time()
        local_ts = int(time.time() * 1000)
        self.time_offset_ms = server_ts - local_ts
        self._last_sync_ms = local_ts
        logger.info("время синхронизировано: offset=%d мс",
                    self.time_offset_ms)
        return self.time_offset_ms

    def _headers(self, ts: int, sig: str) -> dict[str, str]:
        return {
            "X-BAPI-API-KEY": self.cfg.api_key,
            "X-BAPI-TIMESTAMP": str(ts),
            "X-BAPI-RECV-WINDOW": str(self.cfg.recv_window_ms),
            "X-BAPI-SIGN": sig,
            "Content-Type": "application/json",
        }

    def _check(self, r: requests.Response) -> dict:
        if not 200 <= r.status_code < 300:
            raise ResponseError(r.status_code, r.text[:200])
        try:
            data = r.json()
        except ValueError:
            raise BybitApiError(0, f"битый ответ: {r.text[:200]}") from None
        rc = data.get("retCode", -1)
        if rc == 0:
            return data.get("result") or {}
        if rc == 10002:
            # Рассинхрон времени (timestamp вне recv_window):
            # пересинхронизируем часы и поднимем исключение для ретрая.
            logger.warning("retCode 10002: рассинхрон времени, "
                           "пересинхронизация с сервером Bybit")
            self.sync_time()
        raise BybitApiError(rc, str(data.get("retMsg", "")),
                            retryable=rc in _RETRYABLE_CODES)

    def _call_resilient(self, fn, *, max_attempts: int | None = None,
                        purpose: str | None = None) -> Any:
        """Единая точка ретраев: tenacity (логирование) + ResilientCaller (breaker)."""
        resolved = self._resolve_purpose(purpose)
        caller = self.callers[resolved]
        force = self._force

        # tenacity снаружи — логирует каждую паузу перед повтором
        def _inner():
            return caller.call(fn, retryable=_bybit_retryable,
                               max_attempts=max_attempts,
                               bypass=force)  # type: ignore

        try:
            if HAS_TENACITY:
                # tenacity ретраит только retryable исключения — остальные сразу всплывают
                dec = retry(
                    retry=retry_if_exception(_bybit_retryable),
                    stop=stop_after_attempt(max_attempts or caller.max_attempts),
                    wait=wait_exponential_jitter(initial=0.4, max=8, jitter=2),
                    before_sleep=before_sleep_log(logger, logging.WARNING),
                    reraise=True,
                )
                result = dec(_inner)()
            else:
                result = _inner()
        except Exception as exc:
            # 10002 = timestamp вне recv_window: `_check` уже пересеял часы,
            # поэтому второй запрос идёт со свежим timestamp и проходит.
            # Нужен именно monitor: у него 1 попытка, и короткий фриз
            # процесса (5-25 с на телефоне) съедал тик целиком — за сутки
            # 24.11 накопилось 148 таких отказов (reconcile_positions +
            # monitor). Для trade поведение не меняется: там 4 попытки.
            if resolved == "monitor" and _is_clock_skew(exc):
                logger.warning("10002 на monitor: повтор после синхронизации "
                               "часов")
                try:
                    result = caller.call(fn, retryable=_bybit_retryable,
                                         max_attempts=1, bypass=force)
                except Exception:
                    if not force:
                        self._mark_degraded(resolved)
                    raise
            else:
                # Помечаем деградацию контура: по ней бот решает, можно ли
                # открывать новые циклы (слепой вход = сироты).
                # Детерминированный отказ бизнес-логики — не деградация:
                # API ответил, контур жив.
                if not force:
                    self._mark_degraded(resolved)
                raise
        if not force:
            self._degraded_since.pop(resolved, None)
        return result

    def _mark_degraded(self, purpose: str) -> None:
        """Отметить деградацию контура (кроме детерминированных отказов).

        Retryable-причина ищется по всей цепочке: исчерпание повторов даёт
        MaxRetriesError, который сам по себе не retryable, хотя внутри лежит
        таймаут или 10002. Раньше флаг в этом случае не ставился, и «слепой
        вход» (blind_block_sec) не срабатывал именно тогда, когда он нужен.
        """
        exc = sys.exc_info()[1]
        if exc is not None and not _chain_has(exc, _bybit_retryable):
            return
        self._degraded_since.setdefault(purpose, time.monotonic())

    def _get(self, path: str, params: dict | None = None,
             signed: bool = False, purpose: str | None = None) -> dict:
        params = dict(params or {})
        timeout = self._http_timeout(purpose)
        if not signed:
            def fn():
                r = requests.get(self.base + path, params=params,
                                 timeout=timeout)
                return self._check(r)
            return self._call_resilient(fn, purpose=purpose)
        qs = urllib.parse.urlencode(sorted(params.items()))

        def fn_signed():
            ts = int(time.time() * 1000) + self.time_offset_ms
            r = requests.get(self.base + path + "?" + qs, timeout=timeout,
                             headers=self._headers(ts, self._sign(ts, qs)))
            return self._check(r)
        return self._call_resilient(fn_signed, purpose=purpose)

    def _post(self, path: str, body: dict,
              purpose: str | None = "trade") -> dict:
        data = json.dumps(body, separators=(",", ":"))
        timeout = self._http_timeout(purpose)

        def fn_post():
            ts = int(time.time() * 1000) + self.time_offset_ms
            r = requests.post(self.base + path, data=data, timeout=timeout,
                              headers=self._headers(ts, self._sign(ts, data)))
            return self._check(r)
        return self._call_resilient(fn_post, purpose=purpose)

    # публичные
    def server_time(self) -> int:
        # поле time лежит в корне ответа, а не в result — читаем сырой JSON.
        timeout = self._http_timeout()

        def fn_time():
            r = requests.get(self.base + "/v5/market/time", timeout=timeout)
            if not 200 <= r.status_code < 300:
                raise ResponseError(r.status_code, r.text[:200])
            return int(r.json().get("time", 0))
        return self._call_resilient(fn_time)

    def instruments(self, symbol: str | None = None) -> list[dict]:
        p = {"category": "linear"}
        if symbol:
            p["symbol"] = symbol
        return self._get("/v5/market/instruments-info", p).get("list", [])

    def ticker(self, symbol: str) -> dict | None:
        lst = self._get("/v5/market/tickers",
                        {"category": "linear", "symbol": symbol}).get("list", [])
        return lst[0] if lst else None

    def orderbook(self, symbol: str, limit: int = 1) -> dict:
        """Лучшие уровни стакана: {"bids": [(px, qty)], "asks": [(px, qty)]}.

        Нужен для maker-выходов и фильтра проскальзывания: решение о том,
        крестить спред маркетом, принимается по фактической глубине top-of-book.
        """
        r = self._get("/v5/market/orderbook",
                      {"category": "linear", "symbol": symbol,
                       "limit": str(max(1, min(200, limit)))})
        book = r or {}

        def levels(key: str) -> list[tuple[float, float]]:
            out = []
            for row in book.get(key) or []:
                try:
                    px, qty = _f(row[0]), _f(row[1])
                except Exception:  # noqa: BLE001 — битый уровень пропускаем
                    continue
                if px > 0 and qty > 0:
                    out.append((px, qty))
            return out

        return {"bids": levels("b"), "asks": levels("a")}

    # приватные
    def set_leverage(self, symbol: str, leverage: float) -> dict:
        return self._post("/v5/position/set-leverage", {
            "category": "linear", "symbol": symbol,
            "buyLeverage": str(leverage), "sellLeverage": str(leverage)})

    def set_trading_stop(self, symbol: str, stop_loss: str | None,
                           trigger: str = "MarkPrice") -> dict:
        """Биржевой stopLoss на всю позицию (страховка от смерти процесса).

        stop_loss — цена строкой; None/'' — снять (stopLoss '0').
        Триггер всегда MarkPrice явно — ботовый hard_sl тоже считается от mark.
        Срабатывает маркетом на бирже; ботовый hard_sl остаётся страховкой
        второго контура (paper, обрыв API, рассинхрон).
        """
        return self._post("/v5/position/trading-stop", {
            "category": "linear", "symbol": symbol,
            "stopLoss": stop_loss if stop_loss else "0",
            "slTriggerBy": trigger,
            "positionIdx": 0,
            "tpslMode": "Full"})  # стоп покрывает весь объём позиции (Full, не Partial)

    def create_order(self, *, symbol: str, side: str, order_type: str, qty: float,
                     price: float | None = None, reduce_only: bool = False,
                     time_in_force: str = "GTC", order_link_id: str = "") -> dict:
        body: dict[str, Any] = {
            "category": "linear", "symbol": symbol, "side": side,
            "orderType": order_type, "qty": str(qty),
            "timeInForce": time_in_force, "reduceOnly": reduce_only,
            "orderLinkId": order_link_id, "positionIdx": 0,
        }
        if price is not None:
            body["price"] = str(price)
        return self._post("/v5/order/create", body)

    def cancel_order(self, symbol: str, order_link_id: str) -> dict:
        return self._post("/v5/order/cancel",
                          {"category": "linear", "symbol": symbol,
                           "orderLinkId": order_link_id})

    def get_order(self, symbol: str, order_link_id: str,
                  order_id: str | None = None) -> dict | None:
        params: dict[str, Any] = {"category": "linear", "symbol": symbol}
        if order_link_id:
            params["orderLinkId"] = order_link_id
        elif order_id:
            params["orderId"] = order_id
        lst = self._get("/v5/order/realtime", params, signed=True).get("list", [])
        if lst:
            return lst[0]
        hist = self._get("/v5/order/history",
                         {**params, "limit": "50"}, signed=True).get("list", [])
        if hist:
            return hist[0]
        return self._order_from_executions(symbol, order_link_id, order_id)

    def order_history(self, symbol: str, order_id: str = "",
                      order_link_id: str = "", limit: int = 50) -> list[dict]:
        """История ордеров: stopOrderType/triggerPrice закрывающего ордера."""
        params: dict[str, Any] = {
            "category": "linear", "symbol": symbol,
            "limit": str(max(1, min(100, limit))),
        }
        if order_id:
            params["orderId"] = str(order_id)
        elif order_link_id:
            params["orderLinkId"] = str(order_link_id)
        lst = self._get("/v5/order/history", params, signed=True).get("list", [])
        return lst if isinstance(lst, list) else []

    def _order_from_executions(self, symbol: str, order_link_id: str,
                               order_id: str | None) -> dict | None:
        try:
            rows = self.executions(symbol, limit=100)
        except Exception:  # noqa: BLE001 — фолбэк не должен ломать опрос
            return None
        rows = [e for e in rows if isinstance(e, dict) and (
            (order_link_id and str(e.get("orderLinkId")) == order_link_id)
            or (order_id and str(e.get("orderId")) == order_id))]
        trades = [e for e in rows if str(e.get("execType")) == "Trade"]
        rows = trades or rows
        if not rows:
            return None
        qty = sum(_f(e.get("execQty")) for e in rows)
        value = sum(_f(e.get("execQty")) * _f(e.get("execPrice")) for e in rows)
        fee = sum(_f(e.get("execFee")) for e in rows)
        return {"orderId": order_id or str(rows[0].get("orderId") or ""),
                "orderLinkId": order_link_id or str(rows[0].get("orderLinkId") or ""),
                "orderStatus": "Filled",
                "cumExecQty": str(qty),
                "avgPrice": str(value / qty) if qty > 0 else "0",
                "cumExecFee": str(fee)}

    def open_orders(self, symbol: str) -> list[dict]:
        lst = self._get("/v5/order/realtime",
                        {"category": "linear", "symbol": symbol, "limit": "50"},
                        signed=True).get("list", [])
        return lst if isinstance(lst, list) else []

    def get_position(self, symbol: str) -> dict | None:
        lst = self._get("/v5/position/list",
                        {"category": "linear", "symbol": symbol},
                        signed=True).get("list", [])
        return lst[0] if lst else None

    def all_positions(self, settle_coin: str = "USDT",
                      limit: int = 200) -> list[dict]:
        lst = self._get("/v5/position/list",
                        {"category": "linear", "settleCoin": settle_coin,
                         "limit": str(max(1, min(200, limit)))},
                        signed=True).get("list", [])
        return lst if isinstance(lst, list) else []

    def closed_pnl(self, symbol: str, limit: int = 20) -> list[dict]:
        """Закрытые PnL: фактическая цена выхода биржевого стопа.

        /v5/position/closed-pnl → avgExitPrice/closedPnl. Используется в
        _sync_position: цена и pnl берутся отсюда, а не из stop_price.
        """
        lst = self._get("/v5/position/closed-pnl",
                        {"category": "linear", "symbol": symbol,
                         "limit": str(max(1, min(100, limit)))},
                        signed=True).get("list", [])
        return lst if isinstance(lst, list) else []

    def executions(self, symbol: str, start_time_ms: int | None = None,
                   limit: int = 50) -> list[dict]:
        """Лента исполнений: фолбэк, если closed-pnl недоступен.

        /v5/execution/list → execPrice/execQty/execFee/execTime.
        """
        p: dict[str, Any] = {"category": "linear", "symbol": symbol,
                             "limit": str(max(1, min(100, limit)))}
        if start_time_ms:
            p["startTime"] = str(int(start_time_ms))
        lst = self._get("/v5/execution/list", p, signed=True).get("list", [])
        return lst if isinstance(lst, list) else []


class MainnetQuoteFeed:
    """Публичный поток котировок Mainnet для paper-симуляции: WS + REST-фолбэк.

    Фоновый поток со своим event loop: подписка tickers.<symbol> по мере
    запросов символов, app-level ping каждые ping_sec с контролем pong,
    backoff-реконнект. Пока соединения нет дольше rest_fallback_after_sec,
    цены освежаются одним REST-запросом /v5/market/tickers (весь linear
    сразу, ~1 запрос). Основной поток бота только читает готовый словарь
    цен — запись ведёт один поток, чтение атомарно под GIL, блокировок на
    горячем пути нет.
    """

    WS_URL = "wss://stream.bybit.com/v5/public/linear"
    REST_URL = "https://api.bybit.com/v5/market/tickers"
    # Задержка happy eyeballs при подключении. Без неё asyncio перебирает
    # адреса из getaddrinfo последовательно и переходит к следующему только
    # по OSError: зависший connect съедает весь open_timeout. У этого хоста
    # 8 адресов IPv6 идут раньше первого IPv4, поэтому мёртвый IPv6-путь
    # даёт провал за провалом ровно по open_timeout — так 17.11 06:31–06:49
    # 19 раз подряд не подключился скринер. Адреса в подписке на тикеры
    # свежие, потери данных нет (REST-фолбэк), но сторож «лента недоступна»
    # из-за этого срабатывает ложно.
    WS_HAPPY_EYEBALLS_DELAY = 0.25

    def __init__(self, ttl_ms: int = 3000, ping_sec: float = 15,
                 stale_pong_sec: float = 20, rest_fallback_after_sec: float = 30,
                 rest_interval_sec: float = 2.0) -> None:
        self.ttl_ms = ttl_ms
        self.ping_sec = ping_sec
        self.stale_pong_sec = stale_pong_sec
        self.rest_fallback_after_sec = rest_fallback_after_sec
        self.rest_interval_sec = rest_interval_sec
        self._prices: dict[str, tuple[int, float]] = {}
        self._wanted: set[str] = set()
        self._subscribed: set[str] = set()
        self._pending: list[str] = []
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

    # ── API основного потока ──────────────────────────────────────────────

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run, name="quote-feed",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread:
            self._thread.join(timeout=3)

    def touch(self, symbol: str) -> None:
        """Попросить котировки символа (идемпотентно, без блокировки надолго)."""
        with self._lock:
            if symbol not in self._wanted:
                self._wanted.add(symbol)
                self._pending.append(symbol)

    def last_price(self, symbol: str) -> float | None:
        """Свежая цена из кэша или None (читатель никогда не ходит в сеть)."""
        self.touch(symbol)
        hit = self._prices.get(symbol)
        if not hit or int(time.time() * 1000) - hit[0] > self.ttl_ms:
            return None
        return hit[1]

    # ── фоновый поток ─────────────────────────────────────────────────────

    def _run(self) -> None:
        try:
            import websockets
        except ImportError:
            logger.warning("websockets не установлен — котировки только по "
                           "REST-фолбэку")
            self._loop_rest_only()
            return
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._main(websockets))
        except Exception as e:  # noqa: BLE001 — фид не должен ронять процесс
            logger.error("лента котировок остановлена: %s", e)

    def _loop_rest_only(self) -> None:
        """Без websockets: тупо опрашиваем REST раз в rest_interval_sec."""
        while not self._stop_evt.is_set():
            n = self._rest_snapshot()
            if n == 0:
                time.sleep(self.rest_interval_sec)

    async def _main(self, websockets: Any) -> None:
        attempt = 0
        down_since: float | None = None
        fallback: asyncio.Task | None = None
        while not self._stop_evt.is_set():
            try:
                async with websockets.connect(
                        self.WS_URL, ping_interval=None, open_timeout=10,
                        close_timeout=5, max_queue=256,
                        happy_eyeballs_delay=self.WS_HAPPY_EYEBALLS_DELAY) as ws:
                    attempt = 0
                    with self._lock:
                        self._pending.extend(
                            s for s in self._wanted if s not in self._subscribed)
                    await self._flush_subscribe(ws)
                    if down_since is not None:
                        logger.info("лента котировок восстановилась")
                        down_since = None
                    if fallback is not None:
                        fallback.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await fallback
                        fallback = None
                    await self._pump(ws)
            except Exception as e:
                if self._stop_evt.is_set():
                    return
                with self._lock:
                    self._subscribed.clear()   # после реконнекта подписка заново
                if down_since is None:
                    down_since = time.monotonic()
                    logger.warning("лента котировок оборвалась (%s)", e)
                    if self.rest_fallback_after_sec > 0 and fallback is None:
                        fallback = asyncio.create_task(self._rest_fallback(down_since))
                attempt += 1
                delay = min(60.0, 1.0 * 2 ** (attempt - 1)) * (0.7 + 0.6 * random.random())
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop_wait(), timeout=delay)
        if fallback is not None:
            fallback.cancel()

    async def _stop_wait(self) -> None:
        while not self._stop_evt.is_set():
            await asyncio.sleep(0.1)

    async def _flush_subscribe(self, ws: Any) -> None:
        while True:
            with self._lock:
                batch, self._pending = self._pending[:10], self._pending[10:]
            if not batch:
                return
            await ws.send(json.dumps(
                {"op": "subscribe", "args": [f"tickers.{s}" for s in batch]}))
            with self._lock:
                self._subscribed.update(batch)

    async def _pump(self, ws: Any) -> None:
        """Приём тикеров с подпиской новых символов, ping/pong и сторожем."""
        last_pong = time.monotonic()

        async def pinger() -> None:
            nonlocal last_pong
            while True:
                await asyncio.sleep(self.ping_sec)
                await ws.send(json.dumps({"op": "ping"}))
                sent_at = time.monotonic()
                await asyncio.sleep(self.stale_pong_sec)
                if last_pong < sent_at:
                    raise RuntimeError("нет pong — соединение мёртвое")

        async def subscriber() -> None:
            while True:
                await asyncio.sleep(0.3)
                with self._lock:
                    dirty = list(self._pending)
                    self._pending.clear()
                for i in range(0, len(dirty), 10):
                    chunk = dirty[i:i + 10]
                    await ws.send(json.dumps(
                        {"op": "subscribe", "args": [f"tickers.{s}" for s in chunk]}))
                    with self._lock:
                        self._subscribed.update(chunk)

        recv_task: asyncio.Task = asyncio.create_task(ws.recv())
        aux = [asyncio.create_task(pinger()), asyncio.create_task(subscriber())]
        try:
            while not self._stop_evt.is_set():
                done, _ = await asyncio.wait(
                    {recv_task, *aux}, timeout=self.stale_pong_sec * 3,
                    return_when=asyncio.FIRST_COMPLETED)
                for t in aux:
                    if t in done:
                        t.result()
                if recv_task in done:
                    raw = recv_task.result()
                    recv_task = asyncio.create_task(ws.recv())
                    if '"pong"' in str(raw):
                        last_pong = time.monotonic()
                        continue
                    self._on_ticker(raw)
                if not done:
                    raise RuntimeError("лента молчит дольше лимита")
        finally:
            recv_task.cancel()
            for t in aux:
                t.cancel()
            await asyncio.gather(recv_task, *aux, return_exceptions=True)

    def _on_ticker(self, raw: str | bytes) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        topic = msg.get("topic") or ""
        if not topic.startswith("tickers."):
            return
        symbol = topic.split(".", 1)[1]
        data = msg.get("data") or {}
        try:
            px = _f(data.get("lastPrice"))
        except Exception:  # noqa: BLE001
            return
        if px > 0:
            self._prices[symbol] = (int(time.time() * 1000), px)

    async def _rest_fallback(self, down_since: float) -> None:
        """Пока WS лежит дольше порога — освежать цены одним REST-запросом."""
        delay = self.rest_fallback_after_sec - (time.monotonic() - down_since)
        if delay > 0:
            await asyncio.sleep(delay)
        logger.warning("WS котировок недоступен дольше %.0f с — REST-фолбэк",
                       self.rest_fallback_after_sec)
        while not self._stop_evt.is_set():
            self._rest_snapshot()
            await asyncio.sleep(self.rest_interval_sec)

    def _rest_snapshot(self) -> int:
        """Один запрос /v5/market/tickers → обновить цены всех нужных символов."""
        wanted = set(self._wanted)
        if not wanted:
            return 0
        try:
            r = requests.get(self.REST_URL, params={"category": "linear"},
                             timeout=5)
            rows = ((r.json() or {}).get("result") or {}).get("list") or []
        except Exception as e:  # noqa: BLE001
            logger.debug("REST-фолбэк котировок не удался: %s", e)
            return 0
        now = int(time.time() * 1000)
        n = 0
        for row in rows:
            sym = row.get("symbol")
            if sym not in wanted:
                continue
            px = _f(row.get("lastPrice") or row.get("markPrice"))
            if px > 0:
                self._prices[sym] = (now, px)
                n += 1
        return n


class MainnetPublic:
    """Котировки Mainnet для paper-симуляции: WS-лента + REST-фолбэк.

    Зачем не тестнет: стаканы Testnet по альткоинам заморожены (BEATUSDT
    3.09 против 0.13 на mainnet), из-за этого TP-лимитки не пересекались,
    а time_exit закрывался ровно по цене входа — PnL состоял из одних
    комиссий. Симуляция по mainnet считает PnL по реальному движению рынка.

    Источник цены — MainnetQuoteFeed (публичный WS tickers, при обрыве —
    один общий REST-запрос). Если ленты нет вовсе (feed=None или цена не
    успела прийти), работает прежний точечный REST-запрос с TTL-кэшем.
    """

    BASE = "https://api.bybit.com"

    def __init__(self, feed: MainnetQuoteFeed | None = None,
                 timeout: float = 5.0, ttl_ms: int = 1500):
        self.feed = feed
        self.timeout = timeout
        self.ttl_ms = ttl_ms
        self._cache: dict[str, tuple[int, float]] = {}

    def last_price(self, symbol: str) -> float | None:
        if self.feed is not None:
            px = self.feed.last_price(symbol)
            if px is not None:
                return px
        now = int(time.time() * 1000)
        hit = self._cache.get(symbol)
        if hit and now - hit[0] < self.ttl_ms:
            return hit[1]
        p: float | None = None
        try:
            r = requests.get(f"{self.BASE}/v5/market/tickers",
                             params={"category": "linear", "symbol": symbol},
                             timeout=self.timeout)
            lst = ((r.json() or {}).get("result") or {}).get("list") or []
            if lst:
                p = _f(lst[0].get("lastPrice") or lst[0].get("markPrice"))
                if p <= 0:
                    p = None
        except Exception:
            p = None
        if p is not None:
            self._cache[symbol] = (now, p)
        return p


class PaperClient:
    """Симуляция исполнения для paper-режима: ордера не уходят на биржу.

    Публичные вызовы (время, инструменты) — реальные, с Testnet; котировки
    для симуляции — публичный Mainnet (см. MainnetPublic). Приватные
    (ордера, позиции) симулируются локально: маркет-филл сразу по текущей
    цене, лимитки срабатывают, когда mainnet-тикер пересекает уровень.
    """

    def __init__(self, cfg: BybitConfig, fee_rate: float = 0.00055,
                 feed: "MainnetQuoteFeed | None" = None):
        self.bybit = BybitClient(cfg)
        self.mainnet = MainnetPublic(feed=feed)
        self.fee_rate = fee_rate
        self.orders: dict[str, dict] = {}
        self.positions: dict[str, dict] = {}
        self.ref: dict[str, float] = {}
        self.stops: dict[str, str] = {}

    def server_time(self) -> int:
        return self.bybit.server_time()

    def sync_time(self) -> int:
        return self.bybit.sync_time()

    def instruments(self, symbol: str | None = None) -> list[dict]:
        return self.bybit.instruments(symbol)

    def ticker(self, symbol: str) -> dict | None:
        # Котировки симуляции — публичный Mainnet; фолбэк на тестнет-тикер,
        # если mainnet недоступен (иначе симуляция ослепла бы целиком).
        p = self.mainnet.last_price(symbol)
        if p is None:
            try:
                t = self.bybit.ticker(symbol)
                if t:
                    p = _f(t.get("lastPrice") or t.get("markPrice")) or None
            except Exception:
                p = None
        if p is not None:
            self.ref[symbol] = p
            return {"lastPrice": str(p), "markPrice": str(p)}
        rp = self.ref.get(symbol)
        return ({"lastPrice": str(rp), "markPrice": str(rp)} if rp else None)

    def set_leverage(self, symbol: str, leverage: float) -> dict:
        return {}

    def orderbook(self, symbol: str, limit: int = 1) -> dict:
        """Синтетический стакан вокруг mainnet-цены (спред 0.04%).

        В paper-режиме глубина не моделируется — важен уровень цены:
        maker-выход ставится у лучшего уровня, фильтр проскальзывания
        оценивает полуспред по той же синтетике.
        """
        px = _f((self.ticker(symbol) or {}).get("lastPrice") or 0)
        if px <= 0:
            return {"bids": [], "asks": []}
        half = max(px * 0.0002, 1e-12)
        qty = 10.0 ** 9
        return {"bids": [(px - half, qty)], "asks": [(px + half, qty)]}

    def create_order(self, *, symbol: str, side: str, order_type: str, qty: float,
                     price: float | None = None, reduce_only: bool = False,
                     time_in_force: str = "GTC", order_link_id: str = "") -> dict:
        order: dict[str, Any] = {
            "orderId": f"paper_{len(self.orders) + 1}",
            "orderLinkId": order_link_id, "symbol": symbol, "side": side,
            "orderType": order_type, "qty": str(qty),
            "price": str(price) if price is not None else "0",
            "reduceOnly": reduce_only, "timeInForce": time_in_force,
            "orderStatus": "New", "cumExecQty": "0", "cumExecFee": "0",
            "avgPrice": "0", "positionIdx": 0,
        }
        if order_type == "Market":
            px = (self.ref.get(symbol) or price or 0.0)
            if px > 0:
                order.update({
                    "orderStatus": "Filled", "cumExecQty": str(qty),
                    "avgPrice": str(px),
                    "cumExecFee": str(qty * px * self.fee_rate),
                })
                self._apply_fill(symbol, side, qty, px, reduce_only)
        self.orders[order_link_id] = order
        return order

    def _apply_fill(self, symbol: str, side: str, qty: float, price: float,
                    reduce_only: bool) -> None:
        pos = self.positions.get(symbol)
        if reduce_only:
            if pos:
                pos["qty"] -= qty
                if pos["qty"] <= 1e-12:
                    self.positions.pop(symbol, None)
            return
        if pos and pos["side"] == side:
            new_qty = pos["qty"] + qty
            pos["avg"] = (pos["avg"] * pos["qty"] + price * qty) / new_qty
            pos["qty"] = new_qty
        else:
            self.positions[symbol] = {"side": side, "qty": qty, "avg": price}

    def get_order(self, symbol: str, order_link_id: str,
                  order_id: str | None = None) -> dict | None:
        order = self.orders.get(order_link_id)
        if order is None:
            return None
        if (order["orderStatus"] in ("New", "PartiallyFilled")
                and order["orderType"] == "Limit"):
            t = self.ticker(symbol)
            if t:
                mark = _f(t.get("lastPrice") or t.get("markPrice"))
                px = _f(order["price"])
                if mark > 0 and ((order["side"] == "Buy" and mark <= px) or
                                 (order["side"] == "Sell" and mark >= px)):
                    qty = _f(order["qty"])
                    order.update({
                        "orderStatus": "Filled", "cumExecQty": str(qty),
                        "avgPrice": str(px),
                        "cumExecFee": str(qty * px * self.fee_rate),
                    })
                    self._apply_fill(symbol, order["side"], qty, px,
                                     order["reduceOnly"])
        return order

    def open_orders(self, symbol: str) -> list[dict]:
        return [o for o in self.orders.values()
                if o["symbol"] == symbol
                and o["orderStatus"] in ("New", "PartiallyFilled")]

    def cancel_order(self, symbol: str, order_link_id: str) -> dict:
        o = self.orders.get(order_link_id)
        if o and o["orderStatus"] in ("New", "PartiallyFilled"):
            o["orderStatus"] = "Cancelled"
            return {"status": "success"}
        return {"status": "error"}

    def get_position(self, symbol: str) -> dict | None:
        pos = self.positions.get(symbol)
        if not pos:
            return None
        return {"side": pos["side"], "qty": str(pos["qty"]),
                "avgPrice": str(pos["avg"]), "positionStatus": "Normal"}

    def all_positions(self, settle_coin: str = "USDT",
                      limit: int = 200) -> list[dict]:
        return [{"symbol": sym, "size": str(pos["qty"]), "side": pos["side"],
                 "avgPrice": str(pos["avg"])}
                for sym, pos in self.positions.items() if pos["qty"] > 0]

    def set_trading_stop(self, symbol: str, stop_loss: str | None,
                           trigger: str = "MarkPrice") -> dict:
        """Paper: стоп не исполняется движком (ботовый hard_sl в мониторе
        продолжает работать) — только храним значение для паритета API."""
        self.stops[symbol] = stop_loss if stop_loss else "0"
        return {}

    def closed_pnl(self, symbol: str, limit: int = 20) -> list[dict]:
        """Paper: биржевых закрытий нет — пусто (фолбэк по stop_price)."""
        return []

    def order_history(self, symbol: str, order_id: str = "",
                      order_link_id: str = "", limit: int = 50) -> list[dict]:
        """Paper: история локальных ордеров для паритета API."""
        rows = [o for o in self.orders.values()
                if o.get("symbol") == symbol and (
                    (order_id and str(o.get("orderId")) == str(order_id))
                    or (order_link_id
                        and str(o.get("orderLinkId")) == str(order_link_id)))]
        return rows[:max(1, min(100, limit))]

    def executions(self, symbol: str, start_time_ms: int | None = None,
                   limit: int = 50) -> list[dict]:
        return []


@dataclass
class InstrumentInfo:
    symbol: str
    qty_step: float
    min_qty: float
    tick_size: float
    max_leverage: float
    max_order_qty: float
    max_notional: float
    # Делистинг: Bybit отдаёт status (Trading/Delisted/Settling/…) и
    # deliveryTime (мс; для перпетуалов — пусто, для срочных/делистингуемых
    # инструментов — дата поставки).
    status: str = ""
    delivery_time: int | None = None

    def anomaly_reason(self, price: float, entry_usdt: float) -> str | None:
        """Жёсткая валидация min_qty/qty_step относительно текущей цены.

        Возвращает строку-причину аномалии или None если шаг в порядке.
        Проверяет что минимальный лот и шаг не раздувают номинал в разы
        относительно entry_usdt — защита от замороженных стаканов как
        OPGUSDT (testnet 628 vs mainnet 0.10, min_qty=1 → номинал 628 USDT
        при entry 20).
        """
        if price <= 0 or entry_usdt <= 0:
            return None
        # min_qty * price — минимальный номинал одним ордером
        min_notional = self.min_qty * price
        step_notional = self.qty_step * price
        # Порог 5× entry для min_qty — ловит OPG: 1*628=628 > 20*5=100
        # Для шага порог выше (10×), т.к. для высоковатых инструментов
        # (BTC 60k *0.001=60 > 20*2) это нормально — минимальный лот уже
        # превышает entry, а шаг сам по себе не должен блокировать.
        if self.min_qty > 0 and min_notional > entry_usdt * 5:
            return (f"min_qty {self.min_qty:g}*price {price:.6g}="
                    f"{min_notional:.1f} USDT >> entry {entry_usdt:.1f} "
                    f"(>5×, аномальный лот/цена, вероятно замороженный стакан)")
        if self.qty_step > 0 and step_notional > entry_usdt * 10:
            return (f"qty_step {self.qty_step:g}*price {price:.6g}="
                    f"{step_notional:.1f} USDT > entry*10 — шаг лота аномален")
        # Доп. проверка: minNotional биржи тоже не должен быть >> entry
        # (иногда minNotionalValue >> entry из-за кривого инструмента)
        return None


def _validate_instrument_size(
    info: InstrumentInfo, price: float, entry_usdt: float
) -> str | None:
    """Обёртка над InstrumentInfo.anomaly_reason для вызова из DcaBot."""
    return info.anomaly_reason(price, entry_usdt)


def _price_divergence_reason(
    signal_price: float | None, venue_price: float | None,
    threshold: float = 5.0
) -> str | None:
    """Проверка расхождения цены сигнала (mainnet) и venue (testnet).

    Если обе цены >0 и отношение > threshold (в любую сторону) — вероятно
    замороженный/битый стакан testnet (OPGUSDT: 0.10 vs 628 ~ 6000×).
    """
    if signal_price and venue_price and signal_price > 0 and venue_price > 0:
        ratio = max(venue_price, signal_price) / min(venue_price, signal_price)
        if ratio > threshold:
            return (f"расхождение цен signal {signal_price:.6g} vs "
                    f"venue {venue_price:.6g} = {ratio:.1f}× > {threshold:g}× — "
                    f"вероятно замороженный стакан testnet")
    return None


def _parse_instrument(row: dict) -> InstrumentInfo | None:
    lot = row.get("lotSizeFilter") or {}
    prc = row.get("priceFilter") or {}
    lev = row.get("leverageFilter") or {}
    raw_delivery = row.get("deliveryTime")
    try:
        info = InstrumentInfo(
            symbol=str(row.get("symbol", "")),
            qty_step=_f(lot.get("qtyStep") or 1),
            min_qty=_f(lot.get("minOrderQty") or 0),
            tick_size=_f(prc.get("tickSize") or 1),
            max_leverage=_f(lev.get("maxLeverage") or 0),
            max_order_qty=_f(lot.get("maxOrderQty") or 0),
            max_notional=_f(lot.get("maxNotionalValue") or 0),
            status=str(row.get("status") or ""),
            delivery_time=int(raw_delivery) if raw_delivery else None,
        )
        # Базовая валидация шагов: биржа не должна отдавать 0/отрицательные шаги
        if info.qty_step <= 0 or info.tick_size <= 0:
            logger.warning("битый инструмент %s: qty_step=%s tick=%s",
                           info.symbol, info.qty_step, info.tick_size)
            return None
        if info.min_qty < 0 or info.qty_step < 0:
            return None
        return info
    except Exception:
        return None


# ── DCA-бот ──────────────────────────────────────────────────────────────────


class DcaBot:
    """Конвейер «журнал скринера → реальные DCA-ордера Testnet → журнал бота»."""

    def __init__(self, *, p: DcaParams, bp, client: Any, mode: str,
                 journal_path: str, state_path: str, screener_path: str,
                 trail_trigger_pct: float = 0.0, trail_step_pct: float = 0.0,
                 trailing_enabled: bool = True,
                 max_signal_age: int = 90,
                 # Порог возраста по источникам ({"midcap": 90, "dmi5": 300});
                 # max_signal_age — fallback для остальных/неизвестных.
                 max_signal_age_per_source: dict[str, int] | None = None,
                 exit_maker_enabled: bool = True,
                 exit_maker_timeout_sec: float = 15.0,
                 max_exit_slippage_pct: float = 0.5,
                 exit_force_after_sec: float = 180.0,
                 # Лимитный вход: PostOnly по цене сигнала вместо маркета.
                 # Не исполнилось за таймаут — сигнал пропускается.
                 entry_maker_enabled: bool = False,
                 entry_maker_timeout_sec: float = 60.0,
                 # Максимальное невыгодное отклонение цены входа от сигнала,
                 # %. 0 — проверка выключена. Сравниваем цену venue с ценой
                 # сигнала до выставления ордера: если рынок уже ушёл дальше,
                 # сигнал пропускаем (EVAA 12.12: +2.53% → убыток −0.48).
                 max_entry_slippage_pct: float = 0.0,
                 signal_poll_sec: float = 0.5,
                 short_dca_enabled: bool = True,
                 # Лимит одновременных циклов на источник сигналов
                 # ({"midcap": 1, "dmi5": 2}); max_cycles остаётся потолком.
                 max_cycles_per_source: dict[str, int] | None = None,
                 # Источники, которые только журналируются: ордера не
                 # выставляются, цикл не создаётся (midcap → paper).
                 paper_sources: list[str] | None = None,
                 # Сторож API: слепой вход, бэкофф монитора, троттлинг журнала.
                 blind_block_sec: float = 60.0,
                 monitor_backoff_sec: tuple[float, ...] = (15.0, 30.0, 60.0),
                 api_error_log_sec: float = 60.0,
                 blind_probe_sec: float = 15.0,
                 # Риск-гард: пауза после стопов и дневной лимит убытка.
                 risk_max_consecutive_stops: int = 0,
                 risk_pause_after_stops_min: int = 0,
                 risk_day_reset_utc_hour: int = 0,
                 risk_max_daily_loss_usdt: float = 0.0,
                 risk_max_daily_loss_per_symbol_usdt: float = 0.0) -> None:
        self.p = p
        self.bp = bp
        self.client = client
        self.mode = mode
        self.journal = CycleJournal(journal_path)
        self.journal_path = journal_path
        self.state_path = state_path
        self.screener_path = screener_path
        self.trailing_enabled = bool(trailing_enabled)
        self.trail_trigger = trail_trigger_pct if self.trailing_enabled else 0.0
        self.trail_step = trail_step_pct if self.trailing_enabled else 0.0
        self.exit_retry_delays = (1.0, 2.0, 4.0)
        self.max_signal_age = max_signal_age
        self.max_signal_age_per_source: dict[str, int] = {
            str(k): int(v) for k, v in (max_signal_age_per_source or {}).items()
            if _f(v) >= 0}
        # Лимиты по источникам: только положительные значения.
        self.max_cycles_per_source: dict[str, int] = {
            str(k): int(v) for k, v in (max_cycles_per_source or {}).items()
            if _f(v) > 0}
        self.paper_sources: set[str] = {
            str(x).strip() for x in (paper_sources or []) if str(x).strip()}
        self._unknown_sources_logged: set[str] = set()
        self._known_sources = _KNOWN_SOURCES | set(self.max_cycles_per_source)
        # ── Сторож API ────────────────────────────────────────────────────
        # blind_block_sec: сколько секунд деградации мониторинга считаем
        # слепотой — новые циклы не открываем (иначе позиция без присмотра).
        self.blind_block_sec = max(0.0, _f(blind_block_sec))
        # monitor_backoff_sec: пауза между тактами монитора после ошибки.
        self.monitor_backoff_sec = tuple(
            float(x) for x in (monitor_backoff_sec or ()) if _f(x) > 0)
        # api_error_log_sec: не чаще одной записи на операцию в N секунд.
        self.api_error_log_sec = max(0.0, _f(api_error_log_sec))
        # blind_probe_sec: как часто подтверждать слепоту живой пробой
        # (флаг деградации залипает, пока нет открытых циклов).
        self.blind_probe_sec = max(0.0, _f(blind_probe_sec))
        self._blind_probe_at = 0.0
        self._monitor_retry_at = 0.0
        self._monitor_fail_streak = 0
        self._api_error_last: dict[str, float] = {}
        self._api_error_suppressed: dict[str, int] = {}
        # ── защита от проскальзывания на выходах (SC-004: p95 close до 10%) ──
        self.exit_maker_enabled = bool(exit_maker_enabled)
        self.exit_maker_timeout_sec = max(0.0, _f(exit_maker_timeout_sec))
        self.max_exit_slippage_pct = max(0.0, _f(max_exit_slippage_pct))
        self.exit_force_after_sec = max(0.0, _f(exit_force_after_sec))
        # ── лимитный вход вместо маркета (CHANGES.md, предрегистрация) ──
        self.entry_maker_enabled = bool(entry_maker_enabled)
        self.entry_maker_timeout_sec = max(0.0, _f(entry_maker_timeout_sec))
        # ── лимит невыгодного проскальзывания на входе ────────────────────
        # 0 — выключено. Сравниваем цену venue с ценой сигнала до входа.
        self.max_entry_slippage_pct = max(0.0, _f(max_entry_slippage_pct))
        self.signal_poll_sec = max(0.05, _f(signal_poll_sec) or 0.5)
        self.short_dca_enabled = bool(short_dca_enabled)
        self.pnl_retry_sec = 60.0
        self.orphan_recheck_sec = 60.0
        self._last_orphan_check = 0.0
        self._last_reconcile_at: float | None = None
        self._last_monitor_tick: float | None = None
        self._positions_on_exchange = 0
        self._orphans_total = 0
        self._instruments: dict[str, InstrumentInfo] = {}
        self._last_prices: dict[str, tuple[float, float]] = {}  # символ → (цена, ts)
        # ── Риск-гард: состояние (сохраняется в стейте) ───────────────────
        self.risk_max_consecutive_stops = int(risk_max_consecutive_stops)
        self.risk_pause_after_stops_min = int(risk_pause_after_stops_min)
        self.risk_day_reset_utc_hour = int(risk_day_reset_utc_hour)
        self.risk_max_daily_loss_usdt = float(risk_max_daily_loss_usdt)
        self.risk_max_daily_loss_per_symbol_usdt = max(
            0.0, _f(risk_max_daily_loss_per_symbol_usdt))
        self.risk_consecutive_stops: int = 0
        self.risk_paused_until: int = 0  # мс, 0 = не на паузе
        self.risk_daily_pnl_usdt: float = 0.0
        # Реализованный PnL текущих суток по каждому символу, USDT.
        self.risk_symbol_daily_pnl: dict[str, float] = {}
        self.risk_last_reset_date: str = ""  # "YYYY-MM-DD"
        self._offset_seeded = False
        self._load_state()

    # ── состояние ─────────────────────────────────────────────────────────────

    def _load_state(self) -> None:
        self.offset = 0
        self.processed: set[str] = set()
        self.cycles: dict[str, dict] = {}
        try:
            with open(self.state_path, encoding="utf-8") as f:
                st = json.load(f)
            self.offset = int(st.get("offset") or 0)
            self.processed = set(str(x) for x in (st.get("processed_ids") or []))
            self.cycles = {str(k): v for k, v in (st.get("cycles") or {}).items()}
            # Риск-гард: восстановить состояние после рестарта.
            rg = st.get("risk_guard") or {}
            self.risk_consecutive_stops = int(rg.get("consecutive_stops", 0))
            self.risk_paused_until = int(rg.get("paused_until", 0))
            self.risk_daily_pnl_usdt = float(rg.get("daily_pnl_usdt", 0.0))
            raw_symbol_pnl = rg.get("symbol_daily_pnl_usdt") or {}
            if not isinstance(raw_symbol_pnl, dict):
                raw_symbol_pnl = {}
            self.risk_symbol_daily_pnl = {
                str(k): _f(v) for k, v in raw_symbol_pnl.items()
                if _f(v) != 0.0}
            self.risk_last_reset_date = str(rg.get("last_reset_date", ""))
            self._offset_seeded = True  # offset загружен из файла состояния
        except (OSError, ValueError):
            pass  # первый запуск — offset_seeded остаётся False

    def _save_state(self) -> None:
        state = {
            "offset": self.offset,
            "processed_ids": list(self.processed)[-1000:],
            "cycles": {cid: c for cid, c in self.cycles.items()
                       if not c.get("closed")},
            "risk_guard": {
                "consecutive_stops": self.risk_consecutive_stops,
                "paused_until": self.risk_paused_until,
                "daily_pnl_usdt": self.risk_daily_pnl_usdt,
                "symbol_daily_pnl_usdt": {
                    s: round(v, 4)
                    for s, v in (getattr(self, "risk_symbol_daily_pnl", {})
                                 or {}).items()
                    if abs(v) > 1e-9},
                "last_reset_date": self.risk_last_reset_date,
            },
        }
        tmp = self.state_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False)
            os.replace(tmp, self.state_path)
        except OSError as e:
            logger.warning("не удалось сохранить стейт %s: %s", self.state_path, e)

    # ── риск-гард: обновление после закрытия цикла ──────────────────────────

    def _utc_date_key(self, ts_ms: int) -> str:
        """Дата суток с учётом сброса в risk_day_reset_utc_hour по UTC."""
        from datetime import datetime, timezone, timedelta
        dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
        if dt.hour < self.risk_day_reset_utc_hour:
            dt = dt - timedelta(days=1)
        return dt.strftime("%Y-%m-%d")

    def _risk_reset_if_new_day(self, now_ms: int) -> None:
        """Если наступили новые сутки — сбросить дневной PnL и дату."""
        today = self._utc_date_key(now_ms)
        if self.risk_last_reset_date != today:
            self.risk_daily_pnl_usdt = 0.0
            symbol_pnl = getattr(self, "risk_symbol_daily_pnl", None)
            if isinstance(symbol_pnl, dict):
                symbol_pnl.clear()
            self.risk_last_reset_date = today

    def _update_risk_after_close(self, c: dict, reason: str) -> None:
        """Обновить счётчики риск-гарда после закрытия цикла.

        Стоп: exchange_sl / hard_sl → +1 к счётчику подряд идущих стопов.
        Тейк: take_profit → сброс счётчика в 0.
        При достижении max_consecutive_stops → пауза на pause_after_stops_min.
        Дневной PnL accumulates; при превышении max_daily_loss_usdt — daily_limit_hit.
        Дневной PnL по символу accumulates отдельно; при превышении
        max_daily_loss_per_symbol_usdt — symbol_daily_limit_hit.
        """
        now_ms = int(time.time() * 1000)
        self._risk_reset_if_new_day(now_ms)

        pnl = _f(c.get("realized_pnl")) - _f(c.get("fee", 0.0))
        self.risk_daily_pnl_usdt += pnl

        # Дневной PnL по символу: не даёт одному инструменту «съесть» день
        # серией ре-входов (EVAA 12.12: 7 сделок, −1.62 USDT).
        symbol = str(c.get("symbol") or "")
        if symbol:
            limit = getattr(self, "risk_max_daily_loss_per_symbol_usdt", 0.0)
            symbol_pnl = getattr(self, "risk_symbol_daily_pnl", None)
            if not isinstance(symbol_pnl, dict):
                symbol_pnl = {}
                self.risk_symbol_daily_pnl = symbol_pnl
            before = symbol_pnl.get(symbol, 0.0)
            after = before + pnl
            symbol_pnl[symbol] = after
            if limit > 0 and before > -limit and after <= -limit:
                self.journal.write(
                    "symbol_daily_limit_hit", symbol=symbol,
                    daily_pnl_usdt=round(after, 4), limit_usdt=limit,
                    reset_hour=self.risk_day_reset_utc_hour)
                logger.warning(
                    "риск-гард: дневной лимит по %s достигнут "
                    "(PnL %.2f USDT, лимит %.2f)",
                    symbol, after, limit)

        is_stop = reason in ("exchange_sl", "hard_sl")
        is_tp = reason == "take_profit"

        if is_stop:
            self.risk_consecutive_stops += 1
            # `risk_paused_until` хранит метку последней паузы и не обнуляется
            # (она же уходит в стейт и в текст отказа). Поэтому «нет активной
            # паузы» — это `now_ms >= risk_paused_until`, а не «поле пустое».
            # Раньше стояло `not self.risk_paused_until`, и после первой же
            # паузы (12.11) гард замолкал навсегда: 35 серий по 3 стопа за
            # трое суток и ни одной паузы.
            if (self.risk_max_consecutive_stops > 0
                    and self.risk_consecutive_stops >= self.risk_max_consecutive_stops
                    and now_ms >= self.risk_paused_until):
                self.risk_paused_until = now_ms + self.risk_pause_after_stops_min * 60_000
                self.journal.write("risk_pause_started",
                                   consecutive_stops=self.risk_consecutive_stops,
                                   pause_min=self.risk_pause_after_stops_min,
                                   paused_until=self.risk_paused_until,
                                   daily_pnl_usdt=round(self.risk_daily_pnl_usdt, 4))
                logger.warning(
                    "риск-гард: %d стопа подряд → пауза %d мин до %s",
                    self.risk_consecutive_stops, self.risk_pause_after_stops_min,
                    self._kyiv_ts(self.risk_paused_until))
        elif is_tp:
            if self.risk_consecutive_stops > 0:
                self.journal.write("risk_pause_ended",
                                   consecutive_stops=self.risk_consecutive_stops,
                                   reason="take_profit_reset")
                logger.info("риск-гард: тейк сбросил счётчик стопов (%d → 0)",
                            self.risk_consecutive_stops)
            self.risk_consecutive_stops = 0

        # Дневной лимит убытка
        if (self.risk_max_daily_loss_usdt > 0
                and self.risk_daily_pnl_usdt <= -self.risk_max_daily_loss_usdt):
            self.journal.write("daily_limit_hit",
                               daily_pnl_usdt=round(self.risk_daily_pnl_usdt, 4),
                               limit_usdt=self.risk_max_daily_loss_usdt,
                               reset_hour=self.risk_day_reset_utc_hour)
            logger.warning(
                "риск-гард: дневной лимит убытка %.2f USDT достигнут (PnL %.2f)",
                self.risk_max_daily_loss_usdt, self.risk_daily_pnl_usdt)

        self._save_state()

    @staticmethod
    def _kyiv_ts(ms: int) -> str:
        from datetime import datetime, timezone, timedelta
        return (datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
                + timedelta(hours=3)).strftime("%H:%M:%S")

    # ── главный цикл ──────────────────────────────────────────────────────────

    def once(self) -> None:
        self._startup_reconcile()
        self._poll_signals()
        self._monitor_cycles()
        self._save_state()

    def _journal_start(self) -> None:
        """Отметить в журнале факт старта процесса и вид старта.

        Пишем `bot_started` с `boot_id` и `host_uptime_sec`; из них выводится
        `boot_ts` — момент загрузки устройства. Две записи с одинаковым
        `boot_ts` = рестарт процесса (runsv), с разным — перезагрузка
        телефона. Раньше это различалось только грепом по текстовому логу.
        """
        info = _host_boot_info()
        up = info.get("host_uptime_sec")
        now_s = int(time.time())
        self.journal.write(
            "bot_started",
            pid=os.getpid(),
            mode=self.mode,
            boot_id=info.get("boot_id"),
            host_uptime_sec=up,
            boot_ts=(int(now_s - up) if up is not None else None),
            open_cycles=sum(1 for c in self.cycles.values()
                            if not c.get("closed")),
        )
        logger.info("bot_started: boot_id=%s uptime=%.0f с → загрузка %s",
                    info.get("boot_id") or "?",
                    up if up is not None else -1,
                    (time.strftime("%Y-%m-%d %H:%M:%S",
                                   time.localtime(now_s - up))
                     if up is not None else "?"))

    def run(self) -> None:
        logger.info("бот запущен: режим=%s сигналы=%s журнал=%s стейт=%s",
                    self.mode, self.screener_path, self.journal_path,
                    self.state_path)
        self._journal_start()
        self._startup_reconcile()
        last_hb = time.monotonic()
        # Двухчастотный цикл: новые сигналы вычитываются часто
        # (signal_poll_sec, по умолчанию 0.5 с — иначе 3-секундный такт
        # монитора добавлял к задержке сигнал→вход в среднем 1.5 с и в p95
        # выдавал >2 с), сопровождение циклов — реже (monitor_interval_sec).
        next_signal_poll = 0.0
        next_monitor = 0.0
        next_time_sync = 0.0
        while True:
            try:
                now = time.monotonic()
                if now >= next_signal_poll:
                    self._poll_signals()
                    try:
                        self._drive_pending_entries()
                    except Exception as e:  # noqa: BLE001 — такт не должен падать
                        logger.error("драйвер лимитных входов: %s", e)
                    next_signal_poll = now + max(0.05, self.signal_poll_sec)
                if now >= next_monitor:
                    self._check_process_stall(now)
                    self._monitor_cycles()
                    if now - self._last_orphan_check >= self.orphan_recheck_sec:
                        self._last_orphan_check = now
                        self._reconcile_positions()
                    self._save_state()
                    next_monitor = now + self.bp.monitor_interval_sec
                    if now - last_hb >= self.bp.heartbeat_sec:
                        last_hb = now
                        self._log_heartbeat(now)
                if now >= next_time_sync:
                    # Часы — не повод падать: сбой сети не должен выкидывать
                    # из run() (иначе рестарт сервиса и потеря такта).
                    try:
                        self.client.sync_time()
                    except Exception as e:  # noqa: BLE001
                        logger.warning("синхронизация часов не удалась: %s", e)
                    next_time_sync = now + 600.0  # пересинхронизация раз в 10 мин
                time.sleep(0.05)
            except KeyboardInterrupt:
                logger.info("остановка по Ctrl+C")
                self._save_state()
                break

    def _check_process_stall(self, now: float) -> float | None:
        """Зафиксировать паузу между тактами монитора (заморозка процесса).

        now — time.monotonic() на входе такта. Если с прошлого такта прошло
        больше PROCESS_STALL_GAP_SEC, пишем событие process_stall в журнал и
        WARNING в лог: по нему видно, помог ли wake-lock.

        Пауза больше PROCESS_STALL_EXIT_SEC — это уже не задумчивость, а
        стойка: пишем process_stall_exit и выходим кодом 1, чтобы runsv поднял
        чистый процесс. Выход безопасен: циклы восстанавливаются из журнала,
        а стоп/TP стоят на бирже.
        """
        last = self._last_monitor_tick
        self._last_monitor_tick = now
        if last is None:
            return None
        gap = now - last
        if gap > PROCESS_STALL_GAP_SEC:
            gap_sec = round(gap, 1)
            self.journal.write("process_stall", gap_sec=gap_sec)
            if gap > PROCESS_STALL_EXIT_SEC:
                open_n = sum(1 for c in self.cycles.values()
                             if not c.get("closed"))
                self.journal.write("process_stall_exit", gap_sec=gap_sec,
                                   open_cycles=open_n,
                                   threshold_sec=PROCESS_STALL_EXIT_SEC)
                logger.error("process_stall: пауза монитора %.1f с > %.0f с — "
                             "процесс завис, выход код 1 (открыто циклов %d)",
                             gap, PROCESS_STALL_EXIT_SEC, open_n)
                try:
                    self._save_state()  # стейт не старше последней паузы
                except Exception:  # noqa: BLE001
                    pass
                _exit_process(1)
                return gap
            logger.warning("process_stall: пауза монитора %.1f с (> %.0f с)",
                           gap, PROCESS_STALL_GAP_SEC)
            return gap
        return None

    def _log_heartbeat(self, now: float) -> None:
        """Heartbeat: жив ли монитор и когда последний раз сверяли позиции.

        reconcile_last — секунды с последней удачной сверки (-1, если ещё
        не было): по нему видно, что reconcile крутится, даже когда сирот нет.
        """
        recon_age = (int(max(0.0, now - self._last_reconcile_at))
                     if self._last_reconcile_at is not None else -1)
        logger.info("heartbeat: открыто циклов=%d обработано сигналов=%d "
                    "reconcile_last=%d positions_on_exchange=%d orphans_total=%d",
                    sum(1 for c in self.cycles.values() if not c.get("closed")),
                    len(self.processed), recon_age,
                    self._positions_on_exchange, self._orphans_total)

    # ── приём сигналов ────────────────────────────────────────────────────────

    def _poll_signals(self) -> None:
        try:
            size = os.path.getsize(self.screener_path)
        except OSError:
            return
        # При первом запуске (нет файла состояния) начинаем с конца файла,
        # чтобы не обрабатывать старые сигналы как stale.
        if not self._offset_seeded:
            self.offset = size
            self._offset_seeded = True
        if size < self.offset:
            self.offset = 0  # файл обрезан/пересоздан
        if size <= self.offset:
            return
        try:
            f = open(self.screener_path, "r", encoding="utf-8")
        except OSError:
            return
        with f:
            f.seek(self.offset)
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                self._process(rec)
            self.offset = f.tell()

    def _process(self, rec: dict) -> None:
        if rec.get("kind") not in ("signal_sent", "signal_dry_run"):
            return
        sig = rec.get("signal")
        if not isinstance(sig, dict):
            return
        self._handle_signal(sig, int(time.time() * 1000))

    def _handle_signal(self, sig: dict, recv_ts: int) -> None:
        sig_id = str(sig.get("signal_id") or "")
        symbol = str(sig.get("symbol") or "")
        side = str(sig.get("side") or "")
        if not sig_id or not symbol or side not in ("Buy", "Sell"):
            return

        # Источник нужен до всех проверок: по нему выбираются и порог возраста,
        # и квота циклов.
        source, source_raw = self._classify_source(sig)
        if source == "unknown":
            # Неизвестный источник не имеет своей квоты: он живёт только в
            # общем потолке max_cycles. Пишем отдельную причину в журнал,
            # чтобы такие сигналы не растворялись среди обычных limit.
            self._note_unknown_source(source_raw)

        # ── Paper-источник: журналируем, но не выставляем ордера ──────────
        # midcap временно переведён в shadow: сигналы и would_filter нужны
        # для статистики, а реальные входы идут только от dmi5.
        if source in getattr(self, "paper_sources", set()):
            if sig_id not in self.processed:
                would_filter, shadow = self._shadow_fields(sig)
                self.journal.write(
                    "signal_paper", signal_id=sig_id, symbol=symbol,
                    side=side, source=source, source_raw=source_raw,
                    signal_price=_f(sig.get("price")),
                    ts_signal=int(sig.get("ts") or recv_ts),
                    received_ts=recv_ts,
                    would_filter=would_filter, shadow_filter=shadow)
                logger.info("сигнал %s %s %s: paper (%s), ордер не выставляется",
                            symbol, side, sig_id, source)
                self._mark_processed(sig_id)
            return

        max_age = self._max_age_for(source)
        if max_age > 0:
            # Порог возраста: сигнал устарел, если с ЗАКРЫТИЯ его M1-свечи
            # прошло больше max_age секунд (sig.ts — время открытия, сигнал
            # появляется на закрытии, т.е. sig.ts + 60 с).
            sig_ts = int(sig.get("ts") or 0)
            if sig_ts:
                age_ms = recv_ts - (sig_ts + SIGNAL_BAR_AGE_MS)
                # Отрицательный возраст = рассинхрон часов (сигнал из будущего),
                # не блокируем вход — только логгируем для отладки.
                if age_ms > 0 and age_ms > max_age * 1000:
                    self._reject(sig_id, "stale", symbol=symbol,
                                 reject_reason="signal_stale",
                                 signal_age_sec=round(age_ms / 1000, 1),
                                 age_ms=age_ms,
                                 max_age_sec=max_age,
                                 source=source)
                    return
        # ── Риск-гард: пауза после стопов ─────────────────────────────────
        now_ms = int(time.time() * 1000)
        if self.risk_paused_until and now_ms < self.risk_paused_until:
            self._reject(sig_id, "entry_blocked", symbol=symbol,
                         reject_reason="risk_pause",
                         paused_until=self.risk_paused_until,
                         remaining_ms=self.risk_paused_until - now_ms,
                         consecutive_stops=self.risk_consecutive_stops)
            return
        # ── Риск-гард: дневной лимит убытка ───────────────────────────────
        self._risk_reset_if_new_day(now_ms)
        if (self.risk_max_daily_loss_usdt > 0
                and self.risk_daily_pnl_usdt <= -self.risk_max_daily_loss_usdt):
            self._reject(sig_id, "entry_blocked", symbol=symbol,
                         reject_reason="daily_loss_limit",
                         daily_pnl_usdt=round(self.risk_daily_pnl_usdt, 4),
                         limit_usdt=self.risk_max_daily_loss_usdt)
            return
        # Дневной лимит убытка по конкретному символу.
        symbol_limit = getattr(
            self, "risk_max_daily_loss_per_symbol_usdt", 0.0)
        symbol_pnl_map = getattr(self, "risk_symbol_daily_pnl", {}) or {}
        symbol_pnl = symbol_pnl_map.get(symbol, 0.0)
        if symbol_limit > 0 and symbol_pnl <= -symbol_limit:
            self._reject(sig_id, "entry_blocked", symbol=symbol,
                         reject_reason="symbol_daily_loss_limit",
                         symbol_daily_pnl_usdt=round(symbol_pnl, 4),
                         limit_usdt=symbol_limit,
                         reset_hour=self.risk_day_reset_utc_hour)
            return
        if sig_id in self.processed:
            self._reject(sig_id, "duplicate", symbol=symbol)
            return
        if any(c.get("symbol") == symbol and not c.get("closed")
               for c in self.cycles.values()):
            self._reject(sig_id, "limit", symbol=symbol,
                         reason_detail="по символу уже открыт цикл")
            return
        open_n = sum(1 for c in self.cycles.values() if not c.get("closed"))
        if open_n >= self.bp.max_cycles:
            if source == "unknown":
                detail = (f"источник не распознан ({source_raw or '<пусто>'}), "
                          f"открыто циклов {open_n} >= max {self.bp.max_cycles}")
            else:
                detail = (f"открыто циклов {open_n} >= max "
                          f"{self.bp.max_cycles}")
            self._reject(sig_id, "limit", symbol=symbol,
                         reason_detail=detail,
                         limit_kind="total", source=source,
                         source_raw=source_raw, open_cycles=open_n,
                         max_cycles=self.bp.max_cycles,
                         unknown_source=(source == "unknown"))
            return
        # Лимит на источник: один скринер не должен занимать все слоты.
        src_limit = int(self.max_cycles_per_source.get(source) or 0)
        if src_limit > 0:
            open_src = sum(1 for c in self.cycles.values()
                           if not c.get("closed")
                           and self._classify_source(c)[0] == source)
            if open_src >= src_limit:
                self._reject(sig_id, "limit", symbol=symbol,
                             reason_detail=f"источник {source}: открыто "
                                           f"{open_src} >= лимит {src_limit}",
                             limit_kind="per_source", source=source,
                             source_raw=source_raw,
                             open_cycles=open_src, max_cycles=src_limit)
                return
        # ── Делистинг: та же проверка, что в скринере, но перед входом ──
        delist = self._delisting_reason(symbol)
        if delist:
            self._reject(sig_id, "exchange_limits", symbol=symbol,
                         reject_reason="delisting",
                         reason_detail=f"символ снят с торгов ({delist})",
                         source=source)
            return
        # ── Слепота API: не открываем цикл, который не сможем сопроводить ──
        # Если мониторинг не отвечает дольше blind_block_sec, вход запрещён:
        # иначе позиция откроется, а бот её не увидит (сироты BARD/KGEN 13.11).
        blind_sec = self._api_blind_secs()
        if self.blind_block_sec > 0 and blind_sec >= self.blind_block_sec:
            self._reject(sig_id, "exchange_limits", symbol=symbol,
                         reject_reason="api_blind",
                         reason_detail=f"мониторинг недоступен "
                                       f"{blind_sec:.0f} с >= "
                                       f"{self.blind_block_sec:.0f} с — "
                                       f"вход без сопровождения запрещён",
                         blind_sec=round(blind_sec, 1),
                         blind_block_sec=self.blind_block_sec,
                         source=source)
            return

        notional = planned_ladder_notional(self.p)
        if self.p.max_notional_usdt and notional > self.p.max_notional_usdt:
            self._reject(sig_id, "exchange_limits", symbol=symbol,
                         reason_detail=f"номинал лестницы {notional:.1f} > лимит "
                                       f"{self.p.max_notional_usdt}")
            return

        pt = self._testnet_price(symbol)
        # ── защита от замороженного стакана testnet (OPGUSDT: 628 vs 0.10) ──
        # Жесткая валидация цены venue относительно цены сигнала (mainnet)
        div_reason = _price_divergence_reason(
            _f(sig.get("price")), pt, threshold=5.0)
        if div_reason:
            self._reject(sig_id, "exchange_limits", symbol=symbol,
                         reason_detail=div_reason)
            return
        # Ранняя проверка лота по текущей цене (до открытия цикла):
        # если у инструмента min_qty*price аномален — отклонить сразу,
        # не дожидаясь расчёта qty в _open_cycle.
        if pt and pt > 0:
            try:
                pre_info = self._instrument(symbol)
                if pre_info is not None:
                    pre_anomaly = _validate_instrument_size(
                        pre_info, pt, self.p.entry_usdt)
                    if pre_anomaly:
                        self._reject(sig_id, "exchange_limits", symbol=symbol,
                                     reason_detail=pre_anomaly)
                        return
            except Exception:
                pass  # инструмент недоступен — проверим в _open_cycle

        would_filter, shadow = self._shadow_fields(sig)
        self.journal.write("signal_received", signal_id=sig_id, symbol=symbol,
                           price_mainnet=sig.get("price"),
                           price_venue=sig.get("price_venue") or "bybit_mainnet",
                           price_testnet=pt,
                           ts_signal=int(sig.get("ts") or recv_ts),
                           would_filter=would_filter, shadow_filter=shadow)
        logger.info("сигнал %s %s %s (testnet=%.6g)",
                    symbol, side, sig_id, pt or 0.0)
        self._mark_processed(sig_id)
        self._open_cycle(sig, recv_ts)

    def _reject(self, sig_id: str, reason: str, symbol: str = "", **extra: Any) -> None:
        if symbol and extra.get("error"):
            denylist_if_untradable(symbol, str(extra["error"]))
        self._mark_processed(sig_id)
        self.journal.write("signal_rejected", signal_id=sig_id, symbol=symbol,
                           reason=reason, **extra)
        logger.info("сигнал %s отклонён: %s%s", sig_id, reason,
                    f" ({extra.get('reason_detail')})" if extra.get("reason_detail") else "")

    def _api_blind_secs(self) -> float:
        """Сколько секунд контур мониторинга в деградации (0 — всё в порядке).

        У paper-клиента счётчика нет — считаем, что всё в порядке.

        Флаг деградации снимается только успешным вызовом контура. Пока
        открытых циклов нет, вызовов нет — и флаг может «залипнуть» на часы
        (15.11: один сбой в 22:04 заблокировал входы до утра). Поэтому перед
        блокировкой подтверждаем слепоту живой пробой, не чаще
        blind_probe_sec: успешная проба снимает флаг.
        """
        fn = getattr(self.client, "degraded_secs", None)
        if not callable(fn):
            return 0.0
        try:
            secs = float(fn("monitor"))
        except Exception:  # noqa: BLE001 — сторож не должен ломать вход
            return 0.0
        if secs < self.blind_block_sec or self.blind_block_sec <= 0:
            return secs
        probe = getattr(self.client, "monitor_alive", None)
        if not callable(probe) or self.blind_probe_sec <= 0:
            return secs
        now = time.monotonic()
        if now < self._blind_probe_at:
            return secs
        self._blind_probe_at = now + self.blind_probe_sec
        try:
            if probe():
                return 0.0
        except Exception:  # noqa: BLE001
            pass
        return secs

    def _max_age_for(self, source: str) -> int:
        """Порог возраста сигнала для источника, секунд (0 — не проверять).

        Нет записи для источника → fallback self.max_signal_age.
        """
        v = self.max_signal_age_per_source.get(source)
        if v is not None:
            return int(v)
        return int(self.max_signal_age or 0)

    def _classify_source(self, sig: dict) -> tuple[str, str]:
        """(нормализованный источник, сырое значение).

        Источники, которых нет ни в конфиге, ни в дефолтах, помечаются
        "unknown": своей квоты у них нет, они идут только в общий потолок.
        """
        raw = signal_source_raw(sig)
        src = signal_source(sig)
        if src not in self._known_sources:
            return "unknown", raw or src
        return src, raw

    @staticmethod
    def _shadow_fields(sig: dict) -> tuple[Any, Any]:
        """(would_filter, детали shadow-фильтра) из payload сигнала."""
        details = sig.get("shadow_filter")
        if details is None:
            diag = sig.get("diagnostics")
            if isinstance(diag, dict):
                details = diag.get("shadow_filter")
        return sig.get("would_filter"), details

    def _note_unknown_source(self, raw: str) -> None:
        """Отметить сигнал с нераспознанным источником (один раз на значение).

        Квоты у такого источника нет: он занимает только общий слот
        max_cycles. Событие source_unknown в журнале нужно, чтобы причина
        отказов «limit» была видна отдельно от обычных лимитов.
        """
        key = raw or "<пусто>"
        if key in self._unknown_sources_logged:
            return
        self._unknown_sources_logged.add(key)
        logger.warning("источник сигнала не распознан: %r — такие сигналы "
                       "идут только в общий потолок max_cycles=%d",
                       key, self.bp.max_cycles)
        try:
            self.journal.write("source_unknown", source=raw or "",
                               reason_detail="источник не сконфигурирован в "
                                             "bot.max_cycles_per_source",
                               limit_kind="total",
                               max_cycles=self.bp.max_cycles)
        except Exception as e:  # noqa: BLE001 — журнал не должен ронять бота
            logger.debug("source_unknown: запись не удалась: %s", e)

    def _mark_processed(self, sig_id: str) -> None:
        self.processed.add(sig_id)
        if len(self.processed) > 1000:
            self.processed = set(list(self.processed)[-1000:])

    # ── открытие цикла ────────────────────────────────────────────────────────

    def _testnet_price(self, symbol: str) -> float | None:
        """Текущая цена символа с коротким кэшем (PRICE_CACHE_TTL_SEC).

        Раньше здесь был кэш без срока жизни: цена запоминалась при первом
        упоминании символа и больше не обновлялась, пока жив процесс. Размер
        входа (`entry_usdt / ref`) считался от неё, поэтому по подорожавшим
        монетам бот входил больше плана — наблюдалось 46 USDT вместо 20.
        """
        now = time.monotonic()
        hit = self._last_prices.get(symbol)
        if hit and (now - hit[1]) < PRICE_CACHE_TTL_SEC:
            return hit[0]
        try:
            t = self.client.ticker(symbol)
            if t:
                p = _f(t.get("lastPrice") or t.get("markPrice"))
                if p > 0:
                    self._last_prices[symbol] = (p, now)
                    return p
        except Exception as e:
            logger.warning("нет тикера %s: %s", symbol, e)
        return None

    def _delisting_reason(self, symbol: str) -> str | None:
        """Причина, по которой символ уже не торгуется (делистинг/поставка).

        Дублирует проверку скринера (live_screener_midcap.refresh_tradability)
        на стороне бота: пул скринера обновляется раз в 30 мин, а сигнал может
        прийти по символу, который уже снят с торгов. Работает для всех
        источников — проверка стоит перед открытием цикла.
        Возвращает None, если метаданных нет или символ в порядке.
        """
        info = self._instrument(symbol)
        if info is None:
            return None  # нет данных — решает биржа (её отказ уйдёт в denylist)
        if info.status and info.status != "Trading":
            return f"status={info.status}"
        if info.delivery_time and int(info.delivery_time) > int(time.time() * 1000):
            return f"deliveryTime={info.delivery_time}"
        return None

    def _instrument(self, symbol: str) -> InstrumentInfo | None:
        info = self._instruments.get(symbol)
        if info is not None:
            return info
        try:
            rows = self.client.instruments(symbol)
            info = _parse_instrument(rows[0]) if rows else None
            if info and info.symbol == symbol:
                self._instruments[symbol] = info
                return info
        except Exception as e:
            self._api_error("instruments",
                            symbol=symbol, error=str(e))
        return None

    def _apply_leverage(self, symbol: str) -> None:
        try:
            self.client.set_leverage(symbol, self.p.leverage)
        except BybitApiError as e:
            if e.ret_code != 110043:
                raise
            # Плечо уже такое (напр. стейт потерян после рестарта): успех.
            self.journal.write("leverage_already_set", symbol=symbol,
                               leverage=self.p.leverage, ret_code=110043)
            logger.info("плечо %s уже %s (110043) — продолжаем",
                        symbol, self.p.leverage)
        logger.info("плечо %s → %s", symbol, self.p.leverage)

    @staticmethod
    def _entry_slippage_pct(side: str, signal_price: float,
                            venue_price: float) -> float:
        """Невыгодное отклонение venue-цены от сигнала, %.

        Положительное значение = вход хуже сигнала (Buy дороже, Sell дешевле).
        Отрицательное = рынок дал лучшую цену, такой вход не блокируем.
        """
        if signal_price <= 0 or venue_price <= 0:
            return 0.0
        if side == "Buy":
            return (venue_price - signal_price) / signal_price * 100.0
        return (signal_price - venue_price) / signal_price * 100.0

    def _open_cycle(self, sig: dict, recv_ts: int) -> None:
        symbol = str(sig["symbol"])
        side = str(sig["side"])
        sig_id = str(sig["signal_id"])
        now = int(time.time() * 1000)
        pt = self._testnet_price(symbol)
        sig_price = _f(sig.get("price"))
        ref = pt or sig_price
        if ref <= 0:
            self._reject(sig_id, "error", symbol=symbol,
                         reason_detail="нет цены для расчёта размера входа")
            return
        # ── лимит проскальзывания до входа: не догоняем уже ушедшую цену ──
        slippage_limit = getattr(self, "max_entry_slippage_pct", 0.0)
        if slippage_limit > 0 and pt is not None and sig_price > 0:
            slip = self._entry_slippage_pct(side, sig_price, pt)
            if slip > slippage_limit:
                self._reject(
                    sig_id, "entry_blocked", symbol=symbol,
                    reject_reason="entry_slippage",
                    signal_price=sig_price, venue_price=pt,
                    slippage_pct=round(slip, 4),
                    limit_pct=slippage_limit)
                return
        info = self._instrument(symbol)
        if info is None:
            self._reject(sig_id, "exchange_limits", symbol=symbol,
                         reason_detail="инструмент не найден на Testnet")
            return
        if self.p.leverage > info.max_leverage:
            self._reject(sig_id, "exchange_limits", symbol=symbol,
                         reason_detail=f"плечо {self.p.leverage} > max "
                                       f"{info.max_leverage}")
            return
        # ── жёсткая валидация лота относительно текущей цены (1114/906) ──
        # Проверка расхождения цен повторно (на случай прямого вызова _open_cycle)
        div_reason = _price_divergence_reason(sig_price, ref if pt else None, threshold=5.0)
        # Если ref взят из signal_price (pt отсутствует), сравнение не нужно
        if pt is not None:
            # pt уже в ref, но проверяем именно pt vs signal
            div_reason = _price_divergence_reason(sig_price, pt, threshold=5.0)
            if div_reason:
                self._reject(sig_id, "exchange_limits", symbol=symbol,
                             reason_detail=div_reason)
                return
        anomaly = _validate_instrument_size(info, ref, self.p.entry_usdt)
        if anomaly:
            self._reject(sig_id, "exchange_limits", symbol=symbol,
                         reason_detail=anomaly)
            return

        qty = quantize_qty(self.p.entry_usdt / ref, info.qty_step)
        if qty < info.min_qty:
            qty = quantize_qty(info.min_qty, info.qty_step)
        if qty <= 0:
            qty = info.min_qty
        if info.max_order_qty and qty > info.max_order_qty:
            qty = info.max_order_qty
        if info.max_notional and qty * ref > info.max_notional:
            qty = quantize_qty(info.max_notional / ref, info.qty_step)
        if qty <= 0:
            self._reject(sig_id, "exchange_limits", symbol=symbol,
                         reason_detail="размер входа после ограничений равен нулю")
            return

        try:
            self._apply_leverage(symbol)
        except Exception as e:
            self._reject(sig_id, "error", symbol=symbol, error=str(e))
            return

        base = _link(sig_id)
        c: dict[str, Any] = {
            "cycle_id": sig_id,
            "signal_id": sig_id,
            "symbol": symbol,
            "side": side,
            "natr": _diag_float(sig, "natr"),
            "adx_at_entry": _diag_float(sig, "adx"),
            "vol_ratio_at_entry": _f(sig.get("volume_ratio")),
            "would_filter": sig.get("would_filter"),
            "shadow_filter": self._shadow_fields(sig)[1],
            "open_ts": recv_ts,
            "signal_ts": int(sig.get("ts") or recv_ts),
            "signal_price": _f(sig.get("price") or ref),
            "price_testnet": pt or ref,
            "qty": 0.0,
            "avg_entry": 0.0,
            "docups": 0,
            "fee": 0.0,
            "last_fill_price": ref,
            "qty_step": info.qty_step,
            "tick_size": info.tick_size,
            "min_qty": info.min_qty,
            "base_link": base,
            "links": {},
            "fills": {},
            "tp_seq": 0,
            "tp_link": None,
            "tp_price": None,
            "so_seq": 0,
            "so_link": None,
            "so_price": None,
            "so_qty": None,
            "stop_level": None,
            "trail_active": False,
            "trail_peak": None,
            "closed": False,
        }
        plan = self._build_stop_plan(c, ref, qty)
        if plan is not None and not plan["stop_beyond_last"]:
            self.journal.write(
                "stop_plan_rejected", signal_id=sig_id, symbol=symbol,
                side=side, entry_price=ref, stop_level=plan["stop_level"],
                last_level=plan["last_level"], stop_pct=plan["stop_pct"],
                step_pct=plan["step_pct"])
            self._reject(sig_id, "risk_limit", symbol=symbol,
                         reason_detail=(
                             f"стоп {plan['stop_level']:.8g} не дальше "
                             f"последнего уровня лестницы "
                             f"{plan['last_level']:.8g}"))
            return
        c["stop_plan"] = plan
        self.cycles[sig_id] = c

        entry_link = base
        if self.entry_maker_enabled and self.entry_maker_timeout_sec > 0:
            # Лимитный вход: PostOnly по цене сигнала. Не исполнилось за
            # таймаут — сигнал пропускается, маркет не догоняем (CHANGES.md,
            # предрегистрация 2026-12-04). Филл ловит _drive_pending_entries в
            # такте опроса сигналов, чтобы не блокировать монитор циклов.
            try:
                self._place_entry_limit(c, side=side, qty=qty, price=ref,
                                        link=entry_link)
            except Exception as e:  # noqa: BLE001 — PostOnly отвергнут и т.п.
                logger.error("лимитный вход %s не выставлен: %s", symbol, e)
                denylist_if_untradable(symbol, e)
                self.journal.write("signal_rejected", signal_id=sig_id,
                                   symbol=symbol, reason="entry_limit_rejected",
                                   error=str(e))
                self.cycles.pop(sig_id, None)
                self._save_state()
            return
        try:
            self._place(c, side=side, order_type="Market", qty=qty, price=None,
                        reduce_only=False, tif="IOC", role="entry",
                        link=entry_link)
            order = self._wait_fill(c, entry_link, self.bp.fill_timeout_ms)
            cum = _f(order.get("cumExecQty", 0)) if order else 0.0
            if order is None or cum <= 0 or order.get("orderStatus") == "Rejected":
                if self._adopt_exchange_position(c, entry_link, order, now):
                    return
                raise BybitOrderError(
                    f"вход не исполнился: {order.get('orderStatus') if order else 'нет ордера'}")
            price = _f(order.get("avgPrice") or order.get("price") or ref)
            fee = _f(order.get("cumExecFee", 0))
            self._on_fill(c, entry_link, "entry", cum, price, fee, now, order)
            c["fills"][entry_link] = cum      # вход исполнен — монитор не повторяет
            c["links"].pop(entry_link, None)
        except Exception as e:
            # Ордер мог быть принят биржей, а ответ потерян (таймаут/обрыв):
            # пока по символу есть позиция — сигнал не реджектим, принимаем её.
            if self._adopt_exchange_position(c, entry_link, None, now):
                return
            logger.error("вход %s не исполнен: %s", symbol, e)
            denylist_if_untradable(symbol, e)
            self.journal.write("signal_rejected", signal_id=sig_id,
                               symbol=symbol, reason="error", error=str(e))
            self.cycles.pop(sig_id, None)
            self._save_state()

    def _adopt_exchange_position(self, c: dict, link: str,
                                 order: dict | None, now: int) -> bool:
        """Ордер не найден, но позиция на бирже есть — принять её в цикл.

        Гарантия: сигнал никогда не реджектится, если по символу открыта
        позиция. qty/avg берём с биржи, TP/стоп/DCA ставит _on_fill.
        """
        try:
            pos = self.client.get_position(c["symbol"])
        except Exception as e:  # noqa: BLE001 — не терять сигнал из-за сверки
            self._api_error("adopt_position",
                            symbol=c["symbol"], error=str(e))
            return False
        if not pos:
            return False
        qty = _f(pos.get("size") or pos.get("qty"))
        price = _f(pos.get("avgPrice"))
        if qty <= 0 or price <= 0:
            return False
        pos_side = str(pos.get("side") or "")
        if pos_side in ("Buy", "Sell"):
            c["side"] = pos_side
        fee = _f((order or {}).get("cumExecFee", 0))
        self.journal.write("position_adopted", signal_id=c["signal_id"],
                           cycle_id=c["cycle_id"], symbol=c["symbol"],
                           side=c["side"], qty=qty, avg_price=price)
        logger.warning("вход %s не подтверждён ордером — принимаю позицию "
                       "с биржи: %s x%.6g @%.6g",
                       c["symbol"], c["side"], qty, price)
        try:
            self._on_fill(c, link, "entry", qty, price, fee, now, order or {})
        except Exception as e:  # noqa: BLE001 — позиция уже на бирже
            self._api_error("adopt_on_fill",
                            symbol=c["symbol"], error=str(e))
            logger.error("принятая позиция %s: пост-обработка неполна: %s",
                         c["symbol"], e)
            self._sync_exchange_stop(c)
        c["fills"][link] = qty
        c["links"].pop(link, None)
        return True

    # ── размещение ордеров ────────────────────────────────────────────────────

    def _place(self, c: dict, *, side: str, order_type: str, qty: float,
               price: float | None, reduce_only: bool, tif: str, role: str,
               link: str) -> dict:
        try:
            order = self.client.create_order(
                symbol=c["symbol"], side=side, order_type=order_type, qty=qty,
                price=price, reduce_only=reduce_only, time_in_force=tif,
                order_link_id=link)
        except BybitApiError as e:
            if e.ret_code == 110072:
                # Ордер с таким orderLinkId уже существует на бирже
                # (например, после сетевого сбоя при предыдущей попытке).
                # Пробуем найти его через order_history или get_order;
                # если найден и исполнен — продолжаем цикл как с открытым
                # ордером, а не отвергаем сигнал.
                existing = self._order_history_once(c, order_link_id=link)
                if not existing:
                    existing = self.client.get_order(c["symbol"], link)
                if existing and _f(existing.get("cumExecQty", 0)) > 0:
                    logger.info("ордер %s уже исполнен на бирже "
                                "(110072 duplicate)", link)
                    return existing
                # Ордер есть на бирже, но не исполнен — отвергаем сигнал,
                # т.к. не можем гарантировать его состояние.
                if existing:
                    logger.warning("ордер %s существует на бирже, но не "
                                   "исполнен (110072)", link)
                raise
            raise
        c["links"][link] = {"role": role, "side": side, "qty": qty,
                            "price": price, "reduce_only": reduce_only,
                            "order_id": (order or {}).get("orderId")}
        c["fills"][link] = 0.0
        return order

    def _wait_fill(self, c: dict, link: str, timeout_ms: int) -> dict | None:
        deadline = time.time() + timeout_ms / 1000.0
        last: dict | None = None
        order_id = (c["links"].get(link) or {}).get("order_id")
        while time.time() < deadline:
            try:
                order = self.client.get_order(c["symbol"], link,
                                              order_id=order_id)
            except Exception as e:
                self._api_error("get_order",
                                symbol=c["symbol"], link=link, error=str(e))
                order = None
            if order is not None:
                last = order
                status = order.get("orderStatus", "")
                if status in ("Filled", "PartiallyFilled", "Rejected",
                              "Cancelled", "Expired"):
                    return order
            time.sleep(0.4)
        return last

    def _place_entry_limit(self, c: dict, *, side: str, qty: float,
                           price: float, link: str) -> None:
        """PostOnly-лимитка по цене сигнала вместо маркета (вход).

        Цена не подрезается под стакан: если сигнальная цена уже пересекла
        встречную, биржа отвергнет PostOnly — это штатный сценарий, сигнал
        пропускается (CHANGES.md, предрегистрация 2026-12-04). Ждём филл
        неблокирующе: опрос делает _drive_pending_entries в такте сигналов.
        """
        px = quantize_price(_f(price), c["tick_size"])
        if px <= 0:
            raise BybitOrderError("нет цены для лимитного входа")
        self._place(c, side=side, order_type="Limit", qty=qty, price=px,
                    reduce_only=False, tif="PostOnly", role="entry",
                    link=link)
        c["entry_pending"] = {
            "link": link,
            "price": px,
            "qty": qty,
            "deadline": time.time() + self.entry_maker_timeout_sec,
        }
        self.journal.write(
            "entry_limit_placed", signal_id=c["signal_id"],
            cycle_id=c["cycle_id"], symbol=c["symbol"], side=side,
            qty=qty, price=px, expected_price=c["price_testnet"],
            timeout_sec=self.entry_maker_timeout_sec)
        logger.info("лимитный вход %s %s x%.6g @%.8g (PostOnly, %.0f с)",
                    c["symbol"], side, qty, px, self.entry_maker_timeout_sec)

    def _drive_pending_entries(self) -> None:
        """Один шаг лимитных входов: филл, частичный филл, таймаут.

        Полный филл и частичный филл обрабатываются одинаково: остаток
        снимается, цикл открывается на фактически исполненный объём.
        Нет филла за таймаут — ордер снимается, сигнал пропускается
        (в маркет не догоняем).
        """
        for c in list(self.cycles.values()):
            st = c.get("entry_pending")
            if not st or c.get("closed"):
                continue
            link = str(st.get("link") or "")
            if not link:
                c.pop("entry_pending", None)
                continue
            order_id = (c["links"].get(link) or {}).get("order_id")
            try:
                order = self.client.get_order(c["symbol"], link,
                                              order_id=order_id)
            except Exception as e:  # noqa: BLE001 — повторим на следующем такте
                self._api_error("entry_get_order", symbol=c["symbol"],
                                link=link, error=str(e))
                continue
            status = str((order or {}).get("orderStatus") or "")
            cum = _f((order or {}).get("cumExecQty", 0))
            expired = time.time() >= _f(st.get("deadline"))
            if cum > 0:
                self._finalize_entry_fill(c, link, cum)
                continue
            if status in ("Cancelled", "Rejected", "Expired") or expired \
                    or order is None:
                self._abandon_entry(c, link, status or "timeout")

    def _finalize_entry_fill(self, c: dict, link: str, cum: float) -> None:
        """Снять остаток лимитки и открыть цикл на исполненный объём."""
        try:
            self.client.cancel_order(c["symbol"], link)
        except Exception as e:  # noqa: BLE001 — 110001 = уже не активен
            if "110001" not in str(e):
                self._api_error("entry_cancel", symbol=c["symbol"],
                                link=link, error=str(e))
        order = None
        try:
            order = self.client.get_order(
                c["symbol"], link,
                order_id=(c["links"].get(link) or {}).get("order_id"))
        except Exception as e:  # noqa: BLE001 — возьмём cum из опроса
            self._api_error("entry_get_final", symbol=c["symbol"],
                            link=link, error=str(e))
        if order is not None:
            cum = max(cum, _f(order.get("cumExecQty", 0)))
        limit_px = 0.0
        c["links"].pop(link, None)
        c["fills"].pop(link, None)
        pending = c.pop("entry_pending", None) or {}
        limit_px = _f(pending.get("price"))
        now = int(time.time() * 1000)
        price = _f((order or {}).get("avgPrice")
                   or (order or {}).get("price") or limit_px
                   or c["price_testnet"])
        fee = _f((order or {}).get("cumExecFee", 0))
        try:
            self._on_fill(c, link, "entry", cum, price, fee, now,
                          order or {})
        except Exception as e:  # noqa: BLE001 — филл уже на бирже
            self._api_error("on_fill", symbol=c["symbol"], link=link,
                            role="entry", error=str(e))
            logger.error("вход %s исполнен, но пост-обработка неполна: %s",
                         c["symbol"], e)
        c["fills"][link] = cum
        c["links"].pop(link, None)
        self.journal.write(
            "entry_limit_filled", signal_id=c["signal_id"],
            cycle_id=c["cycle_id"], symbol=c["symbol"], side=c["side"],
            qty=cum, price=round(price, 8),
            order_qty=_f((order or {}).get("qty") or 0),
            partial=cum < _f((order or {}).get("qty") or cum),
            status=str((order or {}).get("orderStatus") or ""))
        self._save_state()

    def _abandon_entry(self, c: dict, link: str, why: str) -> None:
        """Снять неисполненную лимитку и отклонить сигнал (без маркета)."""
        try:
            self.client.cancel_order(c["symbol"], link)
        except Exception as e:  # noqa: BLE001 — 110001 = уже не активен
            if "110001" not in str(e):
                self._api_error("entry_cancel", symbol=c["symbol"],
                                link=link, error=str(e))
        c["links"].pop(link, None)
        c["fills"].pop(link, None)
        c.pop("entry_pending", None)
        self.cycles.pop(c["cycle_id"], None)
        reason = "entry_unfilled" if why in ("timeout", "Cancelled",
                                             "Expired", "New", "") else \
            "entry_limit_rejected"
        self.journal.write(
            "signal_rejected", signal_id=c["signal_id"],
            symbol=c["symbol"], reason=reason,
            reject_reason=reason, order_status=why,
            entry_price=_f(c.get("price_testnet")))
        logger.info("лимитный вход %s не исполнен (%s) — сигнал пропущен",
                    c["symbol"], why)
        self._save_state()

    def _safe_cancel(self, c: dict, link: str) -> None:
        c["links"].pop(link, None)
        c["fills"].pop(link, None)
        try:
            self.client.cancel_order(c["symbol"], link)
        except Exception as e:
            if "110001" in str(e):
                logger.info("cancel_order %s %s: 110001 (уже исполнен или слишком поздно) — игнорируем",
                            c["symbol"], link)
            else:
                self._api_error("cancel_order",
                                symbol=c["symbol"], link=link, error=str(e))

    def _place_tp(self, c: dict, price: float) -> None:
        tp_side = "Sell" if c["side"] == "Buy" else "Buy"
        if c["tp_link"]:
            self._safe_cancel(c, c["tp_link"])
            c["tp_link"] = None
        c["tp_seq"] += 1
        link = _link(c["signal_id"], f"_tp{c['tp_seq']}")
        self._place(c, side=tp_side, order_type="Limit", qty=c["qty"],
                    price=price, reduce_only=True, tif="GTC", role="tp",
                    link=link)
        c["tp_link"] = link
        c["tp_price"] = price
        logger.info("TP %s → %.6g", c["symbol"], price)

    def _place_dca(self, c: dict, price: float, qty: float) -> None:
        c["so_seq"] += 1
        link = _link(c["signal_id"], f"_so{c['so_seq']}")
        self._place(c, side=c["side"], order_type="Limit", qty=qty,
                    price=price, reduce_only=False, tif="GTC", role="dca",
                    link=link)
        c["so_link"] = link
        c["so_price"] = price
        c["so_qty"] = qty
        logger.info("докупка %s #%d → %.6g x%.6g", c["symbol"],
                    c["so_seq"], price, qty)

    def _max_docups_for(self, c: dict) -> int:
        """Число докупок для цикла: у шортов может быть 0 (флаг конфига)."""
        if c.get("side") == "Sell" \
                and not getattr(self, "short_dca_enabled", True):
            return 0
        return max(0, int(self.p.max_docups))

    def _stop_level_for(self, c: dict) -> float | None:
        stop_pct = effective_stop_pct(self.p, c.get("natr"))
        if not stop_pct:
            return None
        base = _f(c.get("stop_avg_entry")) or _f(c.get("avg_entry"))
        if base <= 0:
            return None
        factor = 1 - stop_pct / 100 if c["side"] == "Buy" else 1 + stop_pct / 100
        return base * factor

    def _build_stop_plan(self, c: dict, entry_price: float,
                         entry_qty: float) -> dict | None:
        """Стоп от worst-case средней после всей лестницы DCA.

        Средняя считается при условии, что заполнятся вход и все докупки
        по плановым уровням. Стоп ставится один раз и после DCA не
        пересчитывается. Если стоп не дальше последнего уровня лестницы,
        вход отклоняется: иначе докупка сама пробьёт защиту.
        """
        p = self.p
        stop_pct = effective_stop_pct(p, c.get("natr"))
        if not stop_pct or entry_price <= 0 or entry_qty <= 0:
            return None
        step_pct = effective_step_pct(p, c.get("natr"))
        total_qty = entry_qty
        total_notional = entry_price * entry_qty
        last_level = entry_price
        levels: list[float] = []
        for k in range(1, self._max_docups_for(c) + 1):
            last_level = last_level * (
                1 - step_pct / 100 if c["side"] == "Buy"
                else 1 + step_pct / 100)
            qty = quantize_qty(
                p.entry_usdt * p.multiplier ** k / last_level,
                c.get("qty_step") or 0.0)
            if qty < _f(c.get("min_qty")):
                qty = _f(c.get("min_qty"))
            if qty <= 0:
                continue
            levels.append(last_level)
            total_qty += qty
            total_notional += last_level * qty
        worst_avg = total_notional / total_qty
        stop = worst_avg * (
            1 - stop_pct / 100 if c["side"] == "Buy"
            else 1 + stop_pct / 100)
        beyond = (stop < last_level if c["side"] == "Buy"
                  else stop > last_level)
        return {
            "worst_avg": worst_avg,
            "stop_level": stop,
            "last_level": last_level,
            "levels": levels,
            "qty": total_qty,
            "notional": total_notional,
            "stop_pct": stop_pct,
            "step_pct": step_pct,
            "max_loss": abs(worst_avg - stop) * total_qty,
            "stop_beyond_last": beyond,
        }

    def _after_position_change(self, c: dict, now: int,
                               *, sync_stop: bool = True) -> None:
        p = self.p
        step_pct = effective_step_pct(p, c["natr"])
        tp_pct = rbot.take_profit_pct_at(p, c["docups"])  # type: ignore[attr-defined]
        tp = rbot.tp_price(c["avg_entry"], c["side"], tp_pct,  # type: ignore[attr-defined]
                           c["tick_size"])
        self._place_tp(c, tp)
        if c["docups"] < self._max_docups_for(c):
            next_level = c["last_fill_price"] * (
                1 - step_pct / 100 if c["side"] == "Buy" else 1 + step_pct / 100)
            qty = quantize_qty(
                p.entry_usdt * p.multiplier ** (c["docups"] + 1) / next_level,
                c["qty_step"])
            if qty < c["min_qty"]:
                qty = c["min_qty"]
            self._place_dca(c, next_level, qty)
        # Стоп выставлен на входе от worst-case средней всей лестницы.
        # Если сработала докупка и включён sl_after_dca_pct, стоп
        # подтягивается к фактической средней (только ужесточение).
        tightened = self._tighten_stop_after_dca(c)
        if sync_stop or tightened:
            self._sync_exchange_stop(c, rearm=tightened)

    def _tighten_stop_after_dca(self, c: dict) -> bool:
        """Подтянуть стоп после докупки к фактической средней входа.

        Правило включается только на уровнях >= 1 (первая докупка уже
        заполнена) и только при ``dca.sl_after_dca_pct > 0``. Новый уровень =
        avg_entry ± pct. Применяется лишь если он ближе к цене, чем текущий
        (для Buy выше, для Sell ниже), и гарантированно остаётся по
        безопасную сторону от последнего филла — иначе стоп сработал бы
        мгновенно на текущей цене.
        """
        pct = _f(getattr(self.p, "sl_after_dca_pct", 0.0))
        if pct <= 0 or int(c.get("docups") or 0) < 1:
            return False
        avg = _f(c.get("avg_entry"))
        if avg <= 0:
            return False
        side = c.get("side", "Buy")
        new = avg * (1 - pct / 100) if side == "Buy" else avg * (1 + pct / 100)
        tick = _f(c.get("tick_size"))
        if tick > 0:
            new = quantize_price(new, tick)
        if new <= 0:
            return False
        cur = _f(c.get("stop_level"))
        if cur > 0:
            if side == "Buy" and new <= cur:
                return False
            if side == "Sell" and new >= cur:
                return False
        last = _f(c.get("last_fill_price")) or avg
        if side == "Buy" and new >= last:
            return False
        if side == "Sell" and new <= last:
            return False
        c["stop_level"] = new
        c["stop_avg_entry"] = avg
        self.journal.write("stop_tightened_after_dca",
                           cycle_id=c.get("cycle_id"), symbol=c.get("symbol"),
                           side=side, docups=int(c.get("docups") or 0),
                           old_stop_level=cur or None, stop_level=new,
                           avg_price=round(avg, 8), stop_pct=pct)
        logger.info("стоп %s подтянут после докупки #%d: %.8g → %.8g "
                    "(%.2f%% от средней)", c.get("symbol"),
                    int(c.get("docups") or 0), cur, new, pct)
        return True

    def _apply_exchange_close(self, c: dict, actual: dict,
                              *, now: int | None = None) -> bool:
        """Применить авторитетное закрытие из closed-pnl (net уже с fee)."""
        net = actual.get("net")
        if net is None:
            return False
        qty = _f(actual.get("qty")) or _f(c.get("qty"))
        close_ts = int(actual.get("close_ts") or now or time.time() * 1000)
        hist = actual.get("history") or {}
        c["realized_pnl"] = net
        c["fee"] = 0.0
        c["pnl_source"] = "closed_pnl"
        c["qty"] = 0.0
        c["closed_qty"] = max(_f(c.get("closed_qty")), qty)
        c["exit_price"] = _f(actual.get("exit_price"))
        c["exit_ts"] = close_ts
        if actual.get("avg_entry"):
            c["avg_entry"] = _f(actual["avg_entry"])
        c["closing_order_id"] = actual.get("order_id") or ""
        c["trigger_price"] = _f(hist.get("triggerPrice")) or None
        c["trigger_type"] = str(hist.get("stopOrderType") or "") or None
        c["funding"] = self._funding_for_symbol(
            c, int(c.get("open_ts") or 0), close_ts)
        return True

    def _close_tp_from_exchange(self, c: dict, order: dict, price: float,
                                now: int, fee: float) -> bool:
        """TP-филл: PnL из closed-pnl по orderId закрывающего ордера."""
        oid = str((order or {}).get("orderId") or "")
        actual = self._fetch_exchange_exit(c, order_id=oid) if oid else None
        if not actual or not self._apply_exchange_close(c, actual, now=now):
            return False
        for link, o in list(c["links"].items()):
            if o["role"] in ("tp", "dca", "close_maker"):
                self._safe_cancel(c, link)
        c["close_reason"] = "take_profit"
        c["exit_ts"] = int(actual.get("close_ts") or now)
        hist = actual.get("history") or {}
        self.journal.write("order_filled", signal_id=c["signal_id"],
                           cycle_id=c["cycle_id"], symbol=c["symbol"],
                           role="close", mode="take_profit",
                           avg_fill_price=round(_f(c.get("exit_price")), 8),
                           qty_closed=_f(c.get("closed_qty")), qty_left=0,
                           estimated=False, price_source=actual.get("source"),
                           fee=round(_f(actual.get("fee")), 8),
                           side=c["side"], qty=_f(c.get("closed_qty")),
                           notional=_f(_f(c.get("closed_qty"))
                                       * _f(c.get("exit_price"))),
                           avg_price=c.get("avg_entry"),
                           stop_level=c.get("stop_level"),
                           trigger_price=_f(hist.get("triggerPrice")) or None,
                           trigger_type=str(hist.get("stopOrderType") or "")
                           or None,
                           funding=round(_f(c.get("funding")), 8),
                           ts_signal=c["signal_ts"], ts_confirmed=now)
        self._finalize_close(c, "take_profit")
        return True

    def _tp_filled_close(self, c: dict) -> bool:
        """TP-лимитка исполнилась, а локальный qty ещё > 0: закрыть как TP.

        Вызывается из _sync_position строго после сверки филлов — обычный
        путь (филл TP через _on_fill) сюда не доходит, только рассинхрон.
        """
        tp_link = c.get("tp_link")
        if not tp_link:
            return False
        try:
            o = self.client.get_order(c["symbol"], tp_link)
        except Exception:
            return False
        if not o or str(o.get("orderStatus")) != "Filled":
            return False
        if _f(o.get("cumExecQty")) <= 0:
            return False
        price = _f(o.get("avgPrice") or o.get("price"))
        fee = _f(o.get("cumExecFee"))
        now = int(time.time() * 1000)
        if not self._close_tp_from_exchange(c, o, price, now, fee):
            self._close(c, "take_profit", price, now, fee)
        return True

    def _verify_exchange_stop(self, c: dict, px: float) -> bool:
        """Проверить, что стоп реально стоит на бирже (через get_position).

        Bybit position.stopLoss должен совпадать с px (с допуском тика).
        """
        try:
            pos = self.client.get_position(c["symbol"])
        except Exception:
            return False
        if not pos:
            return False
        sl = _f(pos.get("stopLoss") or pos.get("stop_loss") or 0)
        if sl <= 0:
            return False
        tick = _f(c.get("tick_size"))
        if tick > 0:
            # допуск ±1 тик из-за квантования цены на бирже
            return abs(sl - px) <= tick
        return abs(sl - px) < 1e-9

    def _sync_exchange_stop(self, c: dict, *, rearm: bool = False) -> None:
        """Выставить/обновить биржевой stopLoss = stop_level.

        Страховка от смерти процесса: сработает на бирже, даже если бот мёртв.
        Ботовый hard_sl остаётся вторым контуром (paper, обрыв API).
        Если стоп уже по ту сторону mark — биржа такой отклонит, поэтому
        сразу закрываем ботом (_close_fast). После set_trading_stop проверяем,
        что стоп реально висит на позиции; при неудаче — повтор до N раз,
        затем закрытие по рынку и stop_rearm_failed.

        rearm — True если это повторная установка после DCA (тогда логируем
        stop_rearmed вместо stop_armed).
        """
        lvl = c.get("stop_level")
        if not lvl or _f(c.get("qty")) <= 0 or c.get("closed") or c.get("closing"):
            return
        px = quantize_price(_f(lvl), c["tick_size"])
        if px <= 0:
            return
        mark = self._stop_mark(c["symbol"])
        if mark > 0 and self._stop_breached(c["side"], mark, px):
            self._close_fast(c, "hard_sl")
            return
        # Установить стоп с верификацией и повторами.
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                resp = self.client.set_trading_stop(
                    c["symbol"], str(px), trigger="MarkPrice")
                # Верификация: стоп виден в позиции биржи?
                if self._verify_exchange_stop(c, px):
                    c["stop_price"] = px
                    c["stop_armed"] = True
                    kind = "stop_rearmed" if rearm else "stop_armed"
                    self.journal.write(kind, cycle_id=c["cycle_id"],
                                       symbol=c["symbol"], stop_price=px,
                                       stop_level=c.get("stop_level"),
                                       side=c["side"], qty=_f(c.get("qty")),
                                       notional=_f(c.get("qty")) * px,
                                       avg_price=c.get("avg_entry"),
                                       attempt=attempt,
                                       bybit_response=resp if resp is not None else {})
                    logger.info("стоп %s на бирже: %.8g (попытка %d, %s)",
                                c["symbol"], px, attempt,
                                "переустановлен" if rearm else "установлен")
                    return
                # Стоп не виден в позиции — повтор.
                logger.warning("стоп %s не подтверждён биржей, попытка %d/%d",
                               c["symbol"], attempt, max_attempts)
                time.sleep(0.5 * attempt)
            except Exception as e:  # noqa: BLE001
                # 34040 "not modified" — стоп уже стоит по нужной цене,
                # считаем успехом и верифицируем через get_position.
                if "34040" in str(e):
                    if self._verify_exchange_stop(c, px):
                        c["stop_price"] = px
                        c["stop_armed"] = True
                        kind = "stop_rearmed" if rearm else "stop_armed"
                        self.journal.write(kind, cycle_id=c["cycle_id"],
                                           symbol=c["symbol"], stop_price=px,
                                           stop_level=c.get("stop_level"),
                                           side=c["side"],
                                           qty=_f(c.get("qty")),
                                           notional=_f(c.get("qty")) * px,
                                           avg_price=c.get("avg_entry"),
                                           attempt=attempt,
                                           bybit_response={"retCode": 34040,
                                                           "retMsg": "not modified"})
                        logger.info("стоп %s уже на бирже (34040): %.8g "
                                    "(попытка %d)", c["symbol"], px, attempt)
                        return
                    # 34040 но стопа нет в позиции — повторяем попытку
                    logger.warning("стоп %s 34040, но не виден в позиции, "
                                   "повтор %d/%d", c["symbol"], attempt,
                                   max_attempts)
                    time.sleep(0.5 * attempt)
                    continue
                if self._is_zero_position_error(e) \
                        and self._finalize_flat_cycle(c):
                    return
                logger.warning("set_trading_stop %s ошибка %d/%d: %s",
                               c["symbol"], attempt, max_attempts, e)
                time.sleep(0.5 * attempt)
        # Все попытки исчерпаны — закрываем по рынку, логируем неудачу.
        self.journal.write("stop_rearm_failed", cycle_id=c["cycle_id"],
                           symbol=c["symbol"], stop_price=px,
                           stop_level=c.get("stop_level"), side=c["side"],
                           qty=_f(c.get("qty")),
                           notional=_f(c.get("qty")) * px,
                           avg_price=c.get("avg_entry"),
                           attempts=max_attempts)
        logger.error("стоп %s не удалось переустановить за %d попыток — "
                     "закрытие по рынку", c["symbol"], max_attempts)
        self._close_fast(c, "hard_sl")

    def _stop_mark(self, symbol: str) -> float:
        try:
            t = self.client.ticker(symbol)
        except Exception:
            return 0.0
        return _f((t or {}).get("markPrice") or (t or {}).get("lastPrice"))

    @staticmethod
    def _stop_breached(side: str, mark: float, stop_px: float) -> bool:
        if mark <= 0 or stop_px <= 0:
            return False
        return (mark <= stop_px) if side == "Buy" else (mark >= stop_px)

    def _clear_exchange_stop(self, c: dict) -> None:
        """Снять биржевой стоп (цикл закрыт — чужой триггер не нужен)."""
        if not c.get("stop_armed"):
            return
        c["stop_armed"] = False
        try:
            # Мимо предохранителя: иначе снятие стопа после закрытия
            # отклонялось с «предохранитель open: запрос отклонён» и висело
            # в api_error (16.11 05:41 TACUSDT).
            with self._force_api():
                self.client.set_trading_stop(c["symbol"], None)
        except Exception as e:  # noqa: BLE001
            if "34040" in str(e):
                logger.info("clear_trading_stop %s: 34040 (not modified) — игнорируем",
                            c["symbol"])
            elif self._is_zero_position_error(e):
                # Позиции нет — снимать нечего, это не ошибка.
                logger.info("clear_trading_stop %s: позиции нет — пропускаем",
                            c["symbol"])
            else:
                self._api_error("clear_trading_stop",
                                symbol=c["symbol"], error=str(e))

    def _sync_position(self, c: dict) -> None:
        """Биржа закрыла позицию сама — финализировать цикл по факту.

        Без этой сверки бот слал бы маркеты в пустую позицию каждый такт.
        Цена/PnL — из /v5/position/closed-pnl (фолбэк — executions).
        Причина выхода — по /v5/order/history закрывающего orderId:
        StopLoss → exchange_sl, TakeProfit → take_profit; если после
        ретраев не определена — unknown_exchange.
        """
        try:
            pos = self.client.get_position(c["symbol"])
        except Exception:
            return  # следующий такт
        ex_qty = _f((pos or {}).get("size") or (pos or {}).get("qty") or 0)
        if _f(c.get("qty")) > 0 and ex_qty <= 0:
            # size 0, но TP-лимитка исполнилась: это take_profit, а не стоп.
            if self._tp_filled_close(c):
                return
            self._finalize_flat_cycle(c, position_checked=True)

    def _retry_exit(self, fn):
        """Повторить чтение закрытия с паузами 1/2/4 с (всего ~7 с)."""
        delays = tuple(getattr(self, "exit_retry_delays", (1.0, 2.0, 4.0))
                       or ())
        for i in range(len(delays) + 1):
            res = fn()
            if res is not None:
                return res
            if i < len(delays):
                time.sleep(max(0.0, _f(delays[i])))
        return None

    def _order_history_once(self, c: dict, order_id: str = "",
                            order_link_id: str = "") -> dict | None:
        if not order_id and not order_link_id:
            return None
        fn = getattr(self.client, "order_history", None)
        if not callable(fn):
            return None
        try:
            rows = fn(c["symbol"], order_id=str(order_id),
                      order_link_id=str(order_link_id))
        except Exception:  # noqa: BLE001 — причина не должна ронять фиксацию
            return None
        return rows[0] if isinstance(rows, list) and rows else None

    def _closing_order_history(self, c: dict, order_id: str = "",
                               order_link_id: str = "") -> dict | None:
        return self._retry_exit(
            lambda: self._order_history_once(c, order_id, order_link_id))

    @staticmethod
    def _funding_for(c: dict, since: int, until: int | None = None,
                     execs: list[dict] | None = None) -> float:
        """Funding за цикл: положительный = получен, отрицательный = уплачен.

        closedPnl уже включает funding, поэтому в PnL его повторно не
        добавляем. В execution/list funding идёт отдельной строкой
        execType=Funding с execFee > 0 при списании.
        """
        total = 0.0
        for e in execs or []:
            if not isinstance(e, dict):
                continue
            if str(e.get("symbol") or c["symbol"]) != c["symbol"]:
                continue
            if str(e.get("execType") or "") != "Funding":
                continue
            ts = int(_f(e.get("execTime") or e.get("transactTime") or 0))
            if since and ts and ts < since:
                continue
            if until and ts and ts > until:
                continue
            total += _f(e.get("execFee") or e.get("fee") or 0)
        return -total

    def _funding_for_symbol(self, c: dict, since: int,
                            until: int | None = None,
                            execs: list[dict] | None = None) -> float:
        if execs is None:
            fn = getattr(self.client, "executions", None)
            if callable(fn):
                try:
                    execs = fn(c["symbol"], since, 100)
                except TypeError:
                    try:
                        execs = fn(c["symbol"])
                    except Exception:  # noqa: BLE001
                        execs = []
                except Exception:  # noqa: BLE001
                    execs = []
            else:
                execs = []
        return self._funding_for(c, since, until, execs)

    def _finalize_flat_cycle(self, c: dict, *,
                             default_reason: str = "unknown_exchange",
                             position_checked: bool = False) -> bool:
        """Цикл есть, позиции на бирже нет — финализировать по closed-pnl.

        qty/avgEntry/PnL берутся из closed-pnl (одна или несколько строк
        закрытия за цикл), funding — отдельным полем, но в PnL не
        добавляется повторно. Причина выхода — по order history
        закрывающего orderId; если не определена — unknown_exchange.
        Оставшиеся ордера цикла снимаются.
        """
        if c.get("closed"):
            return True
        if _f(c.get("qty")) <= 0 and _f(c.get("closed_qty")) <= 0:
            return False
        symbol = c["symbol"]
        if not position_checked:
            ex_qty = self._exchange_position_qty(symbol)
            if ex_qty is None or ex_qty > 0:
                return False
        for link, o in list(c["links"].items()):
            if o["role"] in ("tp", "dca", "close_maker"):
                self._safe_cancel(c, link)
        actual = self._fetch_exchange_exit(c)
        reason = self._exchange_exit_reason(
            c, default=default_reason, actual=actual)
        qty_local = _f(c.get("qty"))
        if actual is not None:
            qty_out = _f(actual.get("qty")) or qty_local
            exit_price = _f(actual.get("exit_price"))
            fee = _f(actual.get("fee"))
            hist = actual.get("history") or {}
            c["exit_price"] = exit_price
            c["closed_qty"] = max(_f(c.get("closed_qty")), qty_out)
            if actual.get("avg_entry"):
                c["avg_entry"] = _f(actual["avg_entry"])
            c["exit_ts"] = int(actual.get("close_ts") or time.time() * 1000)
            c["closing_order_id"] = actual.get("order_id") or ""
            c["trigger_price"] = _f(hist.get("triggerPrice")) or None
            c["trigger_type"] = str(hist.get("stopOrderType") or "") or None
            c["funding"] = self._funding_for_symbol(
                c, int(c.get("open_ts") or 0), c["exit_ts"])
            self.journal.write("order_filled", signal_id=c["signal_id"],
                               cycle_id=c["cycle_id"], symbol=symbol,
                               role="close", mode=("exchange_stop"
                                                   if reason == "exchange_sl"
                                                   else reason),
                               avg_fill_price=round(exit_price, 8),
                               qty_closed=qty_out, qty_left=0,
                               estimated=False,
                               price_source=actual.get("source"),
                               fee=round(fee, 8),
                               side=c["side"], qty=qty_out,
                               notional=_f(qty_out * exit_price),
                               avg_price=c.get("avg_entry"),
                               stop_level=c.get("stop_level"),
                               trigger_price=c["trigger_price"],
                               trigger_type=c["trigger_type"],
                               funding=round(c["funding"], 8),
                               ts_signal=c["signal_ts"],
                               ts_confirmed=int(time.time() * 1000))
            net = actual.get("net") if actual.get("source") == "closed_pnl" else None
            if net is not None:
                # closedPnl чистый (open/close fee и funding уже внутри):
                # авторитетен за всю позицию, локальный fee обнуляем.
                c["realized_pnl"] = net
                c["fee"] = 0.0
                c["pnl_source"] = "closed_pnl"
        if actual is None or actual.get("net") is None \
                or actual.get("source") != "closed_pnl":
            # PnL только из closed-pnl API: без него цикл ждёт 60 с и
            # финализируется с pnl_missing, а не с оценкой по stop_price.
            return self._defer_pnl(c, reason)
        c["qty"] = 0.0
        c.pop("closing", None)
        self._finalize_close(c, reason)
        return True

    def _defer_pnl(self, c: dict, reason: str) -> bool:
        """Отложить cycle_closed до closed-pnl: 60 с повторов, затем missing."""
        qty = _f(c.get("qty"))
        c["qty"] = 0.0
        c["closed_qty"] = max(_f(c.get("closed_qty")), qty)
        c.pop("closing", None)
        c["pnl_pending"] = True
        c["pnl_retry_reason"] = reason
        retry_sec = _f(getattr(self, "pnl_retry_sec", 60.0)) or 60.0
        retry_at = _f(c.get("pnl_retry_at"))
        if retry_at <= 0:
            retry_at = time.time() + retry_sec
            c["pnl_retry_at"] = retry_at
            self.journal.write("pnl_pending", cycle_id=c["cycle_id"],
                               symbol=c["symbol"], reason=reason,
                               retry_in_sec=retry_sec)
            logger.warning("цикл %s: closed-pnl пока нет, повтор через %.0f с",
                           c["symbol"], retry_sec)
        return True

    def _retry_pending_pnl(self, c: dict) -> None:
        """Повторный closed-pnl для отложенного цикла; иначе pnl_missing."""
        actual = self._closed_pnl_once(
            c, order_id=str(c.get("closing_order_id") or ""))
        reason = str(c.get("pnl_retry_reason")
                     or c.get("close_reason") or "unknown_exchange")
        if actual is not None and actual.get("net") is not None:
            # Причина могла быть заморожена как unknown_exchange до прихода
            # авторитетного closed-pnl/истории — пересчитываем её.
            reason = self._exchange_exit_reason(c, default=reason,
                                                actual=actual)
            self._apply_exchange_close(c, actual)
            self._finalize_close(c, reason)
            return
        if time.time() < _f(c.get("pnl_retry_at")):
            return
        c["pnl_missing"] = True
        c["pnl_source"] = "pnl_missing"
        self.journal.write("pnl_missing", cycle_id=c["cycle_id"],
                           symbol=c["symbol"], reason=reason,
                           retry_sec=_f(getattr(self, "pnl_retry_sec", 60.0)))
        self._finalize_close(c, reason)

    def _exchange_position_qty(self, symbol: str) -> float | None:
        """Размер позиции на бирже; None — API не ответил (не финализируем)."""
        try:
            pos = self.client.get_position(symbol)
        except Exception:
            return None
        return _f((pos or {}).get("size") or (pos or {}).get("qty") or 0)

    @staticmethod
    def _is_zero_position_error(exc: BaseException) -> bool:
        """Позиции уже нет — ордер в ноль (не ошибка закрытия).

        Bybit отвечает разными кодами на разные операции:
          * 110017 — reduceOnly-ордер в нулевую позицию;
          * 10001 «can not set tp/sl/ts for zero position» — стоп/TP по
            нулевой позиции (ETF 16.11: стоп после DCA сработал раньше,
            чем бот успел верифицировать перестановку).
        """
        if isinstance(exc, BybitApiError):
            return exc.ret_code == 110017 or (
                "for zero position" in str(exc).lower())
        text = str(exc).lower()
        return ("110017" in text or "current position is zero" in text
                or "for zero position" in text)

    @staticmethod
    def _looks_like_tp_link(link: str) -> bool:
        """orderLinkId вида SYMBOL_..._tp1 — это TP-лимитка, а не stop."""
        link = str(link or "")
        if not link:
            return False
        tail = link.rsplit("_", 1)[-1].lower()
        return tail == "tp" or (tail.startswith("tp") and tail[2:].isdigit())

    def _tp_exit_fallback(self, c: dict, actual: dict | None = None,
                          hist: dict | None = None) -> str | None:
        """Распознать TP-лимитку, у которой stopOrderType пустой.

        Обычная reduce-only TP-лимитка не является условным stop-ордером,
        поэтому Bybit отдаёт stopOrderType="" — в отличие от SL/TP-стопа.
        При reconcile после сбоя API штатный _on_fill(role="tp") не
        срабатывает, и без этого fallback причина теряется как
        unknown_exchange. Сначала смотрим orderLinkId, затем цену выхода.
        """
        hist = hist or {}
        actual = actual or {}
        link = str(hist.get("orderLinkId") or hist.get("order_link_id")
                   or actual.get("order_link_id") or "")
        tp_link = str(c.get("tp_link") or "")
        if link and (link == tp_link or self._looks_like_tp_link(link)):
            return "take_profit"
        tp_price = _f(c.get("tp_price"))
        exit_price = _f(actual.get("exit_price") or c.get("exit_price"))
        if tp_price > 0 and exit_price > 0:
            tick = _f(c.get("tick_size"))
            tol = tick if tick > 0 else max(1e-9, tp_price * 1e-9)
            if abs(exit_price - tp_price) <= tol:
                return "take_profit"
        return None

    def _sl_exit_fallback(self, c: dict, actual: dict | None = None) -> str | None:
        """Распознать биржевой стоп при пустом stopOrderType.

        Стоп через trading-stop (position stopLoss) после сбоя API может
        прийти в closed-pnl/executions без stopOrderType. Если цена выхода
        уже за stop_level (для Buy — не выше, для Sell — не ниже), это
        exchange_sl. TP-fallback проверяется раньше, поэтому не конфликтует.
        """
        if not c.get("stop_armed"):
            return None
        stop_level = _f(c.get("stop_level"))
        exit_price = _f((actual or {}).get("exit_price") or c.get("exit_price"))
        if stop_level <= 0 or exit_price <= 0:
            return None
        tick = _f(c.get("tick_size"))
        tol = tick if tick > 0 else max(1e-9, stop_level * 1e-9)
        side = c.get("side")
        if side == "Buy" and exit_price <= stop_level + tol:
            return "exchange_sl"
        if side == "Sell" and exit_price >= stop_level - tol:
            return "exchange_sl"
        return None

    def _exchange_exit_reason(self, c: dict,
                              default: str = "unknown_exchange",
                              *, actual: dict | None = None) -> str:
        """Причина закрытия по order history закрывающего orderId.

        StopLoss → exchange_sl, TakeProfit → take_profit. Если причина не
        определена после ретраев — default (unknown_exchange), а не
        external_close: «позицию закрыли снаружи» больше не угадываем.
        """
        symbol = c["symbol"]
        since = int(c.get("open_ts") or 0)
        hist = (actual or {}).get("history")
        order_id = str((actual or {}).get("order_id") or "")
        if hist is None and order_id:
            hist = self._closing_order_history(c, order_id=order_id)
            if actual is not None:
                actual["history"] = hist
        sot = str((hist or {}).get("stopOrderType")
                  or (actual or {}).get("stop_order_type") or "").lower()
        if "stop" in sot:
            return "exchange_sl"
        if "takeprofit" in sot or "take_profit" in sot:
            return "take_profit"
        tp_reason = self._tp_exit_fallback(c, actual, hist)
        if tp_reason:
            return tp_reason
        sl_reason = self._sl_exit_fallback(c, actual)
        if sl_reason:
            return sl_reason
        if hist:
            return default

        def from_execs() -> str | None:
            for method in ("executions", "closed_executions"):
                fn = getattr(self.client, method, None)
                if not callable(fn):
                    continue
                try:
                    execs = fn(symbol, since, 50) if method == "executions" \
                        else fn(symbol, since)
                except TypeError:
                    try:
                        execs = fn(symbol)
                    except Exception:  # noqa: BLE001
                        execs = None
                except Exception:  # noqa: BLE001
                    execs = None
                for e in execs or []:
                    if not isinstance(e, dict):
                        continue
                    ts = int(_f(e.get("execTime") or e.get("transactTime") or 0))
                    if since and ts and ts < since:
                        continue
                    if "stop" in str(e.get("stopOrderType") or "").lower():
                        return "exchange_sl"
                if execs:
                    break
            return None
        return self._retry_exit(from_execs) or default

    def _closed_pnl_once(self, c: dict, order_id: str = "") -> dict | None:
        """Один запрос closed-pnl: только авторитетный net (без оценок)."""
        fn = getattr(self.client, "closed_pnl", None)
        if not callable(fn):
            return None
        try:
            rows = fn(c["symbol"], limit=50)
        except Exception:  # noqa: BLE001
            return None
        if not rows:
            return None
        agg = self._collect_closed_pnl(
            rows, c["symbol"], int(c.get("open_ts") or 0),
            order_id=order_id, fallback_qty=_f(c.get("qty")))
        if agg is None or agg.get("net") is None or _f(agg.get("exit_price")) <= 0:
            return None
        agg["source"] = "closed_pnl"
        return agg

    def _fetch_exchange_exit(self, c: dict, order_id: str = "") -> dict | None:
        """Фактическое закрытие: закрывающие филлы, а не все исполнения.

        closed-pnl первичен: qty/avgEntry/avgExitPrice + чистый closedPnl.
        execution/list — фолбэк только по строкам с closedSize > 0 и
        стороной выхода; входные филлы и funding не попадают в цену/PnL.
        Нет закрывающего филла после 1/2/4 с — None.
        """
        symbol = c["symbol"]
        since = int(c.get("open_ts") or 0)
        exit_side = "Sell" if c["side"] == "Buy" else "Buy"

        def attempt() -> dict | None:
            rows: list[dict] | None = None
            fn = getattr(self.client, "closed_pnl", None)
            if callable(fn):
                try:
                    rows = fn(symbol, limit=50)
                except Exception:  # noqa: BLE001
                    rows = None
            if rows:
                agg = self._collect_closed_pnl(
                    rows, symbol, since, order_id=order_id,
                    fallback_qty=_f(c.get("qty")))
                if agg is not None and agg["exit_price"] > 0:
                    agg["source"] = "closed_pnl"
                    agg["history"] = self._order_history_once(
                        c, order_id=agg.get("order_id") or "")
                    return agg

            execs: list[dict] | None = None
            fn = getattr(self.client, "executions", None)
            if callable(fn):
                try:
                    execs = fn(symbol, since, 100)
                except TypeError:
                    try:
                        execs = fn(symbol)
                    except Exception:  # noqa: BLE001
                        execs = None
                except Exception:  # noqa: BLE001
                    execs = None
            if execs:
                agg = self._aggregate_executions(
                    execs, symbol, since, exit_side=exit_side,
                    order_id=order_id)
                if agg is not None and agg["exit_price"] > 0:
                    agg["net"] = None
                    agg["source"] = "execution"
                    agg["history"] = self._order_history_once(
                        c, order_id=agg.get("order_id") or "")
                    return agg
            return None

        return self._retry_exit(attempt)

    @staticmethod
    def _collect_closed_pnl(rows: list[dict], symbol: str, since: int,
                            *, order_id: str = "",
                            fallback_qty: float = 0.0) -> dict | None:
        """Свернуть строки closed-pnl цикла: qty, avg entry/exit, net, fee."""
        matched: list[dict] = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            if str(r.get("symbol") or symbol) != symbol:
                continue
            oid = str(r.get("orderId") or "")
            if order_id and oid != str(order_id):
                continue
            ts = int(_f(r.get("updatedTime") or r.get("createdTime")
                        or r.get("closeTime") or 0))
            if since and ts and ts < since:
                continue
            qty = _f(r.get("qty") or r.get("closedSize") or fallback_qty)
            px = _f(r.get("avgExitPrice") or r.get("exitPrice")
                    or r.get("closePrice") or r.get("avgPrice") or 0)
            if qty <= 0 or px <= 0:
                continue
            gp = r.get("closedPnl")
            if gp is None:
                gp = r.get("realisedPnl", r.get("realizedPnl"))
            matched.append({
                "qty": qty,
                "px": px,
                "entry": _f(r.get("avgEntryPrice") or r.get("avgPrice") or 0),
                "net": _f(gp) if gp is not None else None,
                "fee": _f(r.get("openFee") or 0) + _f(r.get("closeFee") or 0),
                "ts": ts,
                "oid": oid,
                "sot": str(r.get("stopOrderType") or ""),
            })
        if not matched:
            return None
        total_qty = sum(x["qty"] for x in matched)
        if total_qty <= 0:
            return None
        exit_px = sum(x["px"] * x["qty"] for x in matched) / total_qty
        entry_px = 0.0
        entry_qty = sum(x["qty"] for x in matched if x["entry"] > 0)
        if entry_qty > 0:
            entry_px = sum(x["entry"] * x["qty"] for x in matched
                           if x["entry"] > 0) / entry_qty
        nets = [x["net"] for x in matched]
        net = None if any(n is None for n in nets) else sum(nets)
        newest = max(matched, key=lambda x: x["ts"])
        return {
            "exit_price": exit_px,
            "net": net,
            "fee": sum(x["fee"] for x in matched),
            "qty": total_qty,
            "avg_entry": entry_px or None,
            "order_id": newest["oid"],
            "close_ts": newest["ts"],
            "stop_order_type": newest["sot"],
        }

    @staticmethod
    def _aggregate_executions(execs: list[dict], symbol: str, since: int,
                              *, exit_side: str = "",
                              order_id: str = "") -> dict | None:
        """Только закрывающие филлы: closedSize > 0, сторона выхода."""
        tot_q = 0.0
        tot_px = 0.0
        tot_fee = 0.0
        oid = ""
        close_ts = 0
        for e in execs:
            if not isinstance(e, dict):
                continue
            if str(e.get("symbol") or symbol) != symbol:
                continue
            if order_id and str(e.get("orderId") or "") != str(order_id):
                continue
            if exit_side and str(e.get("side") or "") != exit_side:
                continue
            ts = int(_f(e.get("execTime") or e.get("transactTime") or 0))
            if since and ts and ts < since:
                continue
            q = _f(e.get("closedSize"))
            if q <= 0:
                continue
            px = _f(e.get("execPrice") or e.get("price") or 0)
            if px <= 0:
                continue
            tot_q += q
            tot_px += px * q
            tot_fee += _f(e.get("execFee") or e.get("fee") or 0)
            oid = str(e.get("orderId") or oid)
            close_ts = max(close_ts, ts)
        if tot_q <= 0:
            return None
        return {
            "exit_price": tot_px / tot_q,
            "fee": tot_fee,
            "qty": tot_q,
            "avg_entry": None,
            "order_id": oid,
            "close_ts": close_ts,
        }

    # ── филлы ─────────────────────────────────────────────────────────────────

    def _on_fill(self, c: dict, link: str, role: str, qty: float, price: float,
                 fee: float, now: int, order: dict) -> None:
        if role == "entry":
            c["qty"] = qty
            c["avg_entry"] = price
            c["fee"] += fee
            c["last_fill_price"] = price
            self._init_trail_at_fill(c, price)
            plan = self._build_stop_plan(c, price, qty)
            if plan is not None:
                c["stop_plan"] = plan
                c["stop_avg_entry"] = plan["worst_avg"]
                c["stop_level"] = plan["stop_level"]
                if not plan["stop_beyond_last"]:
                    self.journal.write(
                        "stop_plan_rejected_after_fill",
                        signal_id=c["signal_id"], cycle_id=c["cycle_id"],
                        symbol=c["symbol"], side=c["side"],
                        entry_price=price, stop_level=plan["stop_level"],
                        last_level=plan["last_level"],
                        stop_pct=plan["stop_pct"])
            else:
                stop_level = self._stop_level_for(c)
                if stop_level is not None:
                    c["stop_level"] = stop_level
            self.journal.write("order_filled", signal_id=c["signal_id"],
                               cycle_id=c["cycle_id"], symbol=c["symbol"],
                               role="entry", mode="entry",
                               expected_price=c["price_testnet"],
                               avg_fill_price=round(price, 8),
                               price_venue="bybit_testnet",
                               ts_signal=c["signal_ts"], ts_confirmed=now,
                               side=c["side"], qty=qty,
                               notional=_f(qty * price),
                               stop_level=c.get("stop_level"),
                               avg_price=round(c["avg_entry"], 8))
            self.journal.cycle_opened(c["cycle_id"], c["symbol"],
                                      open_ts=c["open_ts"],
                                      side=c["side"], qty=_f(c.get("qty")),
                                      notional=_f(c.get("qty") * c.get("avg_entry", 0)),
                                      stop_level=c.get("stop_level"),
                                      avg_price=c.get("avg_entry"),
                                      would_filter=c.get("would_filter"),
                                      shadow_filter=c.get("shadow_filter"))
            logger.info("вход %s %s x%.6g @%.6g", c["symbol"], c["side"],
                        qty, price)
            self._after_position_change(c, now)
        elif role == "dca":
            new_qty = c["qty"] + qty
            c["avg_entry"] = (c["avg_entry"] * c["qty"] + price * qty) / new_qty
            c["qty"] = new_qty
            c["docups"] += 1
            c["fee"] += fee
            c["last_fill_price"] = price
            self.journal.write("order_filled", signal_id=c["signal_id"],
                               cycle_id=c["cycle_id"], symbol=c["symbol"],
                               role="dca", mode="entry",
                               expected_price=_f(order.get("price")),
                               avg_fill_price=round(price, 8),
                               price_venue="bybit_testnet",
                               ts_signal=c["signal_ts"], ts_confirmed=now,
                               side=c["side"], qty=qty,
                               notional=_f(qty * price),
                               stop_level=c.get("stop_level"),
                               avg_price=round(c["avg_entry"], 8))
            logger.info("докупка #%d %s @%.6g, avg=%.6g", c["docups"],
                        c["symbol"], price, c["avg_entry"])
            self._after_position_change(c, now, sync_stop=False)
        elif role == "tp":
            if not self._close_tp_from_exchange(c, order, price, now, fee):
                self._close(c, "take_profit", price, now, fee)
        elif role == "close":
            self._close(c, c.get("close_reason") or "manual", price, now, fee)
        elif role == "close_maker":
            # Частичный филл maker-выхода, замеченный монитором: списать
            # объём с позиции; полная финализация — в потоке выхода.
            self._apply_close_fill(c, qty, price, fee, role="close_maker")
            if _f(c.get("qty")) <= 0:
                self._finalize_close(c, c.get("close_reason") or "manual")

    # ── выход с защитой от проскальзывания ────────────────────────────────────

    def _force_api(self):
        """Контекст «мимо предохранителя» для аварийного закрытия.

        Пока контур сопровождения деградировал, breaker размыкается, и
        reduce-only закрытие получало «предохранитель open: запрос отклонён»
        (16.11 05:04 BARDUSDT: 40 с не могли закрыть позицию по hard_sl,
        в итоге её закрыл биржевой стоп по −0.97). У выхода из позиции
        приоритет выше защиты API. У FakeClient в тестах такого метода нет —
        тогда обычный контекст.
        """
        fn = getattr(self.client, "force_calls", None)
        if callable(fn):
            try:
                return fn()
            except Exception:  # noqa: BLE001
                return contextlib.nullcontext()
        return contextlib.nullcontext()

    def _close_fast(self, c: dict, reason: str) -> None:
        """hard_sl / loss_cap: отмена TP/DCA + маркет-IOC сразу и добивка.

        После первого вызова взводит c["closing"] = {"reason": reason,
        "fast": True}: каждый такт монитора (_drive_closing) добивает
        маркет-IOC reduceOnly остаток до qty=0 независимо от текущей
        mark-цены. Медленный путь (maker/спред) для fast=True не используется.
        Частичный филл IOC не роняет цикл — остаток забирается следующим
        тактом, даже если цена откатилась выше стопа.
        """
        for link, o in list(c["links"].items()):
            if o["role"] in ("tp", "dca"):
                with self._force_api():
                    self._safe_cancel(c, link)
        c["close_reason"] = reason
        if _f(c.get("qty")) <= 0:
            c.pop("closing", None)
            self._finalize_close(c, reason)
            return
        c["closing"] = {"reason": reason, "fast": True}
        exit_side = "Sell" if c["side"] == "Buy" else "Buy"
        if self._market_close_once(c, exit_side):
            c.pop("closing", None)
        else:
            logger.error("быстрое закрытие %s (%s) не завершено "
                         "(частичный филл/отказ) — добивка на следующем такте",
                         c["symbol"], reason)

    def _close_slow(self, c: dict, reason: str) -> None:
        """time_exit / trailing: взвести closing-машину, исполнение по тикам.

        Не блокирует монитор: каждый такт делает максимум один шаг
        (maker-попытка без ожидания либо маркет при узком спреде/дедлайне),
        частичные филлы подбирает штатная сверка в _monitor_cycle.
        """
        for link, o in list(c["links"].items()):
            if o["role"] in ("tp", "dca"):
                self._safe_cancel(c, link)
        c["close_reason"] = reason
        c["closing"] = {"reason": reason,
                        "deadline": time.time() + self.exit_force_after_sec,
                        "mk_link": None, "mk_ts": 0.0}
        self._drive_closing(c)

    def _drive_closing(self, c: dict) -> None:
        """Один шаг closing-машины (вызывается раз в такт монитора)."""
        st = c.get("closing")
        if not st:
            return
        if _f(c.get("qty")) <= 0:
            self._finalize_close(c, st.get("reason") or c.get("close_reason") or "manual")
            c.pop("closing", None)
            return
        exit_side = "Sell" if c["side"] == "Buy" else "Buy"
        if st.get("fast"):
            # Быстрое закрытие: только маркет-IOC reduceOnly на остаток,
            # независимо от mark-цены; maker/спред-фильтр не применяется.
            if self._market_close_once(c, exit_side):
                c.pop("closing", None)
            return  # частичный филл/отказ — добивка на следующем такте
        if self.exit_maker_enabled and self.exit_maker_timeout_sec > 0:
            book = self._expected_exit_price(c, exit_side)
            spread_ok = (book is not None and
                         (self.max_exit_slippage_pct <= 0 or
                          book[2] <= self.max_exit_slippage_pct))
            if time.time() >= st["deadline"] or spread_ok:
                if self._market_close_once(c, exit_side):
                    c.pop("closing", None)
                return  # неудача — повтор на следующем такте
            # Maker без блокирующего ожидания: выставили PostOnly и ушли,
            # филл подберёт сверка; протухшую (старше таймаута) пересоздаём.
            mk_link = st.get("mk_link")
            if mk_link not in c.get("links", {}):
                mk_link = None
            if mk_link is None or time.time() - _f(st.get("mk_ts")) > self.exit_maker_timeout_sec:
                if mk_link:
                    self._safe_cancel(c, mk_link)
                ob = self._safe_orderbook(c["symbol"])
                px = self._maker_exit_price(ob, exit_side)
                if px > 0:
                    try:
                        seq = int(c.get("maker_seq") or 0) + 1
                        c["maker_seq"] = seq
                        link = _link(c["signal_id"], f"_mk{seq}")
                        self._place(c, side=exit_side, order_type="Limit",
                                    qty=_f(c["qty"]), price=quantize_price(px, c["tick_size"]),
                                    reduce_only=True, tif="PostOnly",
                                    role="close_maker", link=link)
                        st["mk_link"] = link
                        st["mk_ts"] = time.time()
                    except Exception as e:  # noqa: BLE001 — PostOnly-отказ и т.п.
                        self._api_error("place_maker_close",
                                        symbol=c["symbol"], error=str(e))
            else:
                if book is not None:
                    self.journal.write(
                        "exit_deferred", cycle_id=c["cycle_id"],
                        symbol=c["symbol"], reason=st.get("reason"),
                        best_price=round(book[0], 10),
                        mid_price=round(book[1], 10),
                        half_spread_pct=round(book[2], 4),
                        limit_pct=self.max_exit_slippage_pct,
                        deadline_in_sec=round(st["deadline"] - time.time(), 1))
        else:
            if self._market_close_once(c, exit_side):
                c.pop("closing", None)
            # неудача — повтор на следующем такте

    def _safe_orderbook(self, symbol: str) -> dict:
        try:
            ob = self.client.orderbook(symbol)
        except Exception as e:  # noqa: BLE001
            self._api_error("orderbook",
                            symbol=symbol, error=str(e))
            return {"bids": [], "asks": []}
        return ob if isinstance(ob, dict) else {"bids": [], "asks": []}

    @staticmethod
    def _best_exit_price(ob: dict, exit_side: str) -> float:
        """Лучшая встречная цена для выхода: bid для продажи, ask для покупки.

        Только для ожидаемой цены маркета и полуспреда (_expected_exit_price).
        Для PostOnly-котировки — _maker_exit_price (не пересекает стакан).
        """
        levels = ob.get("bids") if exit_side == "Sell" else ob.get("asks")
        if not levels:
            return 0.0
        return _f(levels[0][0])

    @staticmethod
    def _maker_exit_price(ob: dict, exit_side: str) -> float:
        """Цена PostOnly-выхода, не пересекающая стакан.

        Sell → лучший ask (встаём в очередь продавцов), Buy → лучший bid.
        Вызыватель квантует к tick_size; биржа с PostOnly всё равно
        отклонит пересекающий ордер — такой отказ пишется в журнал.
        """
        levels = ob.get("asks") if exit_side == "Sell" else ob.get("bids")
        if not levels:
            return 0.0
        return _f(levels[0][0])

    def _expected_exit_price(self, c: dict, exit_side: str):
        """(лучшая цена выхода, mid, полуспред %) или None, если стакана нет."""
        ob = self._safe_orderbook(c["symbol"])
        best = self._best_exit_price(ob, exit_side)
        opposite = self._best_exit_price(
            ob, "Buy" if exit_side == "Sell" else "Sell")
        if best <= 0 or opposite <= 0:
            return None
        mid = (best + opposite) / 2
        if mid <= 0:
            return None
        half_spread_pct = abs(mid - best) / mid * 100
        return best, mid, half_spread_pct

    def _market_close_once(self, c: dict, exit_side: str) -> bool:
        """Один маркет-IOC на остаток позиции. True — позиция вышла.

        Идёт мимо предохранителя: просадка API не должна запрещать выход.
        """
        with self._force_api():
            return self._market_close_once_inner(c, exit_side)

    @staticmethod
    def _floor_to_step(value: float, step: float) -> float:
        """Округлить размер ВНИЗ к шагу: для выхода вверх нельзя.

        В отличие от quantize_qty (округление к ближайшему), размер выхода
        больше остатка биржа отвергает как «10001 Qty invalid».
        """
        if value <= 0:
            return 0.0
        if step <= 0:
            return value
        n = math.floor(value / step + 1e-9)
        if n <= 0:
            return 0.0
        return round(n * step, 12)

    @staticmethod
    def _is_bad_qty_error(exc: BaseException) -> bool:
        """Bybit 10001 «Qty invalid» — биржа не приняла размер ордера."""
        text = str(exc).lower()
        return "qty invalid" in text or "invalid qty" in text

    def _closable_qty(self, c: dict) -> float:
        """Остаток для reduce-only закрытия, округлённый вниз по шагу.

        Локальный остаток после арифметики по филлам может быть не кратен
        qtyStep (0.6000000000000001 или 0.0006 при шаге 0.001). Округление
        вверх даёт qty больше позиции → «10001 Qty invalid» → аварийное
        закрытие не проходит (16.11 BARDUSDT: 40 с не могли выйти по
        hard_sl, позицию закрыл биржевой стоп). Пыль меньше шага оставляем
        как есть: лучше попытка, чем гарантированный отказ.
        """
        qty = _f(c.get("qty"))
        floored = self._floor_to_step(qty, _f(c.get("qty_step")))
        return floored if floored > 0 else qty

    def _market_close_once_inner(self, c: dict, exit_side: str) -> bool:
        reason = c.get("close_reason") or "manual"
        expected = self._expected_exit_price(c, exit_side)
        pending = [self._closable_qty(c)]
        asked_exchange = False
        used_exchange_qty = False
        while pending:
            qty = pending.pop(0)
            seq = int(c.get("close_seq") or 0) + 1
            c["close_seq"] = seq
            link = _link(c["signal_id"], f"_c{seq}")
            try:
                self._place(c, side=exit_side, order_type="Market",
                            qty=qty, price=None, reduce_only=True,
                            tif="IOC", role="close", link=link)
                order = self._wait_fill(c, link, self.bp.fill_timeout_ms)
                cum = _f(order.get("cumExecQty")) if order else 0.0
                if order is None or cum <= 0:
                    raise BybitOrderError("рыночное закрытие не исполнилось")
                price = _f(order.get("avgPrice") or order.get("price"))
                fee = _f(order.get("cumExecFee"))
                # Контроль факта: если исполнились хуже ожидаемой цены сильнее
                # лимита — зафиксировать нарушение (позиция уже вышла, но метрика
                # должна показывать, где фильтр не спас).
                if expected is not None and self.max_exit_slippage_pct > 0 \
                        and expected[0] > 0:
                    adverse = ((expected[0] - price) / expected[0] * 100
                               if exit_side == "Sell"
                               else (price - expected[0]) / expected[0] * 100)
                    if adverse > self.max_exit_slippage_pct:
                        self.journal.write("exit_slippage_breach",
                                           cycle_id=c["cycle_id"],
                                           symbol=c["symbol"],
                                           expected_price=round(expected[0], 10),
                                           filled_price=round(price, 10),
                                           slippage_pct=round(adverse, 4),
                                           limit_pct=self.max_exit_slippage_pct)
                self._apply_close_fill(c, cum, price, fee, role="close")
                if used_exchange_qty and _f(c.get("qty")) > 0:
                    # Выходили на биржевой размер: если биржа уже пуста,
                    # локальный «хвост» — фантомный, добивать его нечем.
                    ex = self._exchange_position_qty(c["symbol"])
                    if ex is not None and ex <= 0:
                        logger.warning(
                            "закрытие %s: локальный остаток %.8g не "
                            "подтверждён биржей — обнуляем",
                            c["symbol"], _f(c.get("qty")))
                        c["qty"] = 0.0
            except Exception as e:  # noqa: BLE001
                # 110017 / 10001 «for zero position»: позиции уже нет (её
                # закрыл биржевой стоп/внешний ордер). Не ошибка закрытия —
                # финализируем по closed-pnl.
                if self._is_zero_position_error(e) \
                        and self._finalize_flat_cycle(c):
                    return True
                # «Qty invalid»: локальный остаток разошёлся с биржевым.
                # Переспрашиваем размер позиции и повторяем ровно на него.
                if not asked_exchange and self._is_bad_qty_error(e):
                    asked_exchange = True
                    ex = self._exchange_position_qty(c["symbol"])
                    if ex is not None and ex <= 0 \
                            and self._finalize_flat_cycle(c):
                        return True
                    if ex is not None and ex > 0:
                        alt = self._floor_to_step(ex, _f(c.get("qty_step")))
                        if alt > 0 and abs(alt - qty) > 1e-12:
                            logger.warning(
                                "закрытие %s: %s — повтор на биржевой "
                                "размер %.8g", c["symbol"], e, alt)
                            pending.append(alt)
                            used_exchange_qty = True
                            continue
                self._api_error("market_close",
                                symbol=c["symbol"], reason=reason, error=str(e))
                logger.error("закрытие %s (%s) не удалось: %s",
                             c["symbol"], reason, e)
                return False
            break
        if _f(c.get("qty")) <= 0:
            self._finalize_close(c, reason)
            return True
        return False

    def _apply_close_fill(self, c: dict, qty: float, price: float,
                          fee: float, role: str) -> None:
        """Списать часть позиции (поддержка частичных филлов выхода)."""
        now = int(time.time() * 1000)
        qty = min(qty, _f(c.get("qty")))
        if qty <= 0:
            return
        gross = ((price - c["avg_entry"]) * qty if c["side"] == "Buy"
                 else (c["avg_entry"] - price) * qty)
        c["realized_pnl"] = _f(c.get("realized_pnl")) + gross
        c["fee"] += fee
        c["exit_fee"] = _f(c.get("exit_fee")) + fee
        c["qty"] = round(_f(c.get("qty")) - qty, 12)
        c["exit_price"] = price
        c["exit_ts"] = now
        c["pnl_source"] = "fills"
        c["closed_qty"] = _f(c.get("closed_qty")) + qty
        self.journal.write("order_filled", signal_id=c["signal_id"],
                           cycle_id=c["cycle_id"], symbol=c["symbol"],
                           role=role, mode="close",
                           expected_price=c.get("tp_price"),
                           avg_fill_price=round(price, 8),
                           qty_closed=qty, qty_left=c["qty"],
                           price_venue="bybit_testnet",
                           ts_signal=c["signal_ts"], ts_confirmed=now,
                           side=c["side"], qty=qty,
                           notional=_f(qty * price),
                           stop_level=c.get("stop_level"),
                           avg_price=c.get("avg_entry"))
        logger.info("закрытие %s: %.6g @%.6g, осталось %.6g",
                    c["symbol"], qty, price, c["qty"])

    def _finalize_close(self, c: dict, reason: str) -> None:
        """Финализация цикла после полного выхода: PnL, журнал, удаление.

        PnL приоритетно берётся из closed-pnl API. Если API не ответил, для
        локального филла используется фактический fill-PnL (source=fills), а
        для закрытия, обнаруженного без ордера, — pnl_missing без оценки.
        """
        if c.get("pnl_pending") and not c.get("pnl_missing") \
                and c.get("pnl_source") != "closed_pnl":
            return
        self._clear_exchange_stop(c)
        missing = bool(c.get("pnl_missing"))
        if not missing and c.get("pnl_source") != "closed_pnl":
            actual = self._closed_pnl_once(
                c, order_id=str(c.get("closing_order_id") or ""))
            if actual is not None:
                self._apply_exchange_close(c, actual)
        if missing:
            pnl = None
        else:
            pnl = _f(c.get("realized_pnl")) - c["fee"]
            c["pnl"] = pnl
        c["closed"] = True
        qty = _f(c.get("closed_qty")) or _f(c.get("qty"))
        price = _f(c.get("exit_price")) or _f(c.get("avg_entry"))
        # slippage: ожидаемая цена выхода против фактической.
        # Положительное значение = хуже ожидаемого (проскальзывание против
        # позиции). База зависит от типа выхода: у стопа это `stop_level`, у
        # тейка — `tp_price`. Раньше бралось `tp_price or stop_level`, а
        # tp_price в живом цикле выставлен всегда — поэтому по 264 стопам за
        # 14 дней «проскальзывание» мерилось до тейка (медиана 2.6 %), то есть
        # было бессмысленным. У выходов без целевого уровня (trailing, время,
        # внешнее закрытие) базы нет → None.
        if reason in ("exchange_sl", "hard_sl"):
            expected_exit = _f(c.get("stop_level"))
        elif reason == "take_profit":
            expected_exit = _f(c.get("tp_price"))
        else:
            expected_exit = 0.0
        slippage_pct = None
        if expected_exit and expected_exit > 0 and price > 0:
            if c["side"] == "Buy":
                # Buy (лонг), выход = Sell: хуже = цена ниже ожидаемой
                slippage_pct = (expected_exit - price) / expected_exit * 100
            else:
                # Sell (шорт), выход = Buy: хуже = цена выше ожидаемой
                slippage_pct = (price - expected_exit) / expected_exit * 100
        self.journal.cycle_closed(c["cycle_id"], c["symbol"],
                                  exit_reason=reason,
                                  pnl=None if missing or pnl is None else round(pnl, 4),
                                  close_ts=int(time.time() * 1000),
                                  side=c["side"], qty=qty,
                                  notional=_f(qty * price),
                                  nominal_at_exit=round(_f(qty * price), 4),
                                  avg_price=c.get("avg_entry"),
                                  exit_price=price,
                                  stop_level=c.get("stop_level"),
                                  slippage_pct=round(slippage_pct, 4)
                                  if slippage_pct is not None else None,
                                  dca_filled=bool(c.get("docups", 0) > 0),
                                  trigger_price=c.get("trigger_price"),
                                  trigger_type=c.get("trigger_type"),
                                  closing_order_id=c.get("closing_order_id"),
                                  funding=round(_f(c.get("funding")), 8),
                                  pnl_source=(c.get("pnl_source")
                                              or "fills"),
                                  adx_at_entry=c.get("adx_at_entry"),
                                  vol_ratio_at_entry=c.get(
                                      "vol_ratio_at_entry"),
                                  would_filter=c.get("would_filter"),
                                  shadow_filter=c.get("shadow_filter"))
        logger.info("цикл %s закрыт: %s pnl=%s", c["symbol"], reason,
                    "missing" if missing else f"{pnl:.4f}")
        for key in ("pnl_pending", "pnl_retry_at", "pnl_retry_reason",
                    "pnl_missing"):
            c.pop(key, None)
        # Риск-гард: обновить счётчики стопов и дневной PnL.
        self._update_risk_after_close(c, reason)
        self.cycles.pop(c["cycle_id"], None)

    def _close(self, c: dict, reason: str, price: float, now: int, fee: float) -> None:
        """Выход по TP-лимитке/чужому ордеру: полный объём одной ценой."""
        for link, o in list(c["links"].items()):
            if o["role"] in ("tp", "dca"):
                self._safe_cancel(c, link)
        c["close_reason"] = reason
        c["exit_ts"] = now
        self._apply_close_fill(c, _f(c["qty"]), price, fee, role="close")
        self._finalize_close(c, reason)

    # ── мониторинг ────────────────────────────────────────────────────────────

    def _monitor_cycles(self) -> None:
        now = time.monotonic()
        if now < self._monitor_retry_at:
            # Пауза после серии ошибок: не долбим мёртвый API каждые 3 с.
            return
        failed = False
        # Внутри такта — контекст мониторинга: свой предохранитель и короткий
        # таймаут. Записи (ордера) идут через торговый контур (см. _post).
        context = getattr(self.client, "api_purpose", None)
        for c in list(self.cycles.values()):
            if c.get("closed"):
                continue
            if c.get("entry_pending"):
                # Лимитка входа ещё висит: её ведёт _drive_pending_entries,
                # монитор циклов позиции не видит и трогать её не должен.
                continue
            try:
                if context is None:
                    self._monitor_cycle(c)
                else:
                    with context("monitor"):
                        self._monitor_cycle(c)
            except Exception as e:
                failed = True
                self._api_error("monitor", symbol=c["symbol"], error=str(e))
                logger.error("ошибка мониторинга %s: %s", c["symbol"], e)
        if failed:
            delays = self.monitor_backoff_sec
            if delays:
                idx = min(self._monitor_fail_streak, len(delays) - 1)
                self._monitor_retry_at = time.monotonic() + delays[idx]
            self._monitor_fail_streak = min(self._monitor_fail_streak + 1,
                                            max(1, len(delays)))
        else:
            self._monitor_fail_streak = 0
            self._monitor_retry_at = 0.0

    def _api_error(self, operation: str, **kw: Any) -> None:
        """Записать api_error с троттлингом: 1 запись на операцию в N секунд.

        При деградации API одна и та же ошибка повторяется каждые 3 с; в
        журнале нужен факт и частота, а не сотни одинаковых строк. Число
        подавленных повторов уходит в следующую запись полем suppressed.
        """
        try:
            now = time.time()
            window = self.api_error_log_sec
            if window > 0:
                last = self._api_error_last.get(operation, 0.0)
                if last and now - last < window:
                    self._api_error_suppressed[operation] = (
                        self._api_error_suppressed.get(operation, 0) + 1)
                    return
            suppressed = self._api_error_suppressed.pop(operation, 0)
            self._api_error_last[operation] = now
            if suppressed:
                kw["suppressed"] = suppressed
            self.journal.write("api_error", operation=operation, **kw)
        except Exception:  # noqa: BLE001 — журнал не должен ронять бота
            pass

    def _monitor_cycle(self, c: dict) -> None:
        now = int(time.time() * 1000)
        if c.get("pnl_pending"):
            self._retry_pending_pnl(c)
            return
        # Сверка биржевой позиции ДО обработки филлов: если биржа уже закрыла
        # позицию (stopLoss/TP), цикл должен финализироваться раньше, чем
        # _on_fill попытается выставить reduce-only ордера в пустую позицию
        # (Bybit 110017) и упадёт, оставив филл неучтённым навсегда.
        if _f(c.get("qty")) > 0 and not c.get("closing"):
            self._sync_position(c)
            if c.get("closed") or c.get("pnl_pending"):
                return
        open_list = self.client.open_orders(c["symbol"])
        seen = {str(o.get("orderLinkId")) for o in open_list}
        for link in list(c["links"].keys()):
            if link in seen:
                order = next((o for o in open_list
                              if str(o.get("orderLinkId")) == link), None)
            else:
                order = self.client.get_order(
                    c["symbol"], link,
                    order_id=(c["links"].get(link) or {}).get("order_id"))
            if order is None:
                continue
            status = str(order.get("orderStatus", "New"))
            cum = _f(order.get("cumExecQty", 0))
            prev = c["fills"].get(link, 0.0)
            if cum > prev + 1e-9:
                role = c["links"][link]["role"]
                price = _f(order.get("avgPrice") or order.get("price"))
                fee = _f(order.get("cumExecFee", 0))
                try:
                    self._on_fill(c, link, role, cum - prev, price, fee,
                                  now, order)
                except Exception as e:  # noqa: BLE001 — филл уже учтён
                    # 110017 на reduce-only TP: позиции на бирже уже нет.
                    # Финализируем цикл, а не повторяем один и тот же филл.
                    if self._is_zero_position_error(e) \
                            and self._finalize_flat_cycle(c):
                        c["fills"][link] = cum
                        c["links"].pop(link, None)
                        return
                    # Сбой пост-обработки (например, TP в нулевую позицию)
                    # не должен повторять один и тот же филл каждый такт:
                    # фиксируем прогресс и убираем терминальный линк ниже.
                    self._api_error("on_fill",
                                    symbol=c["symbol"], link=link,
                                    role=role, error=str(e))
                    logger.error("филл %s %s (%s): пост-обработка неполна: %s",
                                 c["symbol"], link, role, e)
                finally:
                    c["fills"][link] = cum
            if status in ("Filled", "Cancelled", "Rejected", "Expired"):
                c["links"].pop(link, None)
        if c.get("closed"):
            return
        # Стоп не выставлен (ошибка постановки ранее): повтор каждую минуту
        # такта; при пробитом стопе _sync_exchange_stop закроет сам.
        if (not c.get("stop_armed") and c.get("stop_level")
                and not c.get("closing")):
            self._sync_exchange_stop(c)
            if c.get("closed"):
                return
        if c.get("closing"):
            self._drive_closing(c)
            return
        self._check_exits(c, now)

    def _init_trail_at_fill(self, c: dict, fill_price: float) -> None:
        """Запомнить fill и mark на входе: пик = лучший из них.

        Лимитка может исполниться ниже рынка (Buy), поэтому mark на филле
        уже выше fill. Пик берём max(fill, mark), а активацию разрешаем
        только после нового экстремума — иначе трейлинг сработает мгновенно.
        """
        if self.trail_trigger <= 0 or fill_price <= 0:
            return
        mark = self._stop_mark(c["symbol"]) or fill_price
        c["trail_fill_price"] = fill_price
        c["trail_mark_at_fill"] = mark
        c["trail_peak"] = (max(fill_price, mark) if c["side"] == "Buy"
                           else min(fill_price, mark))
        c["trail_active"] = False

    def _trail_step_pct(self, c: dict) -> float:
        """Шаг трейлинга: max(0.5%, 0.5×NATR), но не ниже конфига."""
        floor = max(0.5, _f(self.trail_step))
        return max(floor, 0.5 * _f(c.get("natr")))

    def _check_exits(self, c: dict, now: int) -> None:
        if c.get("pnl_pending"):
            return
        p = self.p
        # Порядок важен: сначала стопы (hard_sl и кап), потом таймер.
        # Иначе при одновременном срабатывании выход запишется как time_exit
        # и статистика стопов занизится.
        sl_hit = cap_hit = False
        mark = 0.0
        try:
            t = self.client.ticker(c["symbol"])
        except Exception:
            t = None
        if t:
            mark = _f(t.get("markPrice") or t.get("lastPrice"))
        if mark > 0:
            sl = c.get("stop_level")
            if sl:
                sl_hit = (mark <= sl) if c["side"] == "Buy" else (mark >= sl)
            if not sl_hit and p.max_cycle_loss_usdt and c["qty"] > 0:
                loss = ((c["avg_entry"] - mark) * c["qty"] if c["side"] == "Buy"
                        else (mark - c["avg_entry"]) * c["qty"])
                cap_hit = loss >= p.max_cycle_loss_usdt
        if sl_hit:
            self._close_fast(c, "hard_sl")
            return
        if cap_hit:
            self._close_fast(c, "loss_cap")
            return
        if now - c["open_ts"] >= p.max_hold_minutes * 60_000:
            self._close_slow(c, "time_exit")
            return
        if mark <= 0:
            return
        if self.trail_trigger > 0:
            fill = _f(c.get("trail_fill_price")) or _f(c.get("avg_entry"))
            if fill > 0:
                initial_peak = _f(c.get("trail_peak"))
                if initial_peak <= 0:
                    # Старые/восстановленные циклы: считаем, что пик на входе
                    # уже был max(fill, mark), и ждём нового экстремума.
                    initial_peak = (max(fill, mark) if c["side"] == "Buy"
                                    else min(fill, mark))
                    c["trail_fill_price"] = fill
                    c["trail_mark_at_fill"] = mark
                    c["trail_peak"] = initial_peak
                trigger_px = fill * (
                    1 + self.trail_trigger / 100 if c["side"] == "Buy"
                    else 1 - self.trail_trigger / 100)
                crossed = (mark >= trigger_px if c["side"] == "Buy"
                           else mark <= trigger_px)
                advanced = (mark > initial_peak if c["side"] == "Buy"
                            else mark < initial_peak)
                if not c["trail_active"] and crossed and advanced:
                    c["trail_active"] = True
                    c["trail_peak"] = mark
                    c["trail_step_pct"] = self._trail_step_pct(c)
                    self.journal.write("trail_activated", cycle_id=c["cycle_id"],
                                       symbol=c["symbol"], avg_price=c["avg_entry"],
                                       side=c["side"], qty=_f(c.get("qty")),
                                       notional=_f(c.get("qty")) * _f(c.get("avg_entry")),
                                       stop_level=c.get("stop_level"),
                                       trigger_pct=self.trail_trigger,
                                       fill_price=fill,
                                       mark_at_fill=c.get("trail_mark_at_fill"),
                                       step_pct=c["trail_step_pct"],
                                       peak_price=mark)
                if c["trail_active"] and c["trail_peak"]:
                    if c["side"] == "Buy":
                        c["trail_peak"] = max(c["trail_peak"], mark)
                    else:
                        c["trail_peak"] = min(c["trail_peak"], mark)
                    retrace = ((c["trail_peak"] - mark) / c["trail_peak"] * 100
                               if c["side"] == "Buy"
                               else (mark - c["trail_peak"]) / c["trail_peak"] * 100)
                    if retrace >= self._trail_step_pct(c):
                        self._close_slow(c, "trailing")

    # ── сверка на старте ──────────────────────────────────────────────────────

    def _reconcile_positions(self) -> tuple[int, int]:
        """Сверка в контуре сопровождения: это чтения, а не торговля.

        Раньше сверка шла через торговый предохранитель: 4 попытки по (3, 7) с
        на мёртвом demo-API — это до ~40 с на одну сверку (15.11 в 06:50 такт
        занял 85 с), и её сбои размыкали ИМЕННО торговый breaker, после чего
        даже sync_time получал «предохранитель open». Записи внутри сверки
        (закрытие сироты) всё равно уходят через _post(purpose="trade").
        """
        context = getattr(self.client, "api_purpose", None)
        if context is None:
            return self._reconcile_positions_body()
        with context("monitor"):
            return self._reconcile_positions_body()

    def _reconcile_positions_body(self) -> tuple[int, int]:
        """Сверить все биржевые позиции с открытыми циклами — в обе стороны.

        (a) Позиция без цикла — сирота (вход исполнился, но бот его не учёл):
        закрыть маркетом reduceOnly и записать orphan_closed.
        (b) Цикл без позиции — финализировать по closed-pnl (exchange_sl или
        external_close) и снять оставшиеся ордера: иначе цикл занимает слот
        и вечно получает 110017 на reduce-only закрытиях.
        Возвращает (позиций на бирже, найдено сирот).
        """
        try:
            rows = self.client.all_positions()
        except Exception as e:  # noqa: BLE001 — сверка не должна ронять цикл
            self._api_error("reconcile_positions",
                            error=str(e))
            logger.error("сверка позиций не удалась: %s", e)
            return self._positions_on_exchange, 0
        self._last_reconcile_at = time.monotonic()
        positions = [p for p in rows
                     if isinstance(p, dict) and _f(p.get("size")) > 0]
        self._positions_on_exchange = len(positions)
        open_symbols = {c["symbol"] for c in self.cycles.values()
                        if not c.get("closed")}
        exchange_symbols = {str(p.get("symbol") or "") for p in positions}
        for c in list(self.cycles.values()):
            if c.get("closed") or _f(c.get("qty")) <= 0:
                continue
            if c["symbol"] not in exchange_symbols:
                self._finalize_flat_cycle(c, position_checked=True)
        orphans = 0
        for pos in positions:
            symbol = str(pos.get("symbol") or "")
            if not symbol or symbol in open_symbols:
                continue
            orphans += 1
            if self._close_orphan(symbol, _f(pos.get("size")),
                                  str(pos.get("side") or "")):
                self._orphans_total += 1
        return self._positions_on_exchange, orphans

    def _close_orphan(self, symbol: str, qty: float, side: str) -> bool:
        exit_side = "Sell" if side == "Buy" else "Buy"
        link = _link(f"orphan_{symbol}_{int(time.time() * 1000)}")
        try:
            order = self.client.create_order(
                symbol=symbol, side=exit_side, order_type="Market", qty=qty,
                price=None, reduce_only=True, time_in_force="IOC",
                order_link_id=link)
            ctx = {"symbol": symbol, "fills": {},
                   "links": {link: {"order_id": (order or {}).get("orderId")}}}
            filled = self._wait_fill(ctx, link, self.bp.fill_timeout_ms)
        except Exception as e:  # noqa: BLE001 — сироту добьём следующим тактом
            self._api_error("orphan_close",
                            symbol=symbol, error=str(e))
            logger.error("сирота %s: закрыть не удалось: %s", symbol, e)
            return False
        cum = _f(filled.get("cumExecQty")) if filled else 0.0
        price = _f(filled.get("avgPrice") or filled.get("price")) if filled else 0.0
        pnl = self._orphan_pnl(symbol, order)
        self.journal.write("orphan_closed", symbol=symbol, side=side,
                           qty=cum or qty, price=price, pnl=pnl,
                           order_id=(order or {}).get("orderId"))
        logger.warning("позиция-сирота %s закрыта: %s x%.6g @%.6g pnl=%.4f",
                       symbol, side, cum or qty, price, pnl)
        return cum > 0

    def _orphan_pnl(self, symbol: str, order: dict | None) -> float:
        order_id = str((order or {}).get("orderId") or "")
        try:
            rows = self.client.closed_pnl(symbol, limit=20)
        except Exception:  # noqa: BLE001 — pnl не критичен для закрытия
            rows = []
        for r in rows:
            if isinstance(r, dict) and order_id \
                    and str(r.get("orderId")) == order_id:
                return _f(r.get("closedPnl"))
        if rows and isinstance(rows[0], dict):
            return _f(rows[0].get("closedPnl"))
        return 0.0

    def _drop_stale_pending_entries(self) -> None:
        """Рестарт посреди окна входа: лимитки снять, сигналы пропустить.

        Окно входа — 60 с; после рестарта сигнал всё равно устарел, а висящая
        лимитка без сопровождения — риск. Если ордер всё же исполнился до
        остановки, цикл не теряем: принимаем фактический филл и сопровождаем.
        """
        dropped = False
        for c in list(self.cycles.values()):
            st = c.get("entry_pending")
            if not st or c.get("closed"):
                continue
            dropped = True
            link = str(st.get("link") or "")
            if link:
                try:
                    self.client.cancel_order(c["symbol"], link)
                except Exception as e:  # noqa: BLE001 — 110001 = уже не активен
                    if "110001" not in str(e):
                        self._api_error("entry_cancel_restart",
                                        symbol=c["symbol"], link=link,
                                        error=str(e))
                order = None
                try:
                    order = self.client.get_order(
                        c["symbol"], link,
                        order_id=(c["links"].get(link) or {}).get("order_id"))
                except Exception as e:  # noqa: BLE001
                    self._api_error("entry_get_restart", symbol=c["symbol"],
                                    link=link, error=str(e))
                cum = _f((order or {}).get("cumExecQty", 0))
                if cum > 0:
                    self._finalize_entry_fill(c, link, cum)
                    continue
            if link:
                c["links"].pop(link, None)
                c["fills"].pop(link, None)
            c.pop("entry_pending", None)
            self.cycles.pop(c["cycle_id"], None)
            self.journal.write("signal_rejected", signal_id=c["signal_id"],
                               symbol=c["symbol"], reason="entry_stale_restart",
                               reject_reason="entry_stale_restart")
            logger.info("рестарт: лимитка входа %s снята, сигнал пропущен",
                        c["symbol"])
        if dropped:
            self._save_state()

    def _startup_reconcile(self) -> None:
        self._drop_stale_pending_entries()
        n_pos, n_orphans = self._reconcile_positions()
        logger.info("startup reconcile: позиций на бирже %d, сирот %d",
                    n_pos, n_orphans)
        active = {cid: c for cid, c in self.cycles.items() if not c.get("closed")}
        if not active:
            return
        symbols = {c["symbol"] for c in active.values()}
        exch_pos: list[rcon.ExchangePosition] = []
        exch_orders: list[rcon.ExchangeOrder] = []
        for sym in symbols:
            try:
                row = self.client.get_position(sym)
                if row:
                    exch_pos.extend(rcon.parse_positions([row]))
                exch_orders.extend(rcon.parse_orders(self.client.open_orders(sym)))
            except Exception as e:
                self._api_error("reconcile",
                                symbol=sym, error=str(e))
        local_pos = [
            rcon.LocalPosition(symbol=c["symbol"], side=c["side"], qty=c["qty"],
                               avg_entry=c["avg_entry"], cycle_id=cid)
            for cid, c in active.items()
        ]
        local_orders = [
            rcon.LocalOrder(symbol=c["symbol"], side=o["side"], qty=o["qty"],
                            price=o.get("price"), reduce_only=o.get(
                                "reduce_only", False),
                            order_link_id=link, kind=o["role"],
                            cycle_id=cid)
            for cid, c in active.items()
            for link, o in c["links"].items()
        ]
        report = rcon.reconcile(local_pos, local_orders, exch_pos, exch_orders)
        summary = rcon.to_dict(report)
        self.journal.write("reconcile", ok=report.ok,
                           discrepancies=len(report.all),
                           actions=summary["actions"])
        logger.info(rcon.render(report))
        for d in report.position_discrepancies:
            if not d.ref_id:
                continue
            c = active.get(d.ref_id)
            if c is None:
                continue
            if d.action == "close_local_cycle":
                # Позиции на бирже нет: сначала пробуем фактический выход
                # (closedPnl/execution), чтобы PnL не считался по tp_price;
                # оценка _finalize_orphan — только если API не ответил.
                self._sync_position(c)
                if not c.get("closed"):
                    self._finalize_orphan(c, "manual")
            elif d.action in ("sync_position", "sync_position_qty",
                              "sync_position_avg") and d.exchange is not None:
                c["qty"] = d.exchange.qty
                c["avg_entry"] = d.exchange.avg_price
                self.journal.write("cycle_synced", cycle_id=c["cycle_id"],
                                   symbol=c["symbol"], qty=c["qty"],
                                   avg_entry=c["avg_entry"])
        for d in report.order_discrepancies:
            if d.action == "recreate_order" and d.local is not None \
                    and d.local.kind == "dca":
                c = active.get(d.local.cycle_id)
                if c and not c.get("closed") and d.local.price and d.ref_id:
                    try:
                        self._place(c, side=c["side"], order_type="Limit",
                                    qty=d.local.qty, price=d.local.price,
                                    reduce_only=False, tif="GTC", role="dca",
                                    link=d.ref_id)
                    except Exception as e:
                        self._api_error("recreate_order",
                                        symbol=c["symbol"], link=d.ref_id,
                                        error=str(e))
            elif d.action == "cancel_exchange_order" and d.ref_id:
                try:
                    self.client.cancel_order(d.symbol, d.ref_id)
                except Exception as e:
                    self._api_error("cancel_exchange",
                                    symbol=d.symbol, link=d.ref_id,
                                    error=str(e))
        self._resync_all_stops()
        self._save_state()

    def _resync_all_stops(self) -> None:
        """После рестарта выставить биржевые стопы всем открытым позициям.

        Позиции, открытые старым кодом (без stop_armed), получают stopLoss
        сразу на старте, а не после первой докупки.
        """
        for c in list(self.cycles.values()):
            if c.get("closed") or c.get("closing"):
                continue
            if not c.get("stop_level") or _f(c.get("qty")) <= 0:
                continue
            if c.get("stop_armed"):
                continue
            self._sync_exchange_stop(c)

    def _finalize_orphan(self, c: dict, default_reason: str) -> None:
        """Цикл без позиции: финализация по closed-pnl, без оценок PnL."""
        self.journal.write("cycle_recovered", cycle_id=c["cycle_id"],
                           symbol=c["symbol"], open_ts=c.get("open_ts"))
        self._finalize_flat_cycle(c, default_reason=default_reason,
                                  position_checked=True)


# ── CLI ──────────────────────────────────────────────────────────────────────


def _self_test(cfg_path: str) -> int:
    checks: list[tuple[str, bool, str]] = []
    dca = bot_config.read_dca_section(cfg_path)
    p = bot_config.dca_params_from_config(dca)
    checks.append(("DcaParams из config.yml валиден", True,
                   f"entry={p.entry_usdt} steps={p.max_docups} tp={p.tp_pct} "
                   f"lev={p.leverage} notional={planned_ladder_notional(p):.1f}"))

    base = _link("BTWUSDT:1:1786907820000")
    checks.append(("sanitize orderLinkId", base == "BTWUSDT_1_1786907820000", base))
    checks.append(("orderLinkId <= 36",
                   len(_link("BTWUSDT:1:1786907820000", "_so9")) <= 36,
                   _link("BTWUSDT:1:1786907820000", "_so9")))

    tp_buy = rbot.tp_price(100.0, "Buy", 1.2, 0.01)  # type: ignore[attr-defined]
    tp_sell = rbot.tp_price(100.0, "Sell", 1.2, 0.01)  # type: ignore[attr-defined]
    checks.append(("tp_price long", abs(tp_buy - 101.2) < 1e-9, str(tp_buy)))
    checks.append(("tp_price short", abs(tp_sell - 98.8) < 1e-9, str(tp_sell)))

    e0 = rbot.take_profit_pct_at(p, 0)  # type: ignore[attr-defined]
    e2 = rbot.take_profit_pct_at(p, 2)  # type: ignore[attr-defined]
    checks.append(("tp_escalation L0/L2", e0 == 1.2 and e2 == 2.0,
                   f"{e0}/{e2}"))

    qty = quantize_qty(20.0 / 0.37, 0.001)
    checks.append(("quantize_qty к шагу 0.001",
                   abs(qty - round(20.0 / 0.37 / 0.001) * 0.001) < 1e-9,
                   str(qty)))

    for name, ok, detail in checks:
        print(("OK   " if ok else "FAIL ") + name + (" — " + detail if detail else ""))
    return 0 if all(ok for _, ok, _ in checks) else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Исполнитель DCA-бота: журнал скринера → ордера Bybit Testnet",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="config/config.yml",
                    help="путь к config.yml (по умолчанию config/config.yml)")
    ap.add_argument("--live", action="store_true",
                    help="реальные ордера на Bybit Testnet (нужны API-ключи); "
                         "без флага — paper-режим, ордера симулируются")
    ap.add_argument("--once", action="store_true",
                    help="один такт (сверка + сигналы + мониторинг) и выход")
    ap.add_argument("--max-signal-age", type=int, default=None,
                    help="порог возраста сигнала в секундах для источников, "
                         "которых нет в bot.max_signal_age_per_source "
                         "(0 — принимать любые; по умолчанию из config: 90)")
    ap.add_argument("--check-config", action="store_true",
                    help="проверить config.yml (все секции) и выйти")
    ap.add_argument("--self-test", action="store_true",
                    help="самопроверка чистой логики (без сети) и выход")
    ap.add_argument("--force", action="store_true",
                    help="не блокировать старт при расхождении часов (FR-032)")
    args = ap.parse_args(argv)

    if args.check_config:
        checks = bot_config.validate_config(args.config)
        for c in checks:
            print(("OK   " if c["ok"] else "FAIL ") + c["name"] +
                  (" — " + c["detail"] if c["detail"] else ""))
        bad = [c for c in checks if not c["ok"]]
        print(f"итог: {len(checks) - len(bad)} ok, {len(bad)} fail")
        return 0 if not bad else 1
    if args.self_test:
        return _self_test(args.config)

    dca_raw = bot_config.read_dca_section(args.config)
    p = bot_config.dca_params_from_config(dca_raw)
    bot_section = bot_config.read_section(args.config, "bot")
    bp = bot_config.bot_params_from_config(bot_section)
    bybit_cfg = BybitConfig.from_dict(
        bot_config.read_section(args.config, "bybit"), env=dict(os.environ))
    sc_raw = bot_config.read_section(args.config, "screener")
    screener_path = str(sc_raw.get("journal_path") or "logs/screener-events.jsonl")
    rg_raw = bot_config.read_section(args.config, "risk_guard")
    # Лимиты циклов на источник: дефолты из кода, значения из config поверх.
    per_src_raw = bot_section.get("max_cycles_per_source") or {}
    if not isinstance(per_src_raw, dict):
        per_src_raw = {}
    max_cycles_per_source = dict(DEFAULT_MAX_CYCLES_PER_SOURCE)
    for _k, _v in per_src_raw.items():
        try:
            max_cycles_per_source[str(_k).strip()] = int(_v)
        except (TypeError, ValueError):
            logger.warning("max_cycles_per_source: %r=%r не число — игнор",
                           _k, _v)
    # Paper-источники: сигналы пишутся в журнал, но не превращаются в ордера.
    paper_raw = bot_section.get("paper_sources") or []
    if isinstance(paper_raw, str):
        paper_raw = [x.strip() for x in paper_raw.split(",") if x.strip()]
    if not isinstance(paper_raw, (list, tuple)):
        paper_raw = []
    paper_sources = [str(x).strip() for x in paper_raw if str(x).strip()]
    # Возраст сигнала: fallback + порог по источникам (dmi5 тикает медленнее).
    age_fallback = int(_f(bot_section.get("max_signal_age_sec")
                          if bot_section.get("max_signal_age_sec") is not None
                          else 90))
    if args.max_signal_age is not None:
        age_fallback = int(args.max_signal_age)
    age_src_raw = bot_section.get("max_signal_age_per_source") or {}
    if not isinstance(age_src_raw, dict):
        age_src_raw = {}
    max_signal_age_per_source = dict(DEFAULT_SIGNAL_MAX_AGE_PER_SOURCE)
    for _k, _v in age_src_raw.items():
        try:
            max_signal_age_per_source[str(_k).strip()] = int(_v)
        except (TypeError, ValueError):
            logger.warning("max_signal_age_per_source: %r=%r не число — игнор",
                           _k, _v)
    # Сторож API: слепой вход, бэкофф монитора, троттлинг журнала ошибок.
    blind_block_sec = _f(bot_section.get("blind_block_sec")
                         if bot_section.get("blind_block_sec") is not None
                         else 60)
    api_error_log_sec = _f(bot_section.get("api_error_log_sec")
                           if bot_section.get("api_error_log_sec") is not None
                           else 60)
    backoff_raw = bot_section.get("monitor_backoff_sec") or [15, 30, 60]
    if not isinstance(backoff_raw, (list, tuple)):
        backoff_raw = [backoff_raw]
    monitor_backoff_sec = tuple(
        float(_f(x)) for x in backoff_raw if _f(x) > 0) or (15.0, 30.0, 60.0)
    blind_probe_sec = _f(bot_section.get("blind_probe_sec")
                         if bot_section.get("blind_probe_sec") is not None
                         else 15)

    mode = "live" if args.live else "paper"
    if mode == "live" and (not bybit_cfg.api_key or not bybit_cfg.api_secret):
        logger.error("--live требует API-ключи Testnet: bybit.api_key/api_secret "
                     "в config.yml или BYBIT_API_KEY/BYBIT_API_SECRET")
        return 1

    # Лента публичных котировок Mainnet для paper-симуляции: PnL считается
    # по реальному движению рынка, а не по замороженным стаканам Testnet.
    feed = None
    if mode == "paper":
        feed = MainnetQuoteFeed(
            ttl_ms=int(_f(dca_raw.get("quote_feed_ttl_ms") or 3000)),
            rest_fallback_after_sec=_f(dca_raw.get("quote_rest_fallback_sec") or 30),
        )
        feed.start()

    client = BybitClient(bybit_cfg) if mode == "live" else PaperClient(
        bybit_cfg, fee_rate=p.fee_rate, feed=feed)

    try:
        offset = client.sync_time()
        skew = abs(offset)
        logger.info("часы: Testnet − local = %d мс", offset)
        if skew > bp.max_clock_skew_ms and not args.force:
            logger.error("расхождение часов с Testnet %d мс > лимита %d мс "
                         "(FR-032): старт запрещён", skew, bp.max_clock_skew_ms)
            return 1
    except Exception as e:
        logger.warning("не удалось проверить часы Testnet: %s", e)

    bot = DcaBot(
        p=p, bp=bp, client=client, mode=mode,
        journal_path=bp.journal_path,
        state_path=os.path.join("logs", "bot-state.json"),
        screener_path=screener_path,
        trailing_enabled=bool(dca_raw.get("trailing_enabled", True)),
        trail_trigger_pct=_f(dca_raw.get("trail_trigger_pct") or 0),
        trail_step_pct=_f(dca_raw.get("trail_step_pct") or 0),
        max_signal_age=age_fallback,
        max_signal_age_per_source=max_signal_age_per_source,
        blind_block_sec=blind_block_sec,
        monitor_backoff_sec=monitor_backoff_sec,
        api_error_log_sec=api_error_log_sec,
        blind_probe_sec=blind_probe_sec,
        exit_maker_enabled=bool(dca_raw.get("exit_maker_enabled", True)),
        exit_maker_timeout_sec=_f(dca_raw.get("exit_maker_timeout_sec") or 15),
        max_exit_slippage_pct=_f(dca_raw.get("max_exit_slippage_pct") or 0.5),
        exit_force_after_sec=_f(dca_raw.get("exit_force_after_sec") or 180),
        entry_maker_enabled=bool(dca_raw.get("entry_maker_enabled", False)),
        entry_maker_timeout_sec=_f(dca_raw.get("entry_maker_timeout_sec") or 60),
        max_entry_slippage_pct=_f(dca_raw.get("max_entry_slippage_pct") or 0),
        short_dca_enabled=bool(dca_raw.get("short_dca_enabled", True)),
        max_cycles_per_source=max_cycles_per_source,
        paper_sources=paper_sources,
        signal_poll_sec=_f(bot_section.get("signal_poll_sec") or 0.5),
        risk_max_consecutive_stops=int(_f(rg_raw.get("max_consecutive_stops") or 0)),
        risk_pause_after_stops_min=int(_f(rg_raw.get("pause_after_stops_min") or 0)),
        risk_day_reset_utc_hour=int(_f(rg_raw.get("day_reset_utc_hour") or 0)),
        risk_max_daily_loss_usdt=_f(rg_raw.get("max_daily_loss_usdt") or 0),
        risk_max_daily_loss_per_symbol_usdt=_f(
            rg_raw.get("max_daily_loss_per_symbol_usdt") or 0),
    )
    logger.info("лимиты циклов: всего %d, по источникам %s; возраст сигнала: %s",
                bp.max_cycles,
                ", ".join(f"{k}={v}" for k, v in
                          sorted(bot.max_cycles_per_source.items())) or "нет",
                ", ".join(f"{k}={v}с" for k, v in
                          sorted(bot.max_signal_age_per_source.items()))
                + f", прочие={bot.max_signal_age or 'выкл'}с")
    logger.info("paper-источники: %s",
                ", ".join(sorted(bot.paper_sources)) or "нет")
    logger.info("вход: %s", (
        f"PostOnly-лимитка по цене сигнала, таймаут "
        f"{bot.entry_maker_timeout_sec:.0f} с (не исполнилось — пропуск)"
        if bot.entry_maker_enabled and bot.entry_maker_timeout_sec > 0
        else "маркет IOC"))
    logger.info("лимит проскальзывания входа: %s; дневной лимит на символ: %s",
                f"{bot.max_entry_slippage_pct:g}%" if bot.max_entry_slippage_pct > 0
                else "выкл",
                f"{bot.risk_max_daily_loss_per_symbol_usdt:g} USDT"
                if bot.risk_max_daily_loss_per_symbol_usdt > 0 else "выкл")
    logger.info("сторож API: слепой вход при деградации монитора %s с "
                "(проверка пробой не реже 1/%s с); бэкофф монитора %s; "
                "журнал ошибок не чаще 1/%s с",
                bot.blind_block_sec or "выкл",
                bot.blind_probe_sec or "выкл",
                "/".join(f"{x:g}" for x in bot.monitor_backoff_sec) + " с",
                bot.api_error_log_sec or "выкл")
    try:
        if args.once:
            bot.once()
        else:
            bot.run()
    finally:
        if feed is not None:
            feed.stop()
    return 0


if __name__ == "__main__":
    _setup_logging()
    sys.exit(main())
