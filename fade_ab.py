#!/usr/bin/env python3
"""fade_ab.py — параллельный A/B зеркальной (fade) стратегии на живых сигналах.

Что делает
----------
Работает рядом с основным ботом, читает тот же журнал скринера
(`screener.journal_path`, по умолчанию `logs/screener-events.jsonl`) и на каждый
новый `signal_sent` из разрешённых источников открывает **бумажную** позицию
в противоположную сторону:

  * вход по живому публичному стакану mainnet: bid1 для fade-Sell,
    ask1 для fade-Buy (цена сигнала не используется как цена входа — именно
    расхождение между ними и есть предмет измерения);
  * стоп `stop_pct` (8 %) от фактического входа, тейк-профита НЕТ;
  * выход по времени `hold_min` (30 минут);
  * издержки `fee_pct` (0.11 % round trip) + `stop_slip_pct` на стопе.

Зачем именно бумага
-------------------
Основной бот торгует те же символы в противоположную сторону. На одном
демо-счёте в one-way режиме позиции схлопнулись бы, а стопы конфликтовали.
Поэтому модуль **никогда** не выставляет ордера и не использует API-ключи:
только публичные `GET /v5/market/tickers` на `api.bybit.com`.

Что пишет
---------
`logs/fade-ab-events.jsonl`: `fade_ab_opened`, `fade_ab_closed`,
`fade_ab_skipped`, `fade_ab_heartbeat`, `fade_ab_config_changed`.
Состояние открытых позиций и offset журнала — в `logs/fade_ab_state.json`;
при старте состояние восстанавливается (или пересобирается из журнала).

Запуск
------
    python3 fade_ab.py --self-test      # быстрые проверки логики
    python3 fade_ab.py --summary        # сводка по накопленному журналу
    python3 fade_ab.py --once           # один такт (отладка)
    python3 fade_ab.py                  # демон (то, что нужно для A/B)

Тесты: `python3 tests/test_fade_ab.py` (без pytest, код 0 = успех).

Спека: `specs/002-fade-ab-shadow/spec.md`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics as st
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import yaml

ROOT = Path(__file__).resolve().parent
KYIV = ZoneInfo("Europe/Kyiv")

# Публичный контур. Ни одного приватного эндпоинта: модуль не торгует.
TICKERS_URL = "https://api.bybit.com/v5/market/tickers"
USER_AGENT = "fade-ab-shadow/1.0"

# Ориентир бэктеста на 1596 сигналах (in-sample): E = +0.327 % на сделку при
# входе по цене сигнала. Константа нужна только для справки в сводке: она
# показывает, сколько от этого ориентира остаётся после реального слиппеджа.
BACKTEST_EDGE_PCT = 0.327


# ── параметры ────────────────────────────────────────────────────────────────


@dataclass
class FadeParams:
    """Параметры гипотезы. Меняются только осознанно — это фиксация A/B."""

    enabled: bool = False
    journal_path: str = "logs/fade-ab-events.jsonl"
    state_path: str = "logs/fade_ab_state.json"
    screener_journal: str = "logs/screener-events.jsonl"
    sources: tuple[str, ...] = ("midcap",)
    notional_usdt: float = 20.0
    stop_pct: float = 8.0
    hold_min: float = 30.0
    fee_pct: float = 0.11
    stop_slip_pct: float = 0.05
    poll_sec: float = 2.0
    max_concurrent: int = 10
    max_spread_pct: float = 1.0
    max_signal_age_sec: float = 120.0
    heartbeat_sec: float = 60.0

    def digest(self) -> str:
        raw = json.dumps(
            {k: v for k, v in asdict(self).items()
             if k not in ("journal_path", "state_path", "screener_journal")},
            sort_keys=True, ensure_ascii=False,
        )
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def load_params(cfg_path: Path | str) -> FadeParams:
    """Читает секцию `fade_ab`; журнал скринера берёт из `screener.journal_path`."""
    path = Path(cfg_path)
    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except OSError:
        cfg = {}
    except yaml.YAMLError:
        cfg = {}
    raw = cfg.get("fade_ab") or {}
    scr = cfg.get("screener") or {}
    p = FadeParams()
    if scr.get("journal_path"):
        p.screener_journal = str(scr["journal_path"])
    if not isinstance(raw, dict):
        return p
    for name in ("journal_path", "state_path", "screener_journal"):
        if raw.get(name):
            setattr(p, name, str(raw[name]))
    if raw.get("sources") is not None:
        p.sources = tuple(str(x) for x in (raw["sources"] or ()))
    for name in ("notional_usdt", "stop_pct", "hold_min", "fee_pct",
                 "stop_slip_pct", "poll_sec", "max_spread_pct",
                 "max_signal_age_sec", "heartbeat_sec"):
        if raw.get(name) is not None:
            try:
                setattr(p, name, float(raw[name]))
            except (TypeError, ValueError):
                pass
    if raw.get("max_concurrent") is not None:
        try:
            p.max_concurrent = int(raw["max_concurrent"])
        except (TypeError, ValueError):
            pass
    p.enabled = bool(raw.get("enabled", False))
    return p


# ── журнал ───────────────────────────────────────────────────────────────────


def _jsonl(path: Path) -> list[dict]:
    out: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        pass
    return out


class JournalWriter:
    """Append-only jsonl. Один flush на запись — журнал читается живым."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def write(self, kind: str, **fields: Any) -> dict:
        rec = {"kind": kind, "ts": int(time.time() * 1000), **fields}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            fh.flush()
        return rec


