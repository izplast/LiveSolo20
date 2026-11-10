#!/usr/bin/env python3
"""Checks for live_screener_dmi.py (UHLO 1m + DMI/ADX 5m live screener).

Covers the parts that can silently break a signal source:
  * HTF alignment — only the last *closed* 5m bar may confirm, and a data
    gap must yield "no confirmation" (None), never a stale side;
  * new-candidate selection — last_seen replay guard and per-symbol cooldown;
  * end-to-end tick — journal record is ``signal_dry_run``/``signal_sent``
    with a ``SYMBOL:dmi5:ts`` id, state advances, the same bar never emits
    twice.

Network is not touched: ``fetch_bars`` and ``signal_candidates`` are stubbed.

Run:  python3 tests/test_live_screener_dmi.py   (exit 0 = ok, else FAILED: N)
"""
import json
import sys
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import live_screener_dmi as scr  # noqa: E402
from tools.scalp_strategy import BAR_MS, TFSeries  # noqa: E402

FAILS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAILS
    if not cond:
        FAILS += 1
        print(f"FAIL {name} {detail}")


def bars(n: int, step_ms: int, base: int, drift: float = 0.0004) -> list[list]:
    out = []
    price = 1.0
    for i in range(n):
        o = price
        c = o * (1.0 + drift)
        hi = max(o, c) * 1.004
        lo = min(o, c) * 0.996
        out.append([base + i * step_ms, o, hi, lo, c, 1000.0])
        price = c
    return out


def series(rows: list[list], tf_ms: int) -> TFSeries:
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low",
                                     "close", "volume"])
    return TFSeries.from_df(df, tf_ms)


class TsStub:
    """Minimal series for candidates_new()/_htf_index(): only ``ts`` is read."""

    def __init__(self, ts):
        self.ts = np.asarray(ts, dtype=np.int64)
        self.tf_ms = BAR_MS["5m"]

    def __len__(self) -> int:
        return int(self.ts.size)


# ── 1. HTF alignment ────────────────────────────────────────────────────────

def test_htf_alignment() -> None:
    base = 1_700_000_000_000
    rows5 = [[base + i * BAR_MS["5m"], 1, 1, 1, 1, 1] for i in range(5)]
    s5 = series(rows5, BAR_MS["5m"])

    # 1m bar at base+660s: last closed 5m = base+300s (closes base+600s).
    got = scr._htf_index(s5, base + 660_000)
    check("htf: aligned bar", got == 1, f"got={got}")

    # Дыра: 5m-бар base+600s отсутствует; 1m bar base+960s видит только
    # закрытие base+600s (от base+300s) — 420с > 300с, подтверждения нет.
    gap5 = [[base + i * BAR_MS["5m"], 1, 1, 1, 1, 1] for i in (0, 1, 3, 4)]
    s_gap = series(gap5, BAR_MS["5m"])
    got = scr._htf_index(s_gap, base + 960_000)
    check("htf: stale gap -> None", got is None, f"got={got}")

    check("htf: empty series -> None", scr._htf_index(TsStub([]), base) is None)


# ── 2. кандидаты: replay guard + cooldown ──────────────────────────────────

def test_candidates_new() -> None:
    base = 1_700_000_000_000
    ts = [base + i * BAR_MS["1m"] for i in range(20)]
    s1 = TsStub(ts)

    def fake_candidates(ser1, ser5, cfg):
        idx = np.array([10, 11, 12])
        return idx, np.array([1, -1, 1]), np.array([1.0, 1.0, 1.0]), np.array([1, -1, 1])

    orig = scr.signal_candidates
    scr.signal_candidates = fake_candidates
    try:
        # last_seen = бар 10 → новые только 11 и 12.
        got = scr.candidates_new(
            s1, None, cfg={}, last_seen_ms=ts[10],
            last_signal_ms=0, now_ms=ts[12], cooldown_ms=0)
        check("cand: last_seen replay guard",
              [g[0] for g in got] == [11, 12], f"got={[g[0] for g in got]}")

        # Cooldown 90с от бара 10: 11 (60с) отсекается, 12 (120с) проходит.
        got = scr.candidates_new(
            s1, None, cfg={}, last_seen_ms=ts[10],
            last_signal_ms=ts[10], now_ms=ts[12], cooldown_ms=90_000)
        check("cand: cooldown", [g[0] for g in got] == [12],
              f"got={[g[0] for g in got]}")

        # Без last_seen окно свежести 180с = три бара 10..12.
        got = scr.candidates_new(
            s1, None, cfg={}, last_seen_ms=0,
            last_signal_ms=0, now_ms=ts[12], cooldown_ms=0)
        check("cand: fresh window", [g[0] for g in got] == [10, 11, 12],
              f"got={[g[0] for g in got]}")

        # Рестарт после простоя: last_seen древний, но окно 180с всё равно
        # отсекает всё старше now-180с (иначе — пачка старых сигналов).
        got = scr.candidates_new(
            s1, None, cfg={}, last_seen_ms=ts[0],
            last_signal_ms=0, now_ms=ts[12], cooldown_ms=0)
        check("cand: replay cap", [g[0] for g in got] == [10, 11, 12],
              f"got={[g[0] for g in got]}")
    finally:
        scr.signal_candidates = orig


# ── 3. end-to-end такт: журнал + состояние + без дублей ────────────────────

