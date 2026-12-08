#!/usr/bin/env python3
"""fade_vs_bot.py — срез «зеркало против бота» по одним и тем же signal_id.

Зачем
-----
Сводка `fade_ab.py --summary` считает зеркало само по себе, а
`tools/last_hour_kyiv.py` — бота самого по себе. Составы выборок при этом
разные, и сравнивать «−7.6 у бота» с «+1.4 у зеркала» некорректно: это разные
наборы сделок.

Здесь берётся **пересечение**: сигналы, на которые среагировали оба контура.
Один сигнал — две стороны — две строки результата в одной шкале.

Шкала
-----
Результат обеих сторон приводится к процентам от номинала:
  * у зеркала это `pnl_pct` из журнала (вход 20 USDT, без плеча и DCA);
  * у бота это `pnl / notional * 100`, где notional — фактический номинал
    цикла (20 USDT, а с докупкой 60). Иначе лестница DCA искажала бы
    сравнение: −0.72 USDT при номинале 60 — это −1.2 %, а не −3.6 %.

Что попадает в отчёт
--------------------
Все позиции зеркала. Для каждой — что сделал бот на том же сигнале:
`cycle_closed` (с причиной и PnL), `cycle_opened` без закрытия («открыт на
момент отчёта»), `signal_rejected` (с причиной) или «не дошло» (бот сигнал
не увидел). Пропущенные ботом сигналы — тоже результат A/B, их нельзя
молча выбрасывать.

Usage
-----
    python3 tools/fade_vs_bot.py                # весь прогон зеркала
    python3 tools/fade_vs_bot.py --hours 24     # только последние 24 ч
    python3 tools/fade_vs_bot.py --json         # машинный вывод
"""

from __future__ import annotations

import argparse
import json
import statistics as st
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
KYIV = ZoneInfo("Europe/Kyiv")

BOT_JOURNAL = "logs/bot-events.jsonl"
FADE_JOURNAL = "logs/fade-ab-events.jsonl"


def read_jsonl(path: Path):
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
                    yield rec
    except OSError:
        return


def load_bot(path: Path) -> dict[str, dict]:
    """cycle_id (= signal_id) → {opened, closed, rejected}."""
    out: dict[str, dict] = {}
    for rec in read_jsonl(path):
        kind = rec.get("kind")
        cid = str(rec.get("cycle_id") or rec.get("signal_id") or "")
        if not cid:
            continue
        slot = out.setdefault(cid, {})
        if kind == "cycle_opened":
            slot["opened"] = rec
        elif kind == "cycle_closed":
            slot["closed"] = rec
        elif kind == "signal_rejected":
            slot["rejected"] = rec
    return out


def load_mirror(path: Path) -> tuple[list[dict], dict[str, dict]]:
    opened: list[dict] = []
    closed: dict[str, dict] = {}
    for rec in read_jsonl(path):
        kind = rec.get("kind")
        sid = str(rec.get("signal_id") or "")
        if not sid:
            continue
        if kind == "fade_ab_opened":
            opened.append(rec)
        elif kind == "fade_ab_closed":
            closed[sid] = rec
    return opened, closed


def _ts_ms(rec: dict) -> int:
    ts = int(rec.get("ts") or 0)
    return ts * 1000 if 0 < ts < 10 ** 11 else ts


def bot_pnl_pct(closed: dict) -> float | None:
    """PnL бота в % от номинала: лестница DCA не должна искажать сравнение."""
    notional = float(closed.get("notional") or 0)
    if not notional:
        return None
    return float(closed.get("pnl") or 0) / notional * 100


