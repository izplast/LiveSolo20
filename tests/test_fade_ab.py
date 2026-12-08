#!/usr/bin/env python3
"""Тесты fade_ab.py: логика зеркала, стоп, таймаут, рестарт, сводка, запреты.

Запуск: python3 tests/test_fade_ab.py   (код 0 — успех, иначе FAILED: N)
Сеть не используется: котировки подставляет FakeFeed.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import fade_ab as fa  # noqa: E402

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if not cond:
        FAILS.append(f"{name}{(' — ' + detail) if detail else ''}")


def eq(name: str, got, want, tol: float = 1e-9) -> None:
    if isinstance(want, (int, float)) and isinstance(got, (int, float)):
        check(name, abs(got - want) <= tol, f"got {got!r}, want {want!r}")
    else:
        check(name, got == want, f"got {got!r}, want {want!r}")


class Clock:
    def __init__(self, t: float = 1_700_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class FakeFeed:
    def __init__(self) -> None:
        self.q: dict[str, dict] = {}

    def set(self, symbol: str, bid: float, ask: float, last: float | None = None) -> None:
        self.q[symbol] = {"bid": bid, "ask": ask,
                          "last": last if last is not None else (bid + ask) / 2,
                          "ts": 0}

    def quote(self, symbol: str):
        return self.q.get(symbol)


def make_env(tmp: Path, **over):
    p = fa.FadeParams(
        enabled=True,
        journal_path=str(tmp / "fade-ab-events.jsonl"),
        state_path=str(tmp / "fade_ab_state.json"),
        screener_journal=str(tmp / "screener-events.jsonl"),
        sources=("midcap",),
    )
    for k, v in over.items():
        setattr(p, k, v)
    tmp.joinpath("screener-events.jsonl").touch()
    feed = FakeFeed()
    clock = Clock()
    journal = fa.JournalWriter(p.journal_path)
    eng = fa.FadeShadow(p, feed, journal, clock=clock, seed_from_end=False)
    return p, feed, clock, journal, eng


def sig(sid="AAAUSDT:1:1000", symbol="AAAUSDT", side="Buy", price=100.0,
        rank=500, natr=1.0, ts=None) -> dict:
    return {"kind": "signal_sent",
            "ts": int(ts if ts is not None else 1_700_000_000_000),
            "signal": {"signal_id": sid, "symbol": symbol, "side": side,
                       "price": price, "ts": ts if ts is not None else 1_700_000_000_000,
                       "rank": rank, "atr": natr}}


def test_open_inverts_side() -> None:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        p, feed, clock, journal, eng = make_env(tmp)
        feed.set("AAAUSDT", bid=100.0, ask=100.1, last=100.05)
        r = eng.on_signal(sig(side="Buy", price=100.05))
        eq("Buy → fade-Sell", r, "opened")
        pos = eng.open["AAAUSDT:1:1000"]
        eq("вход по bid (продаём в бид)", pos["entry_price"], 100.0)
        eq("стоп +8% для Sell", pos["stop_level"], 108.0)
        eq("дедлайн 30 мин", pos["deadline_ts"] - pos["opened_ts"], 30 * 60_000)
        # слиппедж: сигнал 100.05, вход 100.0 → для Sell это лучше на 0.05%
        eq("слиппедж Sell", round(pos["signal_price"], 2), 100.05)
        recs = fa._jsonl(Path(p.journal_path))
        kind = [r["kind"] for r in recs]
        check("запись fade_ab_opened", "fade_ab_opened" in kind, str(kind))
        opened = next(r for r in recs if r["kind"] == "fade_ab_opened")
        eq("сторона в журнале", opened["side"], "Sell")
        eq("издержки в params", fa.FadeParams().fee_pct, 0.11)


def test_sell_signal_fades_long() -> None:
    with tempfile.TemporaryDirectory() as d:
        p, feed, clock, journal, eng = make_env(Path(d))
        feed.set("BBBUSDT", bid=50.0, ask=50.05, last=50.02)
        r = eng.on_signal(sig(sid="BBBUSDT:1:2", symbol="BBBUSDT", side="Sell", price=50.0))
        eq("Sell → fade-Buy", r, "opened")
        pos = eng.open["BBBUSDT:1:2"]
        eq("вход по ask", pos["entry_price"], 50.05)
        eq("стоп −8% для Buy", pos["stop_level"], 50.05 * 0.92)


def test_duplicate() -> None:
    with tempfile.TemporaryDirectory() as d:
        p, feed, clock, journal, eng = make_env(Path(d))
        feed.set("AAAUSDT", bid=100.0, ask=100.1)
        eq("первый вход", eng.on_signal(sig()), "opened")
        eq("повтор", eng.on_signal(sig()), "duplicate")
        eq("одна позиция", len(eng.open), 1)


def test_source_filter() -> None:
    with tempfile.TemporaryDirectory() as d:
        p, feed, clock, journal, eng = make_env(Path(d))
        feed.set("AAAUSDT", bid=100.0, ask=100.1)
        r = eng.on_signal(sig(sid="AAAUSDT:dmi5:1000"))
        eq("dmi5 не зеркалится", r, "source_not_enabled")
        check("причина в журнале",
              any(r0.get("reason") == "source_not_enabled"
                  for r0 in fa._jsonl(Path(p.journal_path))))


def rec_with_ts(sig_ts_ms: int, rec_ts_ms: int, **kw) -> dict:
    """Запись журнала, где ts записи и ts свечи заданы раздельно.

    Разделение принципиально: signal.ts — начало 1m-свечи, он всегда старше
    записи на 60–120 с; возраст сигнала надо мерить по rec.ts.
    """
    r = sig(ts=sig_ts_ms, **kw)
    r["ts"] = rec_ts_ms
    return r


def test_stale_signal() -> None:
    with tempfile.TemporaryDirectory() as d:
        p, feed, clock, journal, eng = make_env(Path(d))
        feed.set("AAAUSDT", bid=100.0, ask=100.1)
        old = int((clock() - 600) * 1000)
        eq("старый сигнал", eng.on_signal(sig(ts=old)), "stale_signal")


def test_staleness_uses_journal_ts() -> None:
    """Регресс: возраст считается по rec.ts, а не по signal.ts.

    Иначе живой сигнал midcap (свеча закрылась 62 с назад в медиане, 120 с в
    p99) отбрасывался бы как stale, хотя модуль прочитал его через секунду.
    """
    with tempfile.TemporaryDirectory() as d:
        p, feed, clock, journal, eng = make_env(Path(d), max_signal_age_sec=300.0)
        feed.set("AAAUSDT", bid=100.0, ask=100.1)
        now = int(clock() * 1000)
        # свеча открылась 200 с назад (реальный лаг midcap), запись — сейчас
        r = rec_with_ts(sig_ts_ms=now - 200_000, rec_ts_ms=now)
        eq("свежая запись + старый signal.ts → вход", eng.on_signal(r), "opened")

    with tempfile.TemporaryDirectory() as d:
        p, feed, clock, journal, eng = make_env(Path(d), max_signal_age_sec=300.0)
        feed.set("BBBUSDT", bid=10.0, ask=10.01)
        now = int(clock() * 1000)
        # запись в журнале старая (процесс лежал) — это и есть stale
        r = rec_with_ts(sig_ts_ms=now - 900_000, rec_ts_ms=now - 900_000,
                        sid="BBBUSDT:1:7", symbol="BBBUSDT", price=10.0)
        eq("старая запись → stale_signal", eng.on_signal(r), "stale_signal")


def test_no_quote() -> None:
    with tempfile.TemporaryDirectory() as d:
        p, feed, clock, journal, eng = make_env(Path(d))
        eq("нет котировки → no_quote", eng.on_signal(sig()), "no_quote")
        eq("позиция не открыта", len(eng.open), 0)


def test_spread_guard() -> None:
    with tempfile.TemporaryDirectory() as d:
        p, feed, clock, journal, eng = make_env(Path(d))
        feed.set("AAAUSDT", bid=100.0, ask=103.0)      # 3% спред
        eq("широкий спред", eng.on_signal(sig()), "spread_too_wide")


def test_max_concurrent() -> None:
    with tempfile.TemporaryDirectory() as d:
        p, feed, clock, journal, eng = make_env(Path(d), max_concurrent=1)
        feed.set("AAAUSDT", bid=100.0, ask=100.1)
        feed.set("BBBUSDT", bid=10.0, ask=10.01)
        eq("первый", eng.on_signal(sig()), "opened")
        eq("второй при лимите 1", eng.on_signal(
            sig(sid="BBBUSDT:1:9", symbol="BBBUSDT", price=10.0)), "max_concurrent")


def test_stop_hit() -> None:
    with tempfile.TemporaryDirectory() as d:
        p, feed, clock, journal, eng = make_env(Path(d))
        feed.set("AAAUSDT", bid=100.0, ask=100.1)
        eng.on_signal(sig(side="Buy", price=100.0))
        clock.advance(60)
        feed.set("AAAUSDT", bid=108.2, ask=108.5, last=108.3)   # ask ≥ 108
        closed = eng.tick()
        eq("стоп закрыл", closed, ["AAAUSDT:1:1000"])
        rec = [r for r in fa._jsonl(Path(p.journal_path))
               if r["kind"] == "fade_ab_closed"][-1]
        eq("причина sl", rec["exit_reason"], "sl")
        # 108 * 1.0005 = 108.054 → -(8.054) - 0.11
        eq("PnL % Sell на стопе", rec["pnl_pct"], -8.164, 1e-6)
        eq("PnL USDT при 20 USDT", rec["pnl"], -1.6328, 1e-4)
        eq("позиция снята", len(eng.open), 0)


def test_no_take_profit() -> None:
    with tempfile.TemporaryDirectory() as d:
        p, feed, clock, journal, eng = make_env(Path(d))
        feed.set("AAAUSDT", bid=100.0, ask=100.1)
        eng.on_signal(sig(side="Buy", price=100.0))     # fade-Sell
        clock.advance(60)
        feed.set("AAAUSDT", bid=80.0, ask=80.1, last=80.0)   # +20% в нашу сторону
        eq("не закрывается в плюс", eng.tick(), [])
        eq("позиция жива", len(eng.open), 1)
        eq("MFE зафиксирован", eng.open["AAAUSDT:1:1000"]["mfe_pct"], 20.0, 1e-6)


def test_timeout() -> None:
    with tempfile.TemporaryDirectory() as d:
        p, feed, clock, journal, eng = make_env(Path(d))
        feed.set("AAAUSDT", bid=100.0, ask=100.1)
        eng.on_signal(sig(side="Buy", price=100.0))     # fade-Sell, вход 100.0
        clock.advance(31 * 60)
        feed.set("AAAUSDT", bid=99.9, ask=100.0, last=99.95)
        eq("таймаут закрыл", eng.tick(), ["AAAUSDT:1:1000"])
        rec = [r for r in fa._jsonl(Path(p.journal_path))
               if r["kind"] == "fade_ab_closed"][-1]
        eq("причина timeout", rec["exit_reason"], "timeout")
        eq("выход по ask", rec["exit_price"], 100.0)
        eq("PnL только издержки", rec["pnl_pct"], -0.11, 1e-9)
        eq("длительность", rec["duration_ms"], 31 * 60_000)


def test_restart_restores_position() -> None:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        p, feed, clock, journal, eng = make_env(tmp)
        feed.set("AAAUSDT", bid=100.0, ask=100.1)
        eng.on_signal(sig(side="Buy", price=100.0))
        # «перезапуск» через 40 минут: state-файл на месте
        clock.advance(40 * 60)
        feed.set("AAAUSDT", bid=99.0, ask=99.05, last=99.0)
        eng2 = fa.FadeShadow(p, feed, fa.JournalWriter(p.journal_path),
                             clock=clock, seed_from_end=False)
        eq("позиция восстановлена", list(eng2.open), ["AAAUSDT:1:1000"])
        check("помечена recovered", bool(eng2.open["AAAUSDT:1:1000"].get("recovered")))
        eq("закрылась на такте", eng2.tick(), ["AAAUSDT:1:1000"])
        rec = [r for r in fa._jsonl(Path(p.journal_path))
               if r["kind"] == "fade_ab_closed"][-1]
        eq("причина recovered", rec["exit_reason"], "recovered")


def test_rebuild_from_journal() -> None:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        p, feed, clock, journal, eng = make_env(tmp)
        feed.set("AAAUSDT", bid=100.0, ask=100.1)
        eng.on_signal(sig(side="Buy", price=100.0))
        Path(p.state_path).unlink()          # state потерян
        eng2 = fa.FadeShadow(p, feed, fa.JournalWriter(p.journal_path),
                             clock=clock, seed_from_end=False)
        eq("позиция поднята из журнала", list(eng2.open), ["AAAUSDT:1:1000"])


def test_offset_persistence() -> None:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        p, feed, clock, journal, eng = make_env(tmp)
        feed.set("AAAUSDT", bid=100.0, ask=100.1)
        eng.on_signal(sig(side="Buy", price=100.0))
        off = eng.tail.offset
        eng2 = fa.FadeShadow(p, feed, fa.JournalWriter(p.journal_path),
                             clock=clock, seed_from_end=False)
        eq("offset сохранён", eng2.tail.offset, off)


def test_summary_math() -> None:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        p, feed, clock, journal, eng = make_env(tmp)
        feed.set("AAAUSDT", bid=100.0, ask=100.1)
        eng.on_signal(sig(side="Buy", price=100.0))          # fade-Sell
        clock.advance(60)
        feed.set("AAAUSDT", bid=108.0, ask=108.05, last=108.0)   # стоп для Sell
        eng.tick()                                            # стоп
        feed.set("BBBUSDT", bid=10.0, ask=10.01, last=10.0)
        clock.advance(60)
        eng.on_signal(sig(sid="BBBUSDT:1:5", symbol="BBBUSDT", side="Sell", price=10.0))
        clock.advance(31 * 60)
        feed.set("BBBUSDT", bid=10.0, ask=10.01, last=10.0)
        eng.tick()                                            # таймаут
        s = fa.summary(p.journal_path)
        eq("закрытых сделок", s["n_closed"], 2)
        eq("открытых нет", s["n_open"], 0)
        eq("стопов 1", s["by_reason"].get("sl"), 1)
        eq("таймаутов 1", s["by_reason"].get("timeout"), 1)
        check("сумма отрицательна", s["sum_pct"] < 0, str(s["sum_pct"]))
        check("win rate 0", abs(s["win_rate"]) < 1e-9, str(s["win_rate"]))
        check("слиппедж посчитан", "slip_mean" in s)


def test_slip_adjusted_e() -> None:
    """Сводка отделяет слиппедж от эффекта: E по цене сигнала vs фактический."""
    with tempfile.TemporaryDirectory() as d:
        journal = Path(d) / "fade-ab-events.jsonl"
        recs = [
            {"kind": "fade_ab_opened", "ts": 1, "signal_id": "A", "symbol": "AUSDT",
             "side": "Sell", "slip_pct": 0.5, "notional_usdt": 20.0},
            {"kind": "fade_ab_opened", "ts": 2, "signal_id": "B", "symbol": "BUSDT",
             "side": "Sell", "slip_pct": -0.2, "notional_usdt": 20.0},
            {"kind": "fade_ab_closed", "ts": 3, "signal_id": "A", "symbol": "AUSDT",
             "pnl_pct": -1.0, "pnl": -0.2, "exit_reason": "sl",
             "notional_usdt": 20.0},
            {"kind": "fade_ab_closed", "ts": 4, "signal_id": "B", "symbol": "BUSDT",
             "pnl_pct": 0.5, "pnl": 0.1, "exit_reason": "timeout",
             "notional_usdt": 20.0},
        ]
        journal.write_text("\n".join(json.dumps(r) for r in recs) + "\n",
                           encoding="utf-8")
        s = fa.summary(journal)
        eq("пар со слиппеджем", s["n_paired"], 2)
        eq("средний слиппедж закрытых", s["slip_closed_mean"], 0.15, 1e-9)
        eq("неблагоприятных", s["slip_adverse_n"], 1)
        # E при входе по цене сигнала = mean(pnl + slip) = mean(-0.5, +0.3)
        eq("E по цене сигнала", s["mean_pct_at_signal"], -0.1, 1e-9)
        eq("E фактический", s["mean_pct"], -0.25, 1e-9)
        # 0.5% и -0.2% от 20 USDT: +0.10 - 0.04 = +0.06
        eq("цена слиппеджа в USDT", s["slip_cost_usdt"], 0.06, 1e-9)
        eq("ориентир бэктеста после слиппеджа",
           s["backtest_edge_net"], fa.BACKTEST_EDGE_PCT - 0.15, 1e-9)


def test_paper_only() -> None:
    src = (ROOT / "fade_ab.py").read_text(encoding="utf-8")
    for bad in ("v5/order", "api-demo.bybit", "api-testnet.bybit",
                "BYBIT_API_KEY", "api_secret"):
        check(f"нет {bad}", bad not in src)
    check("только публичный тикер", "v5/market/tickers" in src)


def test_config_loads() -> None:
    p = fa.load_params(ROOT / "config" / "config.yml")
    eq("stop_pct из конфига", p.stop_pct, 8.0)
    eq("hold_min из конфига", p.hold_min, 30.0)
    eq("источники", p.sources, ("midcap",))
    check("enabled — булев флаг", isinstance(p.enabled, bool), str(p.enabled))
    check("журнал скринера из screener секции",
          p.screener_journal.endswith("screener-events.jsonl"))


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
