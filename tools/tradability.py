#!/usr/bin/env python3
"""Список символов, по которым биржа уже отказала в сделке (делистинг и т.п.).

Зачем: часть ограничений Bybit не видна в `/v5/market/instruments-info`
(у делистингуемого PTBUSDT `status: Trading`, `symbolType: innovation`), и
узнать о них можно только по отказу при выставлении ордера:
  * 30228 — No new positions during delisting;
  * 110126 — You must sign the required agreement before trading this contract.
Поэтому исполнитель, получив такой отказ, кладёт символ сюда, а скринер
перестаёт по нему сигналить (иначе сигналы уходят в пустоту и жгут лимиты).

Формат data/untradable.json:
    {"PTBUSDT": {"reason": "delisting", "retcode": "30228", "ts": 1793348282}}

Записи живут DENY_TTL_SEC (по умолчанию 7 дней), чтобы после снятия
ограничения символ сам вернулся в работу без ручной чистки.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DENY_PATH = ROOT / "data" / "untradable.json"
DENY_TTL_SEC = 7 * 24 * 3600.0


def load(path: Path | None = None, now: float | None = None) -> dict[str, dict[str, Any]]:
    """Активные записи; просроченные молча отбрасываются."""
    p = Path(path or DENY_PATH)
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - битый файл не должен ронять скринер
        return {}
    if not isinstance(raw, dict):
        return {}
    now = time.time() if now is None else now
    out: dict[str, dict[str, Any]] = {}
    for sym, rec in raw.items():
        if not isinstance(rec, dict):
            continue
        ts = float(rec.get("ts") or 0.0)
        if now - ts > DENY_TTL_SEC:
            continue
        out[str(sym)] = rec
    return out


def is_blocked(symbol: str, path: Path | None = None, now: float | None = None) -> str | None:
    """Причина блокировки или None."""
    rec = load(path, now).get(symbol)
    if not rec:
        return None
    return str(rec.get("reason") or "untradable")


def add(symbol: str, reason: str, retcode: str | int | None = None,
        path: Path | None = None, ttl_sec: float | None = None,
        now: float | None = None) -> None:
    """Дописать/обновить запись. Ошибки записи не пробрасываются."""
    p = Path(path or DENY_PATH)
    now = time.time() if now is None else now
    ttl = DENY_TTL_SEC if ttl_sec is None else ttl_sec
    try:
        current = load(p, now)
        current[str(symbol)] = {
            "reason": str(reason),
            "retcode": str(retcode) if retcode is not None else None,
            "ts": now,
            "expires_ts": now + ttl,
        }
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:  # noqa: BLE001
        pass


def prune(path: Path | None = None, now: float | None = None) -> int:
    """Удалить просроченные записи, вернуть сколько осталось."""
    p = Path(path or DENY_PATH)
    if not p.exists():
        return 0
    alive = load(p, now)
    try:
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(alive, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:  # noqa: BLE001
        pass
    return len(alive)