class JournalTail:
    """Инкрементальное чтение журнала скринера с байтовым offset.

    Устойчиво к пересозданию файла (size < offset → читаем с начала) и к
    старту «с конца», чтобы при первом запуске не обрабатывать историю.
    """

    def __init__(self, path: Path | str, offset: int = 0,
                 seed_from_end: bool = True) -> None:
        self.path = Path(path)
        self.offset = max(0, int(offset))
        self._seeded = offset > 0 or not seed_from_end

    def read_new(self) -> list[dict]:
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if not self._seeded:
            self.offset = size
            self._seeded = True
            return []
        if size < self.offset:
            self.offset = 0
        if size <= self.offset:
            return []
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
                fh.seek(self.offset)
                chunk = fh.read()
                self.offset = fh.tell()
        except OSError:
            return []
        recs: list[dict] = []
        for line in chunk.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                recs.append(rec)
        return recs


# ── котировки ────────────────────────────────────────────────────────────────


class PriceFeed:
    """Публичные котировки mainnet: только GET /v5/market/tickers."""

    def __init__(self, ttl_ms: int = 1000, timeout: float = 8.0,
                 tries: int = 2) -> None:
        self.ttl_ms = ttl_ms
        self.timeout = timeout
        self.tries = tries
        self._cache: dict[str, tuple[int, dict]] = {}

    def quote(self, symbol: str) -> dict | None:
        now = int(time.time() * 1000)
        hit = self._cache.get(symbol)
        if hit and now - hit[0] < self.ttl_ms:
            return hit[1]
        params = urllib.parse.urlencode({"category": "linear", "symbol": symbol})
        url = f"{TICKERS_URL}?{params}"
        last: Exception | None = None
        for attempt in range(self.tries):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = json.load(resp)
                if body.get("retCode") != 0:
                    raise RuntimeError(
                        f"{symbol}: retCode={body.get('retCode')} {body.get('retMsg')}")
                rows = (body.get("result") or {}).get("list") or []
                if not rows:
                    return None
                row = rows[0]
                q = {
                    "bid": float(row.get("bid1Price") or 0),
                    "ask": float(row.get("ask1Price") or 0),
                    "last": float(row.get("lastPrice") or 0),
                    "ts": int(body.get("time") or now),
                }
                if q["bid"] <= 0 or q["ask"] <= 0:
                    return None
                self._cache[symbol] = (now, q)
                return q
            except Exception as exc:  # noqa: BLE001 — сеть/биржа, ретраим
                last = exc
                if attempt + 1 < self.tries:
                    time.sleep(0.3)
        print(f"quote {symbol}: {type(last).__name__}: {last}", file=sys.stderr)
        return None