def build_rows(mirror_open: list[dict], mirror_closed: dict[str, dict],
               bot: dict[str, dict], since_ms: int = 0) -> list[dict]:
    rows: list[dict] = []
    for op in mirror_open:
        sid = str(op["signal_id"])
        ts = _ts_ms(op)
        if ts < since_ms:
            continue
        b = bot.get(sid) or {}
        b_closed = b.get("closed") or {}
        b_opened = b.get("opened") or {}
        m_closed = mirror_closed.get(sid) or {}
        if b_closed:
            b_status = "closed"
        elif b_opened:
            b_status = "open"
        elif b.get("rejected"):
            b_status = "rejected"
        else:
            b_status = "absent"
        rows.append({
            "ts": ts,
            "signal_id": sid,
            "symbol": op.get("symbol"),
            "signal_side": op.get("signal_side"),
            "bot_side": b_closed.get("side") or b_opened.get("side"),
            "bot_status": b_status,
            "bot_reject_reason": (b.get("rejected") or {}).get("reason"),
            "bot_exit": b_closed.get("exit_reason"),
            "bot_pnl_usdt": float(b_closed["pnl"]) if "pnl" in b_closed else None,
            "bot_pnl_pct": bot_pnl_pct(b_closed) if b_closed else None,
            "mirror_exit": m_closed.get("exit_reason"),
            "mirror_pnl_pct": (float(m_closed["pnl_pct"])
                               if "pnl_pct" in m_closed else None),
            "mirror_pnl_usdt": (float(m_closed["pnl"]) if "pnl" in m_closed else None),
            "mirror_slip": op.get("slip_pct"),
        })
    rows.sort(key=lambda r: r["ts"])
    return rows


def aggregate(rows: list[dict]) -> dict[str, Any]:
    paired = [r for r in rows if r["bot_status"] == "closed"
              and r["mirror_pnl_pct"] is not None and r["bot_pnl_pct"] is not None]
    deltas = [r["mirror_pnl_pct"] - r["bot_pnl_pct"] for r in paired]
    both_win = sum(1 for r in paired
                   if r["mirror_pnl_pct"] > 0 and r["bot_pnl_pct"] > 0)
    both_loss = sum(1 for r in paired
                    if r["mirror_pnl_pct"] <= 0 and r["bot_pnl_pct"] <= 0)
    mirror_only = sum(1 for r in paired
                      if r["mirror_pnl_pct"] > 0 >= r["bot_pnl_pct"])
    bot_only = sum(1 for r in paired
                   if r["bot_pnl_pct"] > 0 >= r["mirror_pnl_pct"])
    return {
        "n_mirror": len(rows),
        "n_paired": len(paired),
        "n_bot_open": sum(1 for r in rows if r["bot_status"] == "open"),
        "n_bot_rejected": sum(1 for r in rows if r["bot_status"] == "rejected"),
        "n_bot_absent": sum(1 for r in rows if r["bot_status"] == "absent"),
        "bot_sum_pct": sum(r["bot_pnl_pct"] for r in paired),
        "bot_sum_usdt": sum(r["bot_pnl_usdt"] or 0 for r in paired),
        "mirror_sum_pct": sum(r["mirror_pnl_pct"] for r in paired),
        "mirror_sum_usdt": sum(r["mirror_pnl_usdt"] or 0 for r in paired),
        "bot_mean_pct": st.mean([r["bot_pnl_pct"] for r in paired]) if paired else 0.0,
        "mirror_mean_pct": (st.mean([r["mirror_pnl_pct"] for r in paired])
                            if paired else 0.0),
        "delta_mean_pct": st.mean(deltas) if deltas else 0.0,
        "delta_median_pct": st.median(deltas) if deltas else 0.0,
        "delta_sum_pct": sum(deltas),
        "both_win": both_win,
        "both_loss": both_loss,
        "mirror_only": mirror_only,
        "bot_only": bot_only,
        "bot_win_rate": (sum(1 for r in paired if r["bot_pnl_pct"] > 0) / len(paired)
                         if paired else 0.0),
        "mirror_win_rate": (sum(1 for r in paired if r["mirror_pnl_pct"] > 0) / len(paired)
                            if paired else 0.0),
        "slip_mean": st.mean([float(r["mirror_slip"]) for r in rows
                              if r["mirror_slip"] is not None]) if rows else 0.0,
    }


