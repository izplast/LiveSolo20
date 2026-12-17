#!/usr/bin/env python3
"""Paper-исходы midcap и контрфактуал отказов по проскальзыванию.

Что считает:

1. ``paper`` — сигналы, которые бот только журналировал (``signal_paper``,
   midcap в ``bot.paper_sources``). Виртуальный вход по первой 1m-свече после
   ``received_ts``, TP = ``take_profit_pct``, стоп = clamp(NATR × sl_atr_mult,
   sl_min_pct, sl_max_pct) — та же геометрия, что у live-циклов.
2. ``slippage`` — сигналы, отклонённые проверкой ``max_entry_slippage_pct``
   (``signal_rejected`` / ``reject_reason=entry_slippage``). Виртуальный вход
   по ``venue_price`` (цена, которую видел исполнитель в момент отказа) —
   отвечает на вопрос «если бы догнали, было бы лучше?».

Данные: ``logs/bot-events.jsonl`` + NATR из ``logs/screener-events.jsonl``
(по ``signal_id``), свечи — публичный Bybit linear 1m. Издержки как в
``fade_shadow``/геометрии: 0.055 % за сторону, стоп с проскальзыванием 0.3 %.
Если TP и SL задеты в одной свече, побеждает стоп (консервативно).

Скрипт ничего не выставляет на бирже. Запуск:

    python3 tools/paper_outcomes.py                # paper + slippage
    python3 tools/paper_outcomes.py --what paper
    python3 tools/paper_outcomes.py --save tools/paper_outcomes_2026-12-17.json
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import yaml

ROOT = Path(__file__).resolve().parent.parent
JOURNAL = ROOT / "logs" / "bot-events.jsonl"
SCREENER = ROOT / "logs" / "screener-events.jsonl"
CONFIG = ROOT / "config" / "config.yml"
API = "https://api.bybit.com"
CATEGORY = "linear"
INTERVAL = "1"
HOLD_MIN = 240
FEE_RATE = 0.00055
STOP_SLIP = 0.003
KYIV = timezone.utc  # метки в выводе — UTC, чтобы не зависеть от tzdata


def _jsonl(path: Path) -> Iterable[dict[str, Any]]:
    try:
        fh = open(path, "r", encoding="utf-8")
    except FileNotFoundError:
        return
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                yield rec


def load_params() -> dict[str, float]:
    with open(CONFIG, "r", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    dca = cfg.get("dca") or {}
    return {
        "tp_pct": float(dca.get("take_profit_pct", 1.2)),
        "sl_atr_mult": float(dca.get("sl_atr_mult", 0.0)),
        "sl_min_pct": float(dca.get("sl_min_pct", 1.0)),
        "sl_max_pct": float(dca.get("sl_max_pct", 8.0)),
        "hard_sl_pct": float(dca.get("hard_sl_pct", 2.5)),
    }


def natr_by_signal() -> dict[str, float]:
    out: dict[str, float] = {}
    for rec in _jsonl(SCREENER):
        if rec.get("kind") != "signal_sent":
            continue
        sig = rec.get("signal")
        if not isinstance(sig, dict):
            continue
        sid = sig.get("signal_id")
        if not sid:
            continue
        raw = sig.get("atr")
        if raw is None:
            raw = (sig.get("diagnostics") or {}).get("natr")
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if val > 0:
            out[str(sid)] = val
    return out


def stop_pct(params: dict[str, float], natr: float | None) -> float:
    mult = params["sl_atr_mult"]
    if mult > 0 and natr is not None:
        return min(max(natr * mult, params["sl_min_pct"]), params["sl_max_pct"])
    return params["hard_sl_pct"]


def fetch_klines(symbol: str, start_ms: int, end_ms: int,
                 tries: int = 3) -> list[list[Any]]:
    params = {
        "category": CATEGORY, "symbol": symbol, "interval": INTERVAL,
        "start": int(start_ms), "end": int(end_ms), "limit": 1000,
    }
    url = f"{API}/v5/market/kline?{urllib.parse.urlencode(params)}"
    last: Exception | None = None
    for attempt in range(1, tries + 1):
        try:
            with urllib.request.urlopen(url, timeout=20) as resp:
                payload = json.load(resp)
            if payload.get("retCode") != 0:
                raise RuntimeError(
                    f"retCode={payload.get('retCode')} {payload.get('retMsg')}")
            rows = payload["result"]["list"]
            bars = [[int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                     float(r[4]), float(r[5])] for r in rows]
            bars.sort(key=lambda b: b[0])
            return bars
        except Exception as exc:  # noqa: BLE001 — сеть/делистинг
            last = exc
            if attempt < tries:
                time.sleep(1.0 * attempt)
    raise RuntimeError(f"{symbol}: kline fetch failed: {last}")


def simulate(bars: list[list[Any]], entry_ts: int, entry_price: float,
             side: str, tp_pct: float, sl_pct: float) -> dict[str, Any] | None:
    index = next((i for i, b in enumerate(bars) if int(b[0]) >= entry_ts), None)
    if index is None:
        return None
    segment = bars[index:index + HOLD_MIN]
    if not segment:
        return None
    direction = 1 if side == "Buy" else -1
    entry = float(entry_price) if entry_price > 0 else float(segment[0][1])
    if entry <= 0:
        return None
    tp_price = entry * (1 + direction * tp_pct / 100)
    sl_price = entry * (1 - direction * sl_pct / 100)

    exit_reason = "timeout"
    exit_price = float(segment[-1][4])
    held_min = len(segment)
    for idx, bar in enumerate(segment):
        high, low = float(bar[2]), float(bar[3])
        hit_sl = low <= sl_price if direction == 1 else high >= sl_price
        hit_tp = high >= tp_price if direction == 1 else low <= tp_price
        if hit_sl:
            exit_reason = "sl"
            exit_price = sl_price * (1 - direction * STOP_SLIP)
            held_min = idx + 1
            break
        if hit_tp:
            exit_reason = "tp"
            exit_price = tp_price
            held_min = idx + 1
            break

    gross_pct = direction * (exit_price / entry - 1) * 100
    net_pct = gross_pct - 2 * FEE_RATE * 100
    return {
        "entry_price": entry, "exit_price": exit_price,
        "exit_reason": exit_reason, "held_min": held_min,
        "gross_pct": gross_pct, "net_pct": net_pct,
    }


def load_paper() -> list[dict[str, Any]]:
    out = []
    for rec in _jsonl(JOURNAL):
        if rec.get("kind") != "signal_paper":
            continue
        out.append({
            "signal_id": rec.get("signal_id"), "symbol": rec.get("symbol"),
            "side": rec.get("side"), "source": rec.get("source"),
            "signal_price": rec.get("signal_price"),
            "entry_ts": int(rec.get("received_ts") or rec.get("ts_signal") or 0),
            "would_filter": rec.get("would_filter"),
        })
    return out


def load_slippage() -> list[dict[str, Any]]:
    out = []
    for rec in _jsonl(JOURNAL):
        if rec.get("kind") != "signal_rejected":
            continue
        if rec.get("reject_reason") != "entry_slippage":
            continue
        out.append({
            "signal_id": rec.get("signal_id"), "symbol": rec.get("symbol"),
            "side": None,  # side берём из screener-events
            "signal_price": rec.get("signal_price"),
            "venue_price": rec.get("venue_price"),
            "slippage_pct": rec.get("slippage_pct"),
            "entry_ts": int(rec.get("ts") or 0),
        })
    return out


def sides_from_screener() -> dict[str, str]:
    out: dict[str, str] = {}
    for rec in _jsonl(SCREENER):
        if rec.get("kind") != "signal_sent":
            continue
        sig = rec.get("signal") or {}
        if sig.get("signal_id") and sig.get("side"):
            out[str(sig["signal_id"])] = str(sig["side"])
    return out


def summarize(rows: list[dict[str, Any]], label: str) -> dict[str, Any]:
    vals = [r["net_pct"] for r in rows]
    n = len(vals)
    if not n:
        print(f"\n{label}: нет данных")
        return {"label": label, "n": 0}
    mean = statistics.fmean(vals)
    sd = statistics.pstdev(vals) if n > 1 else 0.0
    se = sd / math.sqrt(n) if n else 0.0
    wins = [v for v in vals if v > 0]
    losses = [-v for v in vals if v < 0]
    pf = (sum(wins) / sum(losses)) if losses else None
    tp = sum(1 for r in rows if r["exit_reason"] == "tp")
    sl = sum(1 for r in rows if r["exit_reason"] == "sl")
    to = sum(1 for r in rows if r["exit_reason"] == "timeout")
    print(f"\n{label}: n={n}  avg={mean:+.4f}%  "
          f"ДИ95=[{mean - 1.96 * se:+.4f}, {mean + 1.96 * se:+.4f}]  "
          f"WR={len(wins) / n * 100:.1f}%  PF={pf if pf is not None else 'inf'}  "
          f"TP={tp} SL={sl} timeout={to}  сумма={sum(vals):+.2f}%")
    return {
        "label": label, "n": n, "avg_net_pct": mean, "sd": sd,
        "ci95": [mean - 1.96 * se, mean + 1.96 * se],
        "wr_pct": len(wins) / n * 100, "pf": pf,
        "tp": tp, "sl": sl, "timeout": to, "sum_net_pct": sum(vals),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--what", choices=["paper", "slippage", "both"],
                    default="both")
    ap.add_argument("--save", default="")
    args = ap.parse_args()

    params = load_params()
    natr = natr_by_signal()
    sides = sides_from_screener()
    print(f"TP={params['tp_pct']:g}%  стоп=NATR×{params['sl_atr_mult']:g} "
          f"clamp[{params['sl_min_pct']:g},{params['sl_max_pct']:g}]  "
          f"издержки={2 * FEE_RATE * 100:.2f}% + стоп-слип {STOP_SLIP * 100:g}%  "
          f"горизонт={HOLD_MIN} мин")

    result: dict[str, Any] = {"generated_utc": datetime.now(KYIV).isoformat()}
    summary_rows: list[dict[str, Any]] = []

    if args.what in ("paper", "both"):
        rows = load_paper()
        print(f"\npaper-сигналов: {len(rows)}")
        done: list[dict[str, Any]] = []
        skipped: list[str] = []
        for r in rows:
            sid = str(r["signal_id"])
            side = r.get("side") or sides.get(sid)
            natr_val = natr.get(sid)
            if not side or natr_val is None or not r["entry_ts"]:
                skipped.append(sid)
                continue
            try:
                bars = fetch_klines(r["symbol"], r["entry_ts"] - 60_000,
                                    r["entry_ts"] + HOLD_MIN * 60_000)
            except Exception as exc:  # noqa: BLE001
                skipped.append(f"{sid} ({exc})")
                continue
            sim = simulate(bars, r["entry_ts"], 0.0, side,
                           params["tp_pct"], stop_pct(params, natr_val))
            if sim is None:
                skipped.append(f"{sid} (no bars)")
                continue
            done.append({**r, **sim, "natr": natr_val})
        if skipped:
            print(f"пропущено: {len(skipped)} — {', '.join(skipped[:5])}")
        summary_rows.append(summarize(done, "paper midcap (все)"))
        wf_true = [d for d in done if d.get("would_filter") is True]
        wf_false = [d for d in done if d.get("would_filter") is False]
        if wf_true or wf_false:
            summary_rows.append(summarize(wf_true, "paper would_filter=True"))
            summary_rows.append(summarize(wf_false, "paper would_filter=False"))
        result["paper"] = {"rows": done, "summary": summary_rows[-1:]}

    if args.what in ("slippage", "both"):
        rows = load_slippage()
        print(f"\nотказов по проскальзыванию: {len(rows)}")
        done_s: list[dict[str, Any]] = []
        skipped_s: list[str] = []
        for r in rows:
            sid = str(r["signal_id"])
            side = sides.get(sid)
            natr_val = natr.get(sid)
            if not side or natr_val is None or not r["entry_ts"]:
                skipped_s.append(sid)
                continue
            try:
                bars = fetch_klines(r["symbol"], r["entry_ts"] - 60_000,
                                    r["entry_ts"] + HOLD_MIN * 60_000)
            except Exception as exc:  # noqa: BLE001
                skipped_s.append(f"{sid} ({exc})")
                continue
            sim = simulate(bars, r["entry_ts"], float(r["venue_price"]), side,
                           params["tp_pct"], stop_pct(params, natr_val))
            if sim is None:
                skipped_s.append(f"{sid} (no bars)")
                continue
            done_s.append({**r, **sim, "natr": natr_val, "side": side})
        if skipped_s:
            print(f"пропущено: {len(skipped_s)} — {', '.join(skipped_s[:5])}")
        summary_rows.append(summarize(done_s, "slippage-отказы (вход по venue)"))
        low = [d for d in done_s if float(d.get("slippage_pct") or 0) < 2.0]
        high = [d for d in done_s if float(d.get("slippage_pct") or 0) >= 2.0]
        if low:
            summary_rows.append(summarize(low, "  слип 1–2%"))
        if high:
            summary_rows.append(summarize(high, "  слип ≥2%"))
        result["slippage"] = {"rows": done_s, "summary": summary_rows[-1:]}

    if args.save:
        path = Path(args.save)
        if not path.is_absolute():
            path = ROOT / path
        path.write_text(json.dumps(result, ensure_ascii=False, indent=1),
                        encoding="utf-8")
        print(f"\nсохранено: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