# ── движок ───────────────────────────────────────────────────────────────────


def fade_side_of(signal_side: str) -> str | None:
    if signal_side == "Buy":
        return "Sell"
    if signal_side == "Sell":
        return "Buy"
    return None


def source_of(signal_id: str) -> str:
    return "dmi5" if ":dmi5:" in str(signal_id) else "midcap"


def executable_entry(side: str, q: dict) -> float:
    """Вход по стакану: продаём в bid, покупаем из ask."""
    return float(q["bid"] if side == "Sell" else q["ask"])


def executable_exit(side: str, q: dict) -> float:
    """Выход по стакану: закрываем Sell по ask, Buy по bid."""
    return float(q["ask"] if side == "Sell" else q["bid"])


def stop_level(side: str, entry: float, stop_pct: float) -> float:
    return entry * (1 + stop_pct / 100) if side == "Sell" else entry * (1 - stop_pct / 100)


def stop_hit(side: str, price: float, level: float) -> bool:
    return price >= level if side == "Sell" else price <= level


def stop_fill(side: str, level: float, slip_pct: float) -> float:
    """Стоп исполняется хуже уровня на slip_pct."""
    return level * (1 + slip_pct / 100) if side == "Sell" else level * (1 - slip_pct / 100)


def pnl_pct(side: str, entry: float, exit_price: float, fee_pct: float) -> float:
    direction = -1 if side == "Sell" else 1
    return direction * (exit_price - entry) / entry * 100 - fee_pct