def print_report(rows: list[dict], agg: dict[str, Any], since_ms: int) -> None:
    if since_ms:
        began = datetime.fromtimestamp(since_ms / 1000, KYIV)
        print(f"период: с {began:%Y-%m-%d %H:%M} Kyiv")
    print(f"сделок зеркала: {agg['n_mirror']}  |  "
          f"пар с закрытым циклом бота: {agg['n_paired']}"
          f"  (без пары: открыт {agg['n_bot_open']}, "
          f"отклонён {agg['n_bot_rejected']}, не дошёл {agg['n_bot_absent']})")
    if not rows:
        print("нечего сравнивать: зеркало ещё не открывало позиций")
        return

    print()
    print(f"{'время':16s} {'символ':12s} {'бот':>22s} {'зеркало':>22s} {'Δ':>8s}")
    for r in rows:
        when = datetime.fromtimestamp(r["ts"] / 1000, KYIV).strftime("%m-%d %H:%M")
        if r["bot_status"] == "closed" and r["bot_pnl_pct"] is not None:
            b = (f"{r['bot_exit'] or '?':<16s}{r['bot_pnl_pct']:+6.2f}%")
        elif r["bot_status"] == "rejected":
            b = f"{'отклонён':<16s}{r['bot_reject_reason'] or ''}"
        elif r["bot_status"] == "open":
            b = f"{'ещё открыт':<16s}"
        else:
            b = f"{'не дошёл':<16s}"
        if r["mirror_pnl_pct"] is not None:
            m = f"{r['mirror_exit'] or '?':<16s}{r['mirror_pnl_pct']:+6.2f}%"
            d = (f"{r['mirror_pnl_pct'] - r['bot_pnl_pct']:+7.2f}%"
                 if r["bot_pnl_pct"] is not None else "—")
        else:
            m, d = f"{'ещё открыто':<16s}", "—"
        print(f"{when:16s} {str(r['symbol']):12s} {b:>22s} {m:>22s} {d:>8s}")

    if not agg["n_paired"]:
        print("\nпар с закрытым циклом нет — сравнивать нечего")
        return
    print()
    print(f"по парам (n={agg['n_paired']}):")
    print(f"  бот     сумма {agg['bot_sum_pct']:+7.1f}%  "
          f"({agg['bot_sum_usdt']:+6.2f} USDT)  "
          f"средний {agg['bot_mean_pct']:+6.2f}%  win {100 * agg['bot_win_rate']:.0f}%")
    print(f"  зеркало сумма {agg['mirror_sum_pct']:+7.1f}%  "
          f"({agg['mirror_sum_usdt']:+6.2f} USDT)  "
          f"средний {agg['mirror_mean_pct']:+6.2f}%  win {100 * agg['mirror_win_rate']:.0f}%")
    print(f"  разница: сумма {agg['delta_sum_pct']:+.1f} п.п., "
          f"средний {agg['delta_mean_pct']:+.2f} п.п., "
          f"медиана {agg['delta_median_pct']:+.2f} п.п.")
    print(f"  исходы: оба в плюс {agg['both_win']}, оба в минус {agg['both_loss']}, "
          f"только зеркало {agg['mirror_only']}, только бот {agg['bot_only']}")
    print(f"  слиппедж зеркала (средний): {agg['slip_mean']:+.3f}%")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Зеркало против бота по общим сигналам")
    ap.add_argument("--hours", type=float, default=0.0,
                    help="окно в часах от текущего момента (0 — весь прогон)")
    ap.add_argument("--bot", default=BOT_JOURNAL)
    ap.add_argument("--fade", default=FADE_JOURNAL)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    def resolve(p: str) -> Path:
        q = Path(p)
        return q if q.is_absolute() else ROOT / q

    since_ms = (int((datetime.now(KYIV) - timedelta(hours=a.hours)).timestamp() * 1000)
                if a.hours > 0 else 0)
    mirror_open, mirror_closed = load_mirror(resolve(a.fade))
    bot = load_bot(resolve(a.bot))
    rows = build_rows(mirror_open, mirror_closed, bot, since_ms)
    agg = aggregate(rows)

    if a.json:
        print(json.dumps({"rows": rows, "aggregate": agg}, ensure_ascii=False, indent=2))
        return 0
    print_report(rows, agg, since_ms)
    return 0


if __name__ == "__main__":
    sys.exit(main())
