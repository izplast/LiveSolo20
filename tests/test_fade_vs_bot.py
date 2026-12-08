#!/usr/bin/env python3
"""Тесты tools/fade_vs_bot.py: сопоставление зеркала и бота по signal_id.

Запуск: python3 tests/test_fade_vs_bot.py   (код 0 — успех, иначе FAILED: N)
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import fade_vs_bot as fvb  # noqa: E402

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        FAILS.append(f"{name}{(' — ' + detail) if detail else ''}")


def eq(name: str, got, want, tol: float = 1e-9) -> None:
    if isinstance(want, (int, float)) and isinstance(got, (int, float)):
        check(name, abs(got - want) <= tol, f"got {got!r}, want {want!r}")
    else:
        check(name, got == want, f"got {got!r}, want {want!r}")


def write_jsonl(path: Path, recs: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")


def test_bot_pnl_pct_normalizes_by_notional() -> None:
    # Лестница DCA: 60 USDT номинала, +0.84 USDT — это 1.38%, а не 4.2%.
    eq("DCA-цикл в процентах", fvb.bot_pnl_pct({"pnl": 0.84, "notional": 61.03}),
       0.84 / 61.03 * 100, 1e-9)
    eq("без номинала — None", fvb.bot_pnl_pct({"pnl": 0.84}), None)


def test_match_and_statuses() -> None:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        bot = tmp / "bot.jsonl"
        fade = tmp / "fade.jsonl"
        write_jsonl(bot, [
            {"kind": "cycle_opened", "cycle_id": "A", "symbol": "AUSDT"},
            {"kind": "cycle_closed", "cycle_id": "A", "symbol": "AUSDT",
             "exit_reason": "take_profit", "pnl": 0.2, "notional": 20.0},
            {"kind": "cycle_opened", "cycle_id": "B", "symbol": "BUSDT"},
            {"kind": "signal_rejected", "signal_id": "C", "symbol": "CUSDT",
             "reason": "limit", "reason_detail": "по символу уже открыт цикл"},
        ])
        write_jsonl(fade, [
            {"kind": "fade_ab_opened", "ts": 3000, "signal_id": "A",
             "symbol": "AUSDT", "signal_side": "Buy", "slip_pct": 0.1},
            {"kind": "fade_ab_closed", "ts": 4000, "signal_id": "A",
             "exit_reason": "timeout", "pnl_pct": -1.0, "pnl": -0.2},
            {"kind": "fade_ab_opened", "ts": 2000, "signal_id": "B",
             "symbol": "BUSDT", "signal_side": "Sell", "slip_pct": 0.2},
            {"kind": "fade_ab_opened", "ts": 1000, "signal_id": "C",
             "symbol": "CUSDT", "signal_side": "Buy", "slip_pct": 0.0},
            {"kind": "fade_ab_opened", "ts": 500, "signal_id": "D",
             "symbol": "DUSDT", "signal_side": "Buy", "slip_pct": 0.3},
        ])
        op, cl = fvb.load_mirror(fade)
        rows = fvb.build_rows(op, cl, fvb.load_bot(bot))
        by = {r["signal_id"]: r for r in rows}
        eq("строк по зеркалу", len(rows), 4)
        eq("сортировка по времени", [r["signal_id"] for r in rows],
           ["D", "C", "B", "A"])
        eq("A закрыт", by["A"]["bot_status"], "closed")
        eq("A pnl бота в процентах", by["A"]["bot_pnl_pct"], 1.0, 1e-9)
        eq("B открыт", by["B"]["bot_status"], "open")
        eq("C отклонён", by["C"]["bot_status"], "rejected")
        eq("C причина", by["C"]["bot_reject_reason"], "limit")
        eq("D не дошёл", by["D"]["bot_status"], "absent")
        eq("D без результата", by["D"]["mirror_pnl_pct"], None)

        agg = fvb.aggregate(rows)
        eq("пар только с закрытым циклом", agg["n_paired"], 1)
        eq("отклонённых", agg["n_bot_rejected"], 1)
        eq("не дошедших", agg["n_bot_absent"], 1)
        eq("сумма бота", agg["bot_sum_pct"], 1.0, 1e-9)
        eq("сумма зеркала", agg["mirror_sum_pct"], -1.0, 1e-9)
        eq("разница", agg["delta_sum_pct"], -2.0, 1e-9)
        eq("только бот в плюс", agg["bot_only"], 1)


def test_dca_ladder_does_not_skew() -> None:
    """Один и тот же процент у бота с докупкой и у зеркала даёт дельту 0."""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        bot = tmp / "bot.jsonl"
        fade = tmp / "fade.jsonl"
        write_jsonl(bot, [
            {"kind": "cycle_opened", "cycle_id": "A", "symbol": "AUSDT"},
            {"kind": "cycle_closed", "cycle_id": "A", "symbol": "AUSDT",
             "exit_reason": "exchange_sl", "pnl": -0.72, "notional": 60.0},
        ])
        write_jsonl(fade, [
            {"kind": "fade_ab_opened", "ts": 1000, "signal_id": "A",
             "symbol": "AUSDT", "signal_side": "Buy", "slip_pct": 0.2},
            {"kind": "fade_ab_closed", "ts": 2000, "signal_id": "A",
             "exit_reason": "timeout", "pnl_pct": -1.2, "pnl": -0.24},
        ])
        op, cl = fvb.load_mirror(fade)
        agg = fvb.aggregate(fvb.build_rows(op, cl, fvb.load_bot(bot)))
        eq("бот −1.2% при номинале 60", agg["bot_mean_pct"], -1.2, 1e-9)
        eq("дельта 0", agg["delta_mean_pct"], 0.0, 1e-9)


def test_window_filter() -> None:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        fade = tmp / "fade.jsonl"
        write_jsonl(fade, [
            {"kind": "fade_ab_opened", "ts": 100_000_000_000, "signal_id": "old",
             "symbol": "AUSDT"},
            {"kind": "fade_ab_opened", "ts": 200_000_000_000, "signal_id": "new",
             "symbol": "BUSDT"},
        ])
        op, cl = fvb.load_mirror(fade)
        rows = fvb.build_rows(op, cl, {}, since_ms=150_000_000_000)
        eq("окно отсекает старое", [r["signal_id"] for r in rows], ["new"])


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        try:
            t()
        except Exception as exc:  # noqa: BLE001
            FAILS.append(f"{t.__name__}: {type(exc).__name__}: {exc}")
    if FAILS:
        print(f"FAILED: {len(FAILS)}")
        for f in FAILS:
            print(f"  - {f}")
        return 1
    print(f"ok: {len(tests)} tests")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