class FadeShadow:
    """Бумажный контур. Не знает про API-ключи и не умеет торговать."""

    def __init__(self, params: FadeParams, feed: PriceFeed,
                 journal: JournalWriter, clock: Callable[[], float] = time.time,
                 seed_from_end: bool = True) -> None:
        self.p = params
        self.feed = feed
        self.journal = journal
        self.clock = clock
        self.open: dict[str, dict] = {}
        self.seen: set[str] = set()
        self.stats = {"signals": 0, "opened": 0, "skipped": 0, "closed": 0,
                      "errors": 0}
        self._state_path = Path(params.state_path)
        saved_offset = self._load_state()
        self.tail = JournalTail(params.screener_journal, offset=saved_offset,
                                seed_from_end=seed_from_end)
        if not self.open:
            self._rebuild_open_from_journal()
        self._note_config()

    # ── состояние ────────────────────────────────────────────────────────────

    def _now_ms(self) -> int:
        return int(self.clock() * 1000)

    def _load_state(self) -> int:
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        for sid, pos in (raw.get("open") or {}).items():
            if isinstance(pos, dict):
                p = dict(pos)
                # дедлайн прошёл, пока процесс лежал — закрываем как recovered
                if int(p.get("deadline_ts") or 0) < self._now_ms():
                    p["recovered"] = True
                self.open[str(sid)] = p
                self.seen.add(str(sid))
        return int(raw.get("offset") or 0)

    def _save_state(self) -> None:
        payload = {"offset": self.tail.offset, "open": self.open,
                   "params_digest": self.p.digest(),
                   "saved_at": self._now_ms()}
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._state_path)

    def _rebuild_open_from_journal(self) -> None:
        """Страховка: если state-файл потерян, поднимаем позиции из журнала."""
        opened: dict[str, dict] = {}
        closed: set[str] = set()
        for rec in _jsonl(self.journal.path):
            sid = str(rec.get("signal_id") or "")
            if not sid:
                continue
            if rec.get("kind") == "fade_ab_opened":
                opened[sid] = {
                    "signal_id": sid,
                    "symbol": rec.get("symbol"),
                    "side": rec.get("side"),
                    "entry_price": rec.get("entry_price"),
                    "signal_price": rec.get("signal_price"),
                    "stop_level": rec.get("stop_level"),
                    "opened_ts": rec.get("ts"),
                    "deadline_ts": rec.get("deadline_ts"),
                    "notional_usdt": rec.get("notional_usdt"),
                    "mae_pct": 0.0,
                    "mfe_pct": 0.0,
                    "source": rec.get("source"),
                    "rank": rec.get("rank"),
                    "natr": rec.get("natr"),
                }
            elif rec.get("kind") == "fade_ab_closed":
                closed.add(sid)
            elif rec.get("kind") == "fade_ab_skipped":
                self.seen.add(sid)
        for sid in closed:
            opened.pop(sid, None)
            self.seen.add(sid)
        self.open.update(opened)
        self.seen.update(opened)

    def _note_config(self) -> None:
        """Фиксирует смену параметров: иначе A/B недействителен."""
        digest = self.p.digest()
        last = None
        for rec in reversed(_jsonl(self.journal.path)):
            if rec.get("kind") in ("fade_ab_opened", "fade_ab_closed"):
                last = rec.get("params_digest")
                break
        if last and last != digest:
            self.journal.write("fade_ab_config_changed", old=last, new=digest,
                               params=self._params_view())

    def _params_view(self) -> dict:
        return {
            "stop_pct": self.p.stop_pct,
            "hold_min": self.p.hold_min,
            "fee_pct": self.p.fee_pct,
            "stop_slip_pct": self.p.stop_slip_pct,
            "sources": list(self.p.sources),
            "notional_usdt": self.p.notional_usdt,
        }

    # ── сигналы ──────────────────────────────────────────────────────────────

    def on_signal(self, rec: dict, now_ms: int | None = None) -> str:
        """Возвращает код результата: opened / duplicate / stale / ..."""
        now_ms = self._now_ms() if now_ms is None else now_ms
        if rec.get("kind") != "signal_sent":
            return "ignored"
        sig = rec.get("signal")
        if not isinstance(sig, dict):
            return "ignored"
        sid = str(sig.get("signal_id") or "")
        symbol = str(sig.get("symbol") or "")
        side = fade_side_of(str(sig.get("side") or ""))
        self.stats["signals"] += 1
        if not sid or not symbol or side is None:
            return self._skip(sid, symbol, "bad_signal", now_ms)
        if sid in self.seen or sid in self.open:
            return "duplicate"
        src = source_of(sid)
        if self.p.sources and src not in self.p.sources:
            return self._skip(sid, symbol, "source_not_enabled", now_ms, src=src)
        # Возраст считаем по времени ЗАПИСИ в журнал (rec.ts), а не по
        # signal.ts: signal.ts — это начало 1m-свечи, то есть сигнал всегда
        # «старше» на 60–120 с ещё до того, как мы его прочитали. С rec.ts
        # возраст честно показывает, насколько отстал наш такт.
        sig_ts = int(rec.get("ts") or sig.get("ts") or 0)
        if sig_ts and now_ms - sig_ts > self.p.max_signal_age_sec * 1000:
            return self._skip(sid, symbol, "stale_signal", now_ms, src=src)
        if len(self.open) >= self.p.max_concurrent:
            return self._skip(sid, symbol, "max_concurrent", now_ms, src=src)

        q = self.feed.quote(symbol)
        if not q:
            return self._skip(sid, symbol, "no_quote", now_ms, src=src)
        entry = executable_entry(side, q)
        if entry <= 0:
            return self._skip(sid, symbol, "no_quote", now_ms, src=src)
        spread_pct = (q["ask"] - q["bid"]) / q["bid"] * 100
        if spread_pct > self.p.max_spread_pct:
            return self._skip(sid, symbol, "spread_too_wide", now_ms, src=src,
                              spread_pct=round(spread_pct, 4))

        signal_price = float(sig.get("price") or 0)
        diag = sig.get("diagnostics") or {}
        natr = sig.get("natr")
        if natr is None:
            natr = diag.get("natr", sig.get("atr"))
        direction = -1 if side == "Sell" else 1
        slip = ((entry - signal_price) / signal_price * 100 * direction
                if signal_price else 0.0)
        level = stop_level(side, entry, self.p.stop_pct)
        pos = {
            "signal_id": sid, "symbol": symbol, "side": side,
            "entry_price": entry, "signal_price": signal_price,
            "stop_level": level, "opened_ts": now_ms,
            "deadline_ts": now_ms + int(self.p.hold_min * 60_000),
            "notional_usdt": self.p.notional_usdt,
            "mae_pct": 0.0, "mfe_pct": 0.0,
            "source": src, "rank": sig.get("rank"), "natr": natr,
        }
        self.open[sid] = pos
        self.seen.add(sid)
        self.stats["opened"] += 1
        self.journal.write(
            "fade_ab_opened", params_digest=self.p.digest(),
            signal_id=sid, symbol=symbol, side=side,
            signal_side=sig.get("side"), signal_price=signal_price,
            entry_price=entry, slip_pct=round(slip, 4),
            stop_level=level, deadline_ts=pos["deadline_ts"],
            notional_usdt=self.p.notional_usdt, source=src,
            rank=sig.get("rank"), natr=natr,
            bid=q["bid"], ask=q["ask"],
        )
        self._save_state()
        return "opened"

    def _skip(self, sid: str, symbol: str, reason: str, now_ms: int,
              **extra: Any) -> str:
        self.stats["skipped"] += 1
        if sid:
            self.seen.add(sid)
        self.journal.write("fade_ab_skipped", signal_id=sid or None,
                           symbol=symbol or None, reason=reason, **extra)
        return reason

    # ── сопровождение ────────────────────────────────────────────────────────

    def tick(self, now_ms: int | None = None) -> list[str]:
        """Один проход по открытым позициям. Возвращает список закрытий."""
        now_ms = self._now_ms() if now_ms is None else now_ms
        closed: list[str] = []
        for sid, pos in list(self.open.items()):
            q = self.feed.quote(pos["symbol"])
            if not q:
                continue
            entry = float(pos["entry_price"])
            side = pos["side"]
            direction = -1 if side == "Sell" else 1
            move = direction * (q["last"] - entry) / entry * 100
            # MFE — лучший ход в нашу сторону, MAE — худший.
            pos["mfe_pct"] = round(max(float(pos.get("mfe_pct") or 0.0), move), 4)
            pos["mae_pct"] = round(min(float(pos.get("mae_pct") or 0.0), move), 4)
            exit_px = executable_exit(side, q)
            if stop_hit(side, exit_px, float(pos["stop_level"])):
                self._close(pos, stop_fill(side, float(pos["stop_level"]),
                                           self.p.stop_slip_pct), "sl", now_ms)
                closed.append(sid)
            elif now_ms >= int(pos["deadline_ts"]):
                reason = "recovered" if pos.get("recovered") else "timeout"
                self._close(pos, exit_px, reason, now_ms)
                closed.append(sid)
        return closed

    def _close(self, pos: dict, exit_price: float, reason: str,
               now_ms: int) -> None:
        entry = float(pos["entry_price"])
        pct = pnl_pct(pos["side"], entry, exit_price, self.p.fee_pct)
        usdt = float(pos.get("notional_usdt") or self.p.notional_usdt) * pct / 100
        self.stats["closed"] += 1
        self.journal.write(
            "fade_ab_closed", params_digest=self.p.digest(),
            signal_id=pos["signal_id"], symbol=pos["symbol"], side=pos["side"],
            entry_price=entry, exit_price=exit_price, exit_reason=reason,
            stop_level=pos.get("stop_level"),
            signal_price=pos.get("signal_price"),
            pnl=round(usdt, 4), pnl_pct=round(pct, 4),
            mae_pct=pos.get("mae_pct", 0.0), mfe_pct=pos.get("mfe_pct", 0.0),
            duration_ms=now_ms - int(pos.get("opened_ts") or now_ms),
            notional_usdt=pos.get("notional_usdt"),
            source=pos.get("source"), rank=pos.get("rank"),
            natr=pos.get("natr"),
        )
        self.open.pop(pos["signal_id"], None)
        self._save_state()

    # ── один такт ────────────────────────────────────────────────────────────

    def step(self) -> dict:
        now_ms = self._now_ms()
        handled = 0
        for rec in self.tail.read_new():
            self.on_signal(rec, now_ms)
            handled += 1
        closed = self.tick(now_ms)
        if handled or closed:
            self._save_state()
        return {"signals": handled, "closed": len(closed),
                "open": len(self.open)}