def test_tick_emits_once() -> None:
    import time
    now = int(time.time() * 1000)
    n1, n5 = 250, 100
    last1 = (now // BAR_MS["1m"]) * BAR_MS["1m"] - BAR_MS["1m"]  # закрытый бар
    base1 = last1 - (n1 - 1) * BAR_MS["1m"]
    last5 = (now // BAR_MS["5m"]) * BAR_MS["5m"] - BAR_MS["5m"]
    base5 = last5 - (n5 - 1) * BAR_MS["5m"]
    b1 = bars(n1, BAR_MS["1m"], base1)
    b5 = bars(n5, BAR_MS["5m"], base5)
    sym = "TESTUSDT"

    def fake_fetch(s, interval, limit):
        return b1 if interval == "1" else b5

    def fake_candidates(ser1, ser5, cfg):
        idx = np.array([len(ser1) - 1])
        return idx, np.array([1]), np.array([1.2]), np.array([1])

    orig_fetch, orig_cand = scr.fetch_bars, scr.signal_candidates
    scr.fetch_bars, scr.signal_candidates = fake_fetch, fake_candidates
    try:
        with tempfile.TemporaryDirectory() as tmp:
            journal = scr.Journal(Path(tmp) / "events.jsonl")
            state_path = Path(tmp) / "state.json"
            state = scr.load_state(state_path)
            got, n_sig = scr.tick(
                state, [sym], {sym: 101}, scr.load_cfg(scr.DEFAULT_CONFIG),
                journal, workers=1, quiet=True,
                signal_kind="signal_dry_run", state_path=state_path)
            check("tick: fetched", got == 1, f"got={got}")
            check("tick: one signal", n_sig == 1, f"got={n_sig}")

            recs = [json.loads(line) for line in
                    (Path(tmp) / "events.jsonl").read_text().splitlines()]
            check("tick: journal kind", len(recs) == 1 and
                  recs[0]["kind"] == "signal_dry_run", f"recs={recs}")
            sig = recs[0]["signal"]
            check("tick: signal_id prefix",
                  sig["signal_id"].startswith(f"{sym}:dmi5:"), sig["signal_id"])
            check("tick: side/price",
                  sig["side"] == "Buy" and sig["price"] > 0)
            check("tick: atr/diagnostics",
                  sig["atr"] > 0 and "natr" in sig["diagnostics"])
            check("tick: state advanced",
                  state["signals"] == 1 and
                  state["last_seen"][sym] == int(b1[-1][0]))

            # Повторный такт по тому же бару не должен дать новый сигнал.
            _got, n_sig2 = scr.tick(
                state, [sym], {sym: 101}, scr.load_cfg(scr.DEFAULT_CONFIG),
                journal, workers=1, quiet=True,
                signal_kind="signal_dry_run", state_path=state_path)
            check("tick: no duplicate", n_sig2 == 0, f"got={n_sig2}")
    finally:
        scr.fetch_bars, scr.signal_candidates = orig_fetch, orig_cand


def test_tick_batch_cooldown() -> None:
    """Пачка кандидатов в одном такте не должна обходить cooldown."""
    import time
    now = int(time.time() * 1000)
    n1, n5 = 250, 100
    last1 = (now // BAR_MS["1m"]) * BAR_MS["1m"] - BAR_MS["1m"]
    base1 = last1 - (n1 - 1) * BAR_MS["1m"]
    last5 = (now // BAR_MS["5m"]) * BAR_MS["5m"] - BAR_MS["5m"]
    base5 = last5 - (n5 - 1) * BAR_MS["5m"]
    b1 = bars(n1, BAR_MS["1m"], base1)
    b5 = bars(n5, BAR_MS["5m"], base5)
    sym = "AAAUSDT"

    def fake_fetch(s, interval, limit):
        return b1 if interval == "1" else b5

    def fake_candidates(ser1, ser5, cfg):
        idx = np.array([len(ser1) - 3, len(ser1) - 2, len(ser1) - 1])
        return idx, np.array([1, 1, 1]), np.array([1.2, 1.2, 1.2]), np.array([1, 1, 1])

    orig_fetch, orig_cand = scr.fetch_bars, scr.signal_candidates
    scr.fetch_bars, scr.signal_candidates = fake_fetch, fake_candidates
    try:
        with tempfile.TemporaryDirectory() as tmp:
            journal = scr.Journal(Path(tmp) / "events.jsonl")
            state_path = Path(tmp) / "state.json"
            state = scr.load_state(state_path)
            _got, n_sig = scr.tick(
                state, [sym], {sym: 101}, scr.load_cfg(scr.DEFAULT_CONFIG),
                journal, workers=1, quiet=True,
                signal_kind="signal_dry_run", state_path=state_path)
            check("tick: batch cooldown keeps 1", n_sig == 1, f"got={n_sig}")
            recs = (Path(tmp) / "events.jsonl").read_text().splitlines()
            check("tick: batch journal 1 line", len(recs) == 1, f"got={len(recs)}")
    finally:
        scr.fetch_bars, scr.signal_candidates = orig_fetch, orig_cand


def main() -> int:
    test_htf_alignment()
    test_candidates_new()
    test_tick_emits_once()
    test_tick_batch_cooldown()
    if FAILS:
        print(f"FAILED: {FAILS}")
        return 1
    print("OK: live_screener_dmi (htf alignment, candidates, tick, no duplicates)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
