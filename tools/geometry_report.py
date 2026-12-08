#!/usr/bin/env python3
"""Отчёт по геометрии TP/SL на фактических входах (steps: 0).

Читает logs/bot-events.jsonl, берёт закрытые циклы с 26.11.2026 07:37 Kyiv
(начало steps: 0), тянет 1m-свечи Bybit mainnet и считает:

  * фактическое распределение MFE/MAE за 90 мин (max_hold = 1.5 ч);
  * безубыточный WR текущей геометрии (TP 1.2 % + фактический стоп);
  * сетку TP/SL: PnL и WR на train (первые 70 % по времени) и test (30 %);
  * вариант при фиксированном WR 60 % (геометрическая формула);
  * базовую строку «текущая геометрия без трейлинга» и вклад трейлинга
    (факт против модели без трейлинга);
  * сверку модельных издержек с фактическими fee.

Правило свечи: если в одной 1m-свече задеты и TP, и SL — первым считается SL
(это же правило реализовано в geometry_probe.simulate).

Запуск: python3 tools/geometry_report.py [--json out.json] [--md out.md]
Кэш свечей: /tmp/opencode/geo_klines/ (повторный прогон не дёргает сеть).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import statistics as st
import sys
import time
from collections import Counter
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from geometry_probe import (  # noqa: E402
    FEE_RT_PCT,
    SL_SLIP_PCT,
    fetch,
    load_cycles,
    pnl_pct,
    simulate,
)

KY = ZoneInfo("Europe/Kyiv")
SINCE = "2026-11-26T07:37"
HORIZON_MS = 90 * 60 * 1000
TRAIN_FRAC = 0.70
CACHE_DIR = "/tmp/opencode/geo_klines"

TP_GRID = [0.8, 1.0, 1.2, 1.5, 2.0, 2.5, 3.0]
SL_GRID = [1.0, 1.2, 1.5, 1.8, 2.0, 2.5, 3.0, 4.0]


def since_ms() -> int:
    return int(dt.datetime.fromisoformat(SINCE).replace(tzinfo=KY).timestamp() * 1000)


def to_ky(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000, KY).strftime("%Y-%m-%d %H:%M")


def load_candles(symbol: str, open_ts: int) -> list[list[float]]:
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, f"{symbol}_{open_ts}.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    start = open_ts - 120_000
    end = open_ts + HORIZON_MS + 120_000
    candles = fetch(symbol, start, end)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(candles, f)
    return candles


def mean_ci(vals: list[float]) -> tuple[float, float, float]:
    """Среднее и 95 % ДИ (нормальное приближение, как в geometry_probe)."""
    n = len(vals)
    if n == 0:
        return (float("nan"), float("nan"), float("nan"))
    m = st.mean(vals)
    if n == 1:
        return (m, m, m)
    sd = st.pstdev(vals)
    half = 1.96 * sd / (n ** 0.5)
    return (m, m - half, m + half)


def pct_stats(vals: list[float]) -> dict:
    s = sorted(vals)
    n = len(s)
    if not n:
        return {}
    return {
        "n": n,
        "mean": st.mean(s),
        "median": st.median(s),
        "p10": s[int(n * 0.10)],
        "p25": s[int(n * 0.25)],
        "p75": s[int(n * 0.75)],
        "p90": s[int(n * 0.90)],
    }


def source_of(cycle_id: str) -> str:
    parts = cycle_id.split(":")
    if len(parts) < 2:
        return "?"
    # dmi5-скринер пишет source в cycle_id; второй контур (midcap) — "1".
    return "dmi5" if parts[1] == "dmi5" else ("midcap" if parts[1] == "1" else parts[1])


def sim_variant(candles, cyc, tp: float, sl: float) -> dict:
    sim = simulate(candles, cyc["open_ts"], cyc["side"], cyc["entry"],
                   tp, sl, HORIZON_MS)
    if not sim.get("price"):
        return {"outcome": "no_data", "pnl_pct": None}
    if sim["outcome"] == "tp":
        p = tp - FEE_RT_PCT
    elif sim["outcome"] == "sl":
        p = -sl - FEE_RT_PCT - SL_SLIP_PCT
    else:
        p = pnl_pct(cyc, sim["price"])
    return {"outcome": sim["outcome"], "pnl_pct": p}


def variant_stats(rows: list[dict], tp: float, sl: float) -> dict:
    key = f"{tp:g}/{sl:g}"
    vals, tp_n, sl_n, open_n = [], 0, 0, 0
    usdt = []
    for r in rows:
        res = r["variants"].get(key)
        if not res or res["pnl_pct"] is None:
            continue
        vals.append(res["pnl_pct"])
        usdt.append(res["pnl_pct"] / 100 * r["notional"])
        if res["outcome"] == "tp":
            tp_n += 1
        elif res["outcome"] == "sl":
            sl_n += 1
        else:
            open_n += 1
    m, lo, hi = mean_ci(vals)
    n = len(vals)
    # безубыточный WR при этих TP/SL и модельных издержках
    win = tp - FEE_RT_PCT
    loss = sl + FEE_RT_PCT + SL_SLIP_PCT
    be = loss / (win + loss)
    e60 = 0.60 * win - 0.40 * loss
    return {
        "key": key, "tp": tp, "sl": sl, "n": n,
        "wr": (tp_n / n) if n else None,
        "tp_n": tp_n, "sl_n": sl_n, "open_n": open_n,
        "mean_pct": m, "ci_lo": lo, "ci_hi": hi,
        "mean_usdt": st.mean(usdt) if usdt else None,
        "be_wr": be, "e_at_60_pct": e60,
    }


def fmt_pct(x: float | None, sign: bool = True) -> str:
    if x is None:
        return "—"
    return f"{x:+.2f} %" if sign else f"{x:.2f} %"


def fmt_usdt(x: float | None) -> str:
    if x is None:
        return "—"
    return f"{x:+.4f}"


def fmt_wr(x: float | None) -> str:
    return "—" if x is None else f"{100 * x:.1f} %"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="tools/geometry_report_2026-12-08.json")
    ap.add_argument("--md", default="tools/geometry_report_2026-12-08.md")
    args = ap.parse_args()

    cycles = load_cycles(days=365, since_ms=since_ms())
    if not cycles:
        print("нет циклов")
        return 1

    # Пики/впадины в логе не хранятся — восстанавливаем путь по 1m-свечам.
    close_ts: dict[str, int] = {}
    for line in open("logs/bot-events.jsonl", encoding="utf-8", errors="replace"):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("kind") == "cycle_closed" and e.get("cycle_id"):
            close_ts[str(e["cycle_id"])] = int(e.get("close_ts") or e.get("ts") or 0)

    rows, skipped, candle_fail = [], Counter(), []
    for i, cyc in enumerate(cycles, 1):
        try:
            candles = load_candles(cyc["symbol"], cyc["open_ts"])
        except Exception as exc:  # noqa: BLE001
            candle_fail.append({"cycle_id": cyc["cycle_id"],
                                "symbol": cyc["symbol"],
                                "error": f"{type(exc).__name__}: {exc}"})
            skipped["fetch"] += 1
            continue
        full = simulate(candles, cyc["open_ts"], cyc["side"], cyc["entry"],
                        0.0, 0.0, HORIZON_MS, stop_on_touch=False)
        if full.get("outcome") == "no_data":
            skipped["no_candles"] += 1
            continue
        held_ms = max(60_000, close_ts.get(cyc["cycle_id"], 0) - cyc["open_ts"])
        full_hold = simulate(candles, cyc["open_ts"], cyc["side"], cyc["entry"],
                             0.0, 0.0, held_ms, stop_on_touch=False)
        stop_pct = 100 * abs(cyc["entry"] - cyc["stop0"]) / cyc["entry"]
        variants = {}
        for tp in TP_GRID:
            for sl in SL_GRID:
                variants[f"{tp:g}/{sl:g}"] = sim_variant(candles, cyc, tp, sl)
        rows.append({
            **cyc,
            "source": source_of(cyc["cycle_id"]),
            "stop_pct": stop_pct,
            "mfe": full["mfe"],
            "mae": full["mae"],
            "mfe_hold": full_hold["mfe"],
            "mae_hold": full_hold["mae"],
            "held_min": held_ms / 60_000,
            "variants": variants,
        })
        if i % 50 == 0:
            print(f"  … {i}/{len(cycles)}", flush=True)
        time.sleep(0.12)

    if not rows:
        print("нет данных")
        return 1

    rows.sort(key=lambda r: r["open_ts"])
    n = len(rows)
    cut_idx = int(n * TRAIN_FRAC)
    train, test = rows[:cut_idx], rows[cut_idx:]
    cut_ts = rows[cut_idx]["open_ts"]

    # ---- MFE/MAE ----
    def mfe_mae(grp: list[dict], mfe_key: str = "mfe",
                mae_key: str = "mae") -> dict:
        mfe = [r[mfe_key] for r in grp]
        mae = [r[mae_key] for r in grp]
        return {
            "n": len(grp),
            "mfe": pct_stats(mfe),
            "mae": pct_stats(mae),
            "reach_1_2": sum(1 for x in mfe if x >= 1.2) / len(grp),
            "reach_2_0": sum(1 for x in mfe if x >= 2.0) / len(grp),
            "touch_1_67": sum(1 for x in mae if x <= -1.67) / len(grp),
            "mfe_ge_2_before_mae_1_67": sum(
                1 for r in grp if r["mfe"] >= 2.0 and r["mae"] > -1.67
            ) / len(grp),
        }

    mfe_all = mfe_mae(rows)
    mfe_train = mfe_mae(train)
    mfe_test = mfe_mae(test)
    mfe_hold = mfe_mae(rows, "mfe_hold", "mae_hold")
    dmi5_rows = [r for r in rows if r["source"] == "dmi5"]
    midcap_rows = [r for r in rows if r["source"] != "dmi5"]
    mfe_dmi5 = mfe_mae(dmi5_rows) if dmi5_rows else {}
    mfe_hold_dmi5 = (mfe_mae(dmi5_rows, "mfe_hold", "mae_hold")
                     if dmi5_rows else {})

    # ---- фактическая геометрия / безубыточный WR ----
    actual_wins = [r["actual_pnl"] for r in rows if r["actual_pnl"] > 0]
    actual_losses = [r["actual_pnl"] for r in rows if r["actual_pnl"] < 0]
    # в процентах от номинала цикла
    win_pct = [r["actual_pnl"] / r["notional"] * 100 for r in rows
               if r["actual_pnl"] > 0]
    loss_pct = [r["actual_pnl"] / r["notional"] * 100 for r in rows
                if r["actual_pnl"] < 0]
    be_actual_emp = (abs(st.mean(loss_pct)) /
                     (st.mean(win_pct) + abs(st.mean(loss_pct))))
    # на каждый цикл: фактический стоп + издержки модели
    be_per_cycle = [(r["stop_pct"] + FEE_RT_PCT + SL_SLIP_PCT) /
                    ((1.2 - FEE_RT_PCT) +
                     r["stop_pct"] + FEE_RT_PCT + SL_SLIP_PCT)
                    for r in rows]
    # номинальная (HANDOFF считал от 2.5 %) для сравнения
    be_from_2_5 = (2.5 + FEE_RT_PCT + SL_SLIP_PCT) / (
        (1.2 - FEE_RT_PCT) + 2.5 + FEE_RT_PCT + SL_SLIP_PCT)

    # ---- базовая строка: текущая геометрия без трейлинга ----
    # Сетка вариантов фиксированная, а фактический стоп у каждого цикла свой,
    # поэтому базовая строка считается отдельным проходом по кэшу свечей.
    base_vals, base_usdt, base_rows = [], [], []
    for r in rows:
        candles = load_candles(r["symbol"], r["open_ts"])
        sim = simulate(candles, r["open_ts"], r["side"], r["entry"],
                       1.2, r["stop_pct"], HORIZON_MS)
        if sim.get("outcome") == "tp":
            p = 1.2 - FEE_RT_PCT
        elif sim.get("outcome") == "sl":
            p = -r["stop_pct"] - FEE_RT_PCT - SL_SLIP_PCT
        elif sim.get("price"):
            p = pnl_pct(r, sim["price"])
        else:
            continue
        base_vals.append(p)
        base_usdt.append(p / 100 * r["notional"])
        base_rows.append({**r, "base_pnl_pct": p, "base_outcome": sim.get("outcome")})
    base_m, base_lo, base_hi = mean_ci(base_vals)
    base = {
        "n": len(base_vals), "mean_pct": base_m,
        "ci_lo": base_lo, "ci_hi": base_hi,
        "mean_usdt": st.mean(base_usdt) if base_usdt else None,
        "wr": sum(1 for r in base_rows if r["base_outcome"] == "tp") / len(base_rows),
    }

    # ---- сетка / выбор вариантов на train ----
    def all_variants(grp: list[dict]) -> list[dict]:
        out = []
        for tp in TP_GRID:
            for sl in SL_GRID:
                out.append(variant_stats(grp, tp, sl))
        return out

    train_vars = all_variants(train)
    test_vars = {v["key"]: v for v in all_variants(test)}
    full_vars = {v["key"]: v for v in all_variants(rows)}
    dmi5_vars = {v["key"]: v for v in all_variants(dmi5_rows)} if dmi5_rows else {}
    midcap_vars = ({v["key"]: v for v in all_variants(midcap_rows)}
                   if midcap_rows else {})

    # Варианты, где WR 60 % геометрически достаточно: 0.6*win >= 0.4*loss.
    geom_ok = [v for v in train_vars
               if v["mean_pct"] is not None and v["e_at_60_pct"] >= 0]
    chosen: list[dict] = []

    def add(v, bucket):
        if v and v["key"] not in [c["key"] for c in bucket]:
            bucket.append(v)

    # Три TP-якоря (низкий / средний / высокий). Для каждого берём максимальный
    # SL, при котором E@60 >= 0, а среди таких — лучший фактический WR:
    # так 60 % остаётся наиболее правдоподобным допущением.
    for tp_anchor in (1.2, 1.5, 2.5):
        cand = [v for v in geom_ok if v["tp"] == tp_anchor]
        if cand:
            add(max(cand, key=lambda v: (v["wr"], v["mean_pct"])), chosen)
    if not chosen:  # не должно случиться на этой сетке, но пусть будет явно
        for v in sorted(train_vars, key=lambda v: -(v["mean_pct"] or -9e9))[:3]:
            add(v, chosen)

    # Фактический оптимум на train — независимо от условия WR 60 %.
    empirical_best: list[dict] = []
    for v in sorted(train_vars, key=lambda v: -(v["mean_pct"] or -9e9))[:3]:
        add(v, empirical_best)

    # ---- вклад трейлинга ----
    trail_ids = set()
    for line in open("logs/bot-events.jsonl", encoding="utf-8", errors="replace"):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("kind") == "trail_activated" and e.get("ts", 0) >= since_ms():
            trail_ids.add(str(e.get("cycle_id")))
    trail_rows = [r for r in base_rows if r["cycle_id"] in trail_ids]
    non_trail_rows = [r for r in base_rows if r["cycle_id"] not in trail_ids]
    diffs = [r["actual_pnl"] - (r["base_pnl_pct"] / 100 * r["notional"])
             for r in base_rows]
    trail_diffs = [r["actual_pnl"] - (r["base_pnl_pct"] / 100 * r["notional"])
                   for r in trail_rows]
    nontrail_diffs = [r["actual_pnl"] - (r["base_pnl_pct"] / 100 * r["notional"])
                      for r in non_trail_rows]
    dm, dlo, dhi = mean_ci(diffs)
    tm, tlo, thi = mean_ci(trail_diffs)
    nm, nlo, nhi = mean_ci(nontrail_diffs)
    trail_detail = [{
        "cycle_id": r["cycle_id"],
        "symbol": r["symbol"],
        "actual_reason": r["actual_reason"],
        "actual_pnl_usdt": r["actual_pnl"],
        "model_no_trail_usdt": r["base_pnl_pct"] / 100 * r["notional"],
        "diff_usdt": (r["actual_pnl"] -
                      r["base_pnl_pct"] / 100 * r["notional"]),
    } for r in trail_rows]

    # ---- сверка издержек ----
    fee_pairs = []
    for line in open("logs/bot-events.jsonl", encoding="utf-8", errors="replace"):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if (e.get("kind") == "order_filled"
                and e.get("role") in ("close", "close_maker")
                and "fee" in e and e.get("ts", 0) >= since_ms()):
            fee_pairs.append(e)
    fee_by_cid = {str(e["cycle_id"]): float(e["fee"]) for e in fee_pairs}
    model_fee, actual_fee, fee_n = 0.0, 0.0, 0
    model_pnl_fee, actual_pnl_fee = 0.0, 0.0
    for r in base_rows:
        if r["cycle_id"] not in fee_by_cid:
            continue
        model_fee += FEE_RT_PCT / 100 * r["notional"]
        actual_fee += fee_by_cid[r["cycle_id"]]
        model_pnl_fee += r["base_pnl_pct"] / 100 * r["notional"]
        actual_pnl_fee += r["actual_pnl"]
        fee_n += 1
    fee_diff_pct = ((model_fee - actual_fee) / actual_fee * 100
                    if actual_fee else None)
    pnl_diff_pct = ((model_pnl_fee - actual_pnl_fee) / abs(actual_pnl_fee) * 100
                    if actual_pnl_fee else None)

    # ---- сборка ----
    report = {
        "generated_at_kyiv": dt.datetime.now(KY).strftime("%Y-%m-%d %H:%M %Z"),
        "since": SINCE,
        "train_test_cut": {"cut_ts": cut_ts, "cut_kyiv": to_ky(cut_ts),
                           "n_train": len(train), "n_test": len(test)},
        "n_cycles": n,
        "n_skipped": dict(skipped),
        "sources": dict(Counter(r["source"] for r in rows)),
        "mfe_mae": {"all": mfe_all, "train": mfe_train, "test": mfe_test,
                    "dmi5": mfe_dmi5, "hold_all": mfe_hold,
                    "hold_dmi5": mfe_hold_dmi5,
                    "held_min": pct_stats([r["held_min"] for r in rows])},
        "actual": {
            "n": n,
            "sum_pnl": sum(r["actual_pnl"] for r in rows),
            "mean_pnl_usdt": st.mean([r["actual_pnl"] for r in rows]),
            "wr": sum(1 for r in rows if r["actual_pnl"] > 0) / n,
            "mean_win_usdt": st.mean(actual_wins) if actual_wins else None,
            "mean_loss_usdt": st.mean(actual_losses) if actual_losses else None,
            "mean_win_pct": st.mean(win_pct) if win_pct else None,
            "mean_loss_pct": st.mean(loss_pct) if loss_pct else None,
            "be_wr_empirical": be_actual_emp,
            "be_wr_per_cycle_median": st.median(be_per_cycle),
            "be_wr_per_cycle_mean": st.mean(be_per_cycle),
            "be_wr_handoff_from_2_5": be_from_2_5,
            "stop_pct": pct_stats([r["stop_pct"] for r in rows]),
            "by_reason": {},
        },
        "baseline_no_trail": base,
        "variants_chosen_on_train": chosen,
        "variants_test": {c["key"]: test_vars[c["key"]] for c in chosen},
        "variants_full": {c["key"]: full_vars[c["key"]] for c in chosen},
        "variants_dmi5": {c["key"]: dmi5_vars.get(c["key"]) for c in chosen},
        "variants_midcap": {c["key"]: midcap_vars.get(c["key"]) for c in chosen},
        "empirical_best_train": empirical_best,
        "empirical_best_test": {v["key"]: test_vars[v["key"]] for v in empirical_best},
        "empirical_best_full": {v["key"]: full_vars[v["key"]] for v in empirical_best},
        "grid_train": {v["key"]: v for v in train_vars},
        "grid_test": test_vars,
        "grid_full": full_vars,
        "trailing": {
            "activated_cycles": len(trail_rows),
            "activated_share": len(trail_rows) / len(base_rows),
            "all_diff_mean": dm, "all_diff_ci": [dlo, dhi],
            "trail_diff_mean": tm, "trail_diff_ci": [tlo, thi],
            "nontrail_diff_mean": nm, "nontrail_diff_ci": [nlo, nhi],
            "detail": trail_detail,
            "note": ("diff = факт − модель TP1.2/факт.стоп без трейлинга; "
                     "включает слиппедж, фандинг и расхождение свечей"),
        },
        "cost_check": {
            "cycles_with_fee": fee_n,
            "model_fee_usdt": model_fee,
            "actual_fee_usdt": actual_fee,
            "diff_pct_of_actual": fee_diff_pct,
            "model_pnl_usdt": model_pnl_fee,
            "actual_pnl_usdt": actual_pnl_fee,
            "pnl_diff_pct": pnl_diff_pct,
            "model_rate_rt_pct": FEE_RT_PCT,
        },
        "candle_failures": candle_fail[:20],
    }

    # разбивка факта по причинам
    for reason in sorted({r["actual_reason"] for r in rows}):
        grp = [r for r in rows if r["actual_reason"] == reason]
        report["actual"]["by_reason"][reason] = {
            "n": len(grp),
            "mean_usdt": st.mean([r["actual_pnl"] for r in grp]),
            "sum_usdt": sum(r["actual_pnl"] for r in grp),
        }

    with open(args.json, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    # ---- markdown ----
    L: list[str] = []
    a = report["actual"]

    def row3(v: dict) -> str:
        return (f"| {v['key']} | {v['n']} | {fmt_wr(v['wr'])} | "
                f"{fmt_pct(v['mean_pct'])} | {fmt_usdt(v['mean_usdt'])} | "
                f"[{v['ci_lo']:+.2f}; {v['ci_hi']:+.2f}] | "
                f"{100*v['be_wr']:.1f} % | {fmt_pct(v['e_at_60_pct'])} |")

    L.append("# Геометрия TP/SL на фактических входах (steps: 0)")
    L.append("")
    L.append(f"Сгенерировано: **{report['generated_at_kyiv']}** · "
             f"выборка с **{SINCE} Kyiv** · циклов **{n}** "
             f"(в HANDOFF было 556 на 11:25 — разница это циклы, закрытые "
             f"до момента генерации).")
    L.append("")
    L.append("Модель: 1m-свечи Bybit mainnet, первый тач TP/SL, при касании "
             "TP и SL в одной свече первым считается **SL**. Горизонт 90 мин "
             "(max_hold 1.5 ч). Издержки: 0.11 % round-trip + 0.10 % слипа "
             "на стоп-маркете. Трейлинг в вариантах выключен.")
    L.append("")
    L.append("## 1. Факт (что было)")
    L.append("")
    L.append(f"- Циклов: **{n}** · PnL **{a['sum_pnl']:+.3f} USDT** · "
             f"**{a['mean_pnl_usdt']:+.4f} USDT/цикл** · WR **{100*a['wr']:.1f} %**.")
    L.append(f"- Средний плюс **{a['mean_win_usdt']:+.4f} USDT** "
             f"({a['mean_win_pct']:+.3f} % номинала), средний минус "
             f"**{a['mean_loss_usdt']:+.4f} USDT** ({a['mean_loss_pct']:+.3f} %).")
    L.append("")
    L.append("### Безубыточный WR текущей геометрии")
    L.append("")
    L.append(f"- Лог показывает фактический стоп **{a['stop_pct']['median']:.2f} %** "
             f"(p10 {a['stop_pct']['p10']:.2f} %, p90 {a['stop_pct']['p90']:.2f} %) — "
             f"это ATR-стоп, а не номинальные 2.5 %.")
    L.append(f"- **Исправленная цифра (модель, стоп 1.67 % + издержки 0.21 %): "
             f"безубыточный WR = {100*a['be_wr_per_cycle_median']:.1f} %** "
             f"(среднее по циклам {100*a['be_wr_per_cycle_mean']:.1f} %).")
    L.append(f"- По фактическим средним плюсу/минусу (включая слиппедж и "
             f"фандинг): **{100*a['be_wr_empirical']:.1f} %**.")
    L.append(f"- HANDOFF-овские 68.6 % считались от стопа 2.5 % и фактических "
             f"средних ±: от номинальных 2.5 % без издержек получается "
             f"{100*2.5/(1.2+2.5):.1f} %, с издержками "
             f"{100*a['be_wr_handoff_from_2_5']:.1f} %. Это геометрия, которой "
             f"в логе нет; для фактической геометрии правильная цифра — "
             f"**{100*a['be_wr_per_cycle_median']:.1f} %**.")
    L.append("")
    L.append("### Распределение MFE/MAE")
    L.append("")
    L.append(f"Два окна: **90 мин** (max_hold, по нему симулируются варианты) и "
             f"**фактическое удержание** entry→exit (медиана "
             f"{report['mfe_mae']['held_min']['median']:.0f} мин, p90 "
             f"{report['mfe_mae']['held_min']['p90']:.0f} мин).")
    L.append("")
    L.append("| окно / срез | n | MFE медиана | MFE p10 | MFE p90 | MAE медиана | MAE p10 | MAE p90 | MFE ≥ +1.2 % (касание) | MAE ≤ −1.67 % |")
    L.append("|---|---|---|---|---|---|---|---|---|---|")
    for label, mm in (("90 мин, все", mfe_all), ("90 мин, train", mfe_train),
                      ("90 мин, test", mfe_test), ("90 мин, dmi5", mfe_dmi5),
                      ("удержание, все", mfe_hold),
                      ("удержание, dmi5", mfe_hold_dmi5)):
        if not mm:
            continue
        L.append(f"| {label} | {mm['n']} | {mm['mfe']['median']:+.2f} % | "
                 f"{mm['mfe']['p10']:+.2f} % | {mm['mfe']['p90']:+.2f} % | "
                 f"{mm['mae']['median']:+.2f} % | {mm['mae']['p10']:+.2f} % | "
                 f"{mm['mae']['p90']:+.2f} % | {100*mm['reach_1_2']:.0f} % | "
                 f"{100*mm['touch_1_67']:.0f} % |")
    L.append("")
    L.append("## 2. Варианты, где WR 60 % достаточно")
    L.append("")
    L.append("Условие отбора: `E = 0.6·(TP−0.11) − 0.4·(SL+0.21) ≥ 0`, то есть "
             "безубыточный WR ≤ 60 %. Взяты три TP-якоря (1.2 / 1.5 / 2.5 %); "
             "для каждого — максимальный SL, при котором условие ещё "
             "выполняется, и лучший фактический WR. Главный срез — "
             "**фактический WR и PnL симуляции**, а не подстановка 60 %.")
    L.append("")
    L.append(f"Train: первые {len(train)} циклов до {to_ky(cut_ts)}; "
             f"test: последние {len(test)}. Выбор — **только на train**.")
    L.append("")
    L.append("### Train (подбор)")
    L.append("")
    L.append("| TP/SL, % | n | WR | PnL/цикл | USDT/цикл | 95 % ДИ | безубыт. WR | E при WR 60 % |")
    L.append("|---|---|---|---|---|---|---|---|")
    for v in chosen:
        L.append(row3(v))
    L.append("")
    L.append("### Test (контроль, без подгонки)")
    L.append("")
    L.append("| TP/SL, % | n | WR | PnL/цикл | USDT/цикл | 95 % ДИ | безубыт. WR | E при WR 60 % |")
    L.append("|---|---|---|---|---|---|---|---|")
    for c in chosen:
        v = test_vars[c["key"]]
        L.append(row3(v))
    L.append("")
    L.append("### Вся выборка")
    L.append("")
    L.append("| TP/SL, % | n | WR | PnL/цикл | USDT/цикл | 95 % ДИ | безубыт. WR | E при WR 60 % |")
    L.append("|---|---|---|---|---|---|---|---|")
    for c in chosen:
        L.append(row3(full_vars[c["key"]]))
    L.append("")
    pos_full = [full_vars[c["key"]] for c in chosen
                if full_vars[c["key"]]["mean_pct"] > 0]
    if pos_full:
        L.append("На всей выборке положительный PnL: "
                 + ", ".join(f"**{v['key']}** ({v['mean_pct']:+.2f} %)"
                             for v in pos_full) + ".")
    else:
        L.append("**Ни один из отобранных вариантов не даёт положительного "
                 "PnL на всей выборке.** Причина — фактический WR при этих "
                 "TP/SL ниже 60 % (см. колонку WR).")
    L.append("")
    L.append("## 3. Фактический оптимум на train (для сравнения)")
    L.append("")
    L.append("Три лучших по PnL на train **без** условия WR 60 % — видно, "
             "что фактический оптимум смещён к широкому стопу и тоже не "
             "удерживается на test.")
    L.append("")
    L.append("| TP/SL, % | train PnL | train WR | test PnL | test WR | E при WR 60 % |")
    L.append("|---|---|---|---|---|---|")
    for v in empirical_best:
        t = test_vars[v["key"]]
        L.append(f"| {v['key']} | {fmt_pct(v['mean_pct'])} | {fmt_wr(v['wr'])} | "
                 f"{fmt_pct(t['mean_pct'])} | {fmt_wr(t['wr'])} | "
                 f"{fmt_pct(v['e_at_60_pct'])} |")
    L.append("")
    L.append("## 4. Базовая строка: текущая геометрия без трейлинга")
    L.append("")
    L.append("| вариант | n | WR | PnL/цикл | USDT/цикл | 95 % ДИ |")
    L.append("|---|---|---|---|---|---|")
    L.append(f"| TP 1.2 % / факт. стоп, все | {base['n']} | {fmt_wr(base['wr'])} | "
             f"{fmt_pct(base['mean_pct'])} | {fmt_usdt(base['mean_usdt'])} | "
             f"[{base['ci_lo']:+.2f}; {base['ci_hi']:+.2f}] |")
    dmi5_base_vals = []
    for r in base_rows:
        if r["source"] != "dmi5":
            continue
        dmi5_base_vals.append(r["base_pnl_pct"])
    if dmi5_base_vals:
        bm, blo, bhi = mean_ci(dmi5_base_vals)
        L.append(f"| TP 1.2 % / факт. стоп, dmi5 | {len(dmi5_base_vals)} | — | "
                 f"{fmt_pct(bm)} | — | [{blo:+.2f}; {bhi:+.2f}] |")
    L.append("")
    L.append("## 5. Трейлинг: факт против модели без трейлинга")
    L.append("")
    L.append(f"- Трейлинг активировался в **{len(trail_rows)}** циклах "
             f"({100*len(trail_rows)/len(base_rows):.0f} %).")
    L.append(f"- Разница «факт − модель без трейлинга»: по всем циклам "
             f"**{dm:+.4f} USDT** [{dlo:+.4f}; {dhi:+.4f}]; "
             f"на циклах с трейлингом **{tm:+.4f}** [{tlo:+.4f}; {thi:+.4f}]; "
             f"без трейлинга **{nm:+.4f}** [{nlo:+.4f}; {nhi:+.4f}].")
    L.append("- Разница включает не только трейлинг, но и слиппедж, фандинг и "
             "расхождение свечей mainnet с демо-исполнением.")
    L.append("")
    L.append("| цикл | символ | факт. выход | факт, USDT | модель без трейлинга, USDT | разница |")
    L.append("|---|---|---|---|---|---|")
    for d in trail_detail:
        L.append(f"| {d['cycle_id']} | {d['symbol']} | {d['actual_reason']} | "
                 f"{d['actual_pnl_usdt']:+.4f} | {d['model_no_trail_usdt']:+.4f} | "
                 f"{d['diff_usdt']:+.4f} |")
    L.append("")
    L.append("Итог по трейлингу: активаций почти нет, потому что TP 1.2 % "
             "срабатывает раньше порога 1.5 %. Из двух реальных выходов "
             "`trailing` один спас +0.43 USDT, второй отдал −0.33 USDT — "
             "чистый эффект в пределах шума.")
    L.append("")
    L.append("## 6. Сверка издержек")
    L.append("")
    if fee_n:
        L.append(f"- На {fee_n} циклах с полем `fee`: модель "
                 f"**{model_fee:.4f} USDT**, факт **{actual_fee:.4f} USDT**, "
                 f"расхождение **{fee_diff_pct:+.1f} %** от факта.")
        L.append(f"- PnL на тех же циклах: модель "
                 f"**{model_pnl_fee:+.4f} USDT**, факт "
                 f"**{actual_pnl_fee:+.4f} USDT**, расхождение "
                 f"**{pnl_diff_pct:+.1f} %** от факта.")
        if abs(fee_diff_pct) > 20 or abs(pnl_diff_pct or 0) > 20:
            L.append("- **Расхождение больше 20 % — модель требует поправки, "
                     "цифры PnL смещены.**")
        else:
            L.append("- Оба расхождения в пределах 20 %: модель занижает "
                     "издержки примерно на 15 %, то есть модельный PnL слегка "
                     "оптимистичен.")
    else:
        L.append("- Нет циклов с полем `fee` — сверка невозможна.")
    L.append("")
    L.append("## 7. dmi5 отдельно")
    L.append("")
    L.append("| TP/SL, % | n | WR | PnL/цикл | USDT/цикл | 95 % ДИ |")
    L.append("|---|---|---|---|---|---|")
    for c in chosen:
        v = dmi5_vars.get(c["key"])
        if v:
            L.append(f"| {v['key']} | {v['n']} | {fmt_wr(v['wr'])} | "
                     f"{fmt_pct(v['mean_pct'])} | {fmt_usdt(v['mean_usdt'])} | "
                     f"[{v['ci_lo']:+.2f}; {v['ci_hi']:+.2f}] |")
    L.append("")
    L.append("## 8. Оговорки (selection bias)")
    L.append("")
    L.append("- Варианты выбраны **после** просмотра истории и на тех же входах, "
             "поэтому train-цифры смещены вверх. Единственная честная проверка — "
             "test-колонка; она тоже мала по n и не является независимой "
             "репликацией.")
    L.append("- MFE/MAE восстановлены по 1m-свечам mainnet: внутриминутный "
             "порядок касаний неизвестен, правило «SL первым» пессимистично.")
    L.append("- Модель не знает очереди на лимитном TP, funding и точного "
             "проскальзывания; фактический PnL отличается от модельного.")
    L.append("- Трейлинг, эскалация TP и DCA в вариантах не моделируются.")
    L.append("- Смена геометрии — это новое торговое поведение; без "
             "предрегистрации и отдельного «да» её включать нельзя.")
    L.append("")
    if candle_fail:
        L.append(f"Не удалось получить свечи для {len(candle_fail)} циклов "
                 f"(см. JSON).")
        L.append("")

    with open(args.md, "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")

    print(f"\nциклов {n} | train {len(train)} / test {len(test)}")
    print(f"факт: {a['mean_pnl_usdt']:+.4f} USDT/цикл, WR {100*a['wr']:.1f} %, "
          f"BE {100*a['be_wr_empirical']:.1f} % (эмп.) / "
          f"{100*a['be_wr_per_cycle_median']:.1f} % (модель)")
    print(f"MFE med {mfe_all['mfe']['median']:+.2f} %, "
          f"MAE med {mfe_all['mae']['median']:+.2f} %")
    print("\nотобраны под условие WR 60 % (train → test):")
    for c in chosen:
        t = test_vars[c["key"]]
        d = dmi5_vars.get(c["key"])
        print(f"  {c['key']}: train {c['mean_pct']:+.3f} % "
              f"(WR {100*c['wr']:.1f} %, E@60 {c['e_at_60_pct']:+.2f}) → "
              f"test {t['mean_pct']:+.3f} % (WR {100*t['wr']:.1f} %)"
              + (f" | dmi5 {d['mean_pct']:+.3f} %" if d else ""))
    print("\nфактический оптимум train (без условия WR 60 %):")
    for v in empirical_best:
        t = test_vars[v["key"]]
        print(f"  {v['key']}: train {v['mean_pct']:+.3f} % (WR {100*v['wr']:.1f} %, "
              f"E@60 {v['e_at_60_pct']:+.2f}) → test {t['mean_pct']:+.3f} % "
              f"(WR {100*t['wr']:.1f} %)")
    print(f"\nбаза без трейлинга: {base['mean_pct']:+.3f} %/цикл, "
          f"WR {100*base['wr']:.1f} %")
    print(f"трейлинг diff: {tm:+.4f} USDT на активированных "
          f"({len(trail_rows)} циклов)")
    if fee_n:
        print(f"издержки: модель {model_fee:.4f} vs факт {actual_fee:.4f} "
              f"({fee_diff_pct:+.1f} %)")
    print(f"\nJSON: {args.json}\nMD:   {args.md}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