# ── сводка ───────────────────────────────────────────────────────────────────


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * q))]


def summary(journal_path: Path | str) -> dict:
    recs = _jsonl(Path(journal_path))
    closed = [r for r in recs if r.get("kind") == "fade_ab_closed"]
    opened = [r for r in recs if r.get("kind") == "fade_ab_opened"]
    skipped: dict[str, int] = defaultdict(int)
    for r in recs:
        if r.get("kind") == "fade_ab_skipped":
            skipped[str(r.get("reason"))] += 1
    vals = [float(r.get("pnl_pct") or 0.0) for r in closed]
    usdt = [float(r.get("pnl") or 0.0) for r in closed]
    n = len(vals)
    out: dict[str, Any] = {
        "n_opened": len(opened), "n_closed": n,
        "n_open": max(0, len(opened) - n),
        "skipped": dict(skipped),
        "sum_pct": sum(vals), "sum_usdt": sum(usdt),
        "mean_pct": st.mean(vals) if vals else 0.0,
        "median_pct": st.median(vals) if vals else 0.0,
        "se": (st.stdev(vals) / n ** 0.5) if n > 1 else 0.0,
        "win_rate": (sum(1 for v in vals if v > 0) / n) if n else 0.0,
        "pf": (sum(v for v in vals if v > 0) / -sum(v for v in vals if v < 0)
               if any(v < 0 for v in vals) else None),
        "slip_mean": 0.0,
        "by_reason": dict(defaultdict(int)),
        "by_side": {}, "by_source": {},
        "worst": min(vals) if vals else 0.0,
        "best": max(vals) if vals else 0.0,
    }
    reasons: dict[str, int] = defaultdict(int)
    for r in closed:
        reasons[str(r.get("exit_reason"))] += 1
    out["by_reason"] = dict(reasons)
    slips = [float(r.get("slip_pct") or 0.0) for r in opened if r.get("slip_pct") is not None]
    out["slip_mean"] = st.mean(slips) if slips else 0.0
    out["slip_median"] = st.median(slips) if slips else 0.0
    for key, bucket in (("side", "by_side"), ("source", "by_source")):
        g: dict[str, list[float]] = defaultdict(list)
        for r in closed:
            g[str(r.get(key))].append(float(r.get("pnl_pct") or 0.0))
        out[bucket] = {k: {"n": len(v), "mean_pct": st.mean(v)} for k, v in g.items()}

    # эквити и просадка
    eq = peak = dd = 0.0
    for v in vals:
        eq += v
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    out["max_dd_pct"] = dd
    # E с равным весом дня (сигналы внутри дня коррелированы)
    by_day: dict[str, list[float]] = defaultdict(list)
    for r in closed:
        ts = r.get("ts") or 0
        try:
            day = datetime.fromtimestamp(int(ts) / 1000, KYIV).strftime("%Y-%m-%d")
        except (ValueError, OSError):
            day = "?"
        by_day[day].append(float(r.get("pnl_pct") or 0.0))
    if len(by_day) > 1:
        dm = [st.mean(v) for v in by_day.values()]
        out["days"] = len(dm)
        out["mean_pct_by_day"] = st.mean(dm)
        out["se_by_day"] = st.stdev(dm) / len(dm) ** 0.5
        out["pos_days"] = sum(1 for x in dm if x > 0)
    # ── слиппедж → скорректированный E ───────────────────────────────────
    # PnL в журнале уже посчитан от фактической цены входа, то есть слиппедж
    # в нём УЖЕ учтён. Здесь восстанавливаем второй срез: каким был бы PnL,
    # если бы вход случился по цене сигнала — ровно так считал бэктест.
    # Для зеркальной Sell: entry ниже сигнала → slip > 0 (плохо) → pnl ниже,
    # поэтому pnl_at_signal ≈ pnl + slip (линейно, при slip в единицах %).
    slip_by_sid = {str(r.get("signal_id")): float(r.get("slip_pct") or 0.0)
                   for r in opened if r.get("slip_pct") is not None}
    paired = [(float(r.get("pnl_pct") or 0.0),
               slip_by_sid[str(r.get("signal_id"))],
               float(r.get("notional_usdt") or 0.0))
              for r in closed if str(r.get("signal_id")) in slip_by_sid]
    out["n_paired"] = len(paired)
    if paired:
        p_pnls = [p for p, _, _ in paired]
        p_slips = [sl for _, sl, _ in paired]
        out["slip_closed_mean"] = st.mean(p_slips)
        out["slip_closed_median"] = st.median(p_slips)
        out["slip_cost_usdt"] = sum(sl / 100 * notional for _, sl, notional in paired)
        out["slip_adverse_n"] = sum(1 for sl in p_slips if sl > 0)
        out["mean_pct_at_signal"] = st.mean(
            [p + sl for p, sl in zip(p_pnls, p_slips, strict=False)])
        out["backtest_edge_net"] = BACKTEST_EDGE_PCT - st.mean(p_slips)
    return out


def print_summary(s: dict) -> None:
    print(f"сделок закрыто: {s['n_closed']}  (открыто {s['n_open']}, "
          f"всего входов {s['n_opened']})")
    if not s["n_closed"]:
        print("пока нечего считать")
        return
    print(f"E на сделку: {s['mean_pct']:+.3f}% ±{1.96 * s['se']:.3f}  "
          f"медиана {s['median_pct']:+.2f}%")
    pf = "n/a" if s["pf"] is None else f"{s['pf']:.2f}"
    print(f"сумма: {s['sum_pct']:+.1f}% ({s['sum_usdt']:+.2f} USDT)  "
          f"win rate {100 * s['win_rate']:.0f}%  PF {pf}")
    print(f"просадка: {s['max_dd_pct']:+.0f}%  худшая {s['worst']:+.1f}%  "
          f"лучшая {s['best']:+.1f}%")
    print(f"слиппедж входа: средний {s['slip_mean']:+.3f}%  "
          f"медиана {s['slip_median']:+.3f}%")
    if s.get("n_paired"):
        np_ = s["n_paired"]
        print(f"  по закрытым ({np_}): средний {s['slip_closed_mean']:+.3f}%  "
              f"медиана {s['slip_closed_median']:+.3f}%  "
              f"неблагоприятный у {s['slip_adverse_n']}/{np_}")
        print(f"  цена слиппеджа: {s['slip_cost_usdt']:+.2f} USDT на "
              f"{np_} сделках")
        print(f"  E при входе по цене сигнала (как в бэктесте): "
              f"{s['mean_pct_at_signal']:+.3f}%  → фактический {s['mean_pct']:+.3f}% "
              f"(слиппедж снял {abs(s['slip_closed_mean']):.3f} п.п.)")
        print(f"  ориентир бэктеста {BACKTEST_EDGE_PCT:+.3f}% минус слиппедж "
              f"{abs(s['slip_closed_mean']):.3f} п.п. = {s['backtest_edge_net']:+.3f}% "
              f"ожидаемо на живых входах")
    if "days" in s:
        print(f"по дням ({s['days']}): E={s['mean_pct_by_day']:+.3f}% "
              f"±{1.96 * s['se_by_day']:.3f}  плюсовых дней {s['pos_days']}/{s['days']}")
    print(f"выходы: {s['by_reason']}")
    if s["skipped"]:
        print(f"пропуски: {s['skipped']}")
    for lbl in ("by_side", "by_source"):
        if s[lbl]:
            print(f"  {lbl}: " + ", ".join(
                f"{k} n={v['n']} E={v['mean_pct']:+.2f}%"
                for k, v in s[lbl].items()))


# ── CLI ──────────────────────────────────────────────────────────────────────


def _self_test() -> int:
    """Быстрые проверки формул и запретов. Полный набор — tests/test_fade_ab.py."""
    ok = True

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and cond
        print(("OK   " if cond else "FAIL ") + name + (" — " + detail if detail else ""))

    check("сторона зеркала", fade_side_of("Buy") == "Sell" and fade_side_of("Sell") == "Buy")
    check("источник по signal_id", source_of("X:dmi5:1") == "dmi5"
          and source_of("X:1:1") == "midcap")
    check("стоп Sell выше входа", abs(stop_level("Sell", 100, 8) - 108) < 1e-9)
    check("стоп Buy ниже входа", abs(stop_level("Buy", 100, 8) - 92) < 1e-9)
    check("PnL Sell в плюс", abs(pnl_pct("Sell", 100, 92, 0.11) - 7.89) < 1e-9)
    check("PnL Buy в плюс", abs(pnl_pct("Buy", 100, 108, 0.11) - 7.89) < 1e-9)
    check("слиппедж стопа Sell",
          abs(stop_fill("Sell", 108, 0.05) - 108.054) < 1e-9)
    src = Path(__file__).read_text(encoding="utf-8")
    # токены собираем из частей, иначе проверка находит саму себя в исходнике
    forbidden = ("v5/" + "order", "api-" + "demo", "api-" + "testnet")
    check("нет приватных эндпоинтов",
          all(tok not in src for tok in forbidden))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fade A/B shadow (paper only)")
    ap.add_argument("--config", default=str(ROOT / "config" / "config.yml"))
    ap.add_argument("--summary", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--replay", action="store_true",
                    help="читать журнал с начала, а не с текущего конца")
    a = ap.parse_args(argv)

    if a.self_test:
        return _self_test()

    params = load_params(a.config)
    journal_path = Path(params.journal_path)
    if not journal_path.is_absolute():
        journal_path = ROOT / journal_path
    if a.summary:
        print_summary(summary(journal_path))
        return 0

    if not params.enabled:
        print("fade_ab.enabled: false — модуль выключен в конфиге", file=sys.stderr)
        return 0

    state_path = Path(params.state_path)
    if not state_path.is_absolute():
        state_path = ROOT / state_path
    params.state_path = str(state_path)
    if not Path(params.screener_journal).is_absolute():
        params.screener_journal = str(ROOT / params.screener_journal)

    engine = FadeShadow(params, PriceFeed(), JournalWriter(journal_path),
                        seed_from_end=not a.replay)
    print(f"fade_ab: старт, журнал {journal_path}, открытых {len(engine.open)}, "
          f"параметры {params.digest()} ({engine._params_view()})")
    last_hb = 0.0
    while True:
        try:
            res = engine.step()
            if res["signals"] or res["closed"]:
                print(f"  такт: сигналов {res['signals']}, закрыто {res['closed']}, "
                      f"открыто {res['open']}")
            now = time.time()
            if now - last_hb >= params.heartbeat_sec:
                last_hb = now
                engine.journal.write("fade_ab_heartbeat", open=len(engine.open),
                                     stats=engine.stats)
        except KeyboardInterrupt:
            print("fade_ab: остановка по Ctrl+C")
            engine._save_state()
            return 0
        except Exception as exc:  # noqa: BLE001 — демон не должен падать
            engine.stats["errors"] += 1
            print(f"fade_ab: ошибка такта {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            time.sleep(params.poll_sec)
        if a.once:
            return 0
        time.sleep(params.poll_sec)


if __name__ == "__main__":
    raise SystemExit(main())
