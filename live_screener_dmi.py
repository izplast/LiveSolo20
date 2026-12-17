#!/usr/bin/env python3
"""live_screener_dmi.py — отдельный live-скринер UHLO 1m + DMI/ADX 5m.

Полноценный сигнальный источник: пишет ``signal_sent`` в общий журнал
``logs/screener-events.jsonl`` (его читает ``executor.py``), поэтому бот
торгует эти сигналы наравне с prod-скринером ``live_screener_midcap.py``.
Сам скринер ордеров не выставляет.

Правила (``config/scalp.yml``, исследовательская линия):
  * сигнал: UHLO(15) на 1m, corner_guard + extreme_guard;
  * подтверждение: DMI/ADX(7) на 5m, ADX >= 25 и спред DI > 30 (строго);
  * фильтры: NATR(14) 0.9..1.5 %, vol_mult 0 (выкл), cooldown 300 с;
  * вход считает бот, скринер только сообщает сторону и цену бара.

Данные: REST Bybit v5 ``/v5/market/kline``, только закрытые бары
(формирующийся бар отбрасывается). Вселенная по умолчанию —
``data/midcap_universe.json`` (её обновляет prod-скринер, TTL 24 ч).
С ``--use-turnover-universe`` вселенная строится по 24h обороту Bybit
и перестраивается каждые ``--universe-refresh-sec`` секунд.

Дубли с prod-скринером безопасны: ``executor._handle_signal`` отклоняет
сигнал, если по символу уже открыт цикл, а ``signal_id`` нового источника
имеет свой префикс (``SYMBOL:dmi5:ts``) и не сталкивается с prod-ID.

Запуск:
    python3 live_screener_dmi.py --once --limit 5   # проверка
    python3 live_screener_dmi.py --once             # один такт
    python3 live_screener_dmi.py --loop             # демон (по умолчанию)
    python3 live_screener_dmi.py --dry-run --once   # без записи в журнал бота
    python3 live_screener_dmi.py --status           # сводка из state.json
    python3 live_screener_dmi.py --loop --use-turnover-universe --universe-refresh-sec 60
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.scalp_strategy import BAR_MS, TFSeries, signal_candidates  # noqa: E402
from tools.shadow_filter import evaluate_shadow_values  # noqa: E402

API = "https://api.bybit.com"
DEFAULT_CONFIG = ROOT / "config" / "scalp.yml"
DEFAULT_UNIVERSE = ROOT / "data" / "midcap_universe.json"
DEFAULT_JOURNAL = ROOT / "logs" / "screener-events.jsonl"
DEFAULT_DRY_JOURNAL = ROOT / "logs" / "screener-dmi-dry.jsonl"
STATE_DIR = ROOT / "data" / "screener_dmi"
STATE_FILE = STATE_DIR / "state.json"

SOURCE = "dmi5"
POLL_SEC = 60
WORKERS = 16
# Для UHLO(15), NATR(14), vol_ratio(20) и DMI/ADX(7) хватает ~100 баров:
# рекурсивный RMA сходится за 3-4 периода, а лишние бары — это лишний трафик
# (450 символов × 1 запрос в минуту на мобильном канале).
BARS_1M = 100
BARS_5M = 100
TF_5M_MS = BAR_MS["5m"]
# 5m-бары меняются только на границе 5 минут — не дёргаем их каждый такт.
REFETCH_5M_SEC = 300
# Сигнал старше этого окна не считаем новым (защита от replay после рестарта).
FRESH_SEC = 180

EXCLUDED_SYMBOL_TYPES = frozenset({"stock", "ETF", "commodity", "forex"})


# ── сеть ────────────────────────────────────────────────────────────────────

def _get(path: str, params: dict, tries: int = 3) -> dict:
    qs = urllib.parse.urlencode(params)
    last: Exception | None = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(f"{API}{path}?{qs}", timeout=20) as r:
                data = json.load(r)
            if data.get("retCode") != 0:
                raise RuntimeError(data.get("retMsg"))
            return data
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(1.0 + i)
    raise RuntimeError(f"GET {path} failed: {last}")


def fetch_bars(sym: str, interval: str, limit: int) -> list[list]:
    """Закрытые бары [ts, o, h, l, c, v] по возрастанию ts."""
    res = _get("/v5/market/kline", {"category": "linear", "symbol": sym,
                                    "interval": interval, "limit": limit})
    rows = res["result"]["list"]
    now_ms = int(time.time() * 1000)
    step = int(interval) * 60_000
    out = []
    for r in rows:
        ts = int(r[0])
        if ts + step > now_ms:      # формирующийся бар не берём
            continue
        out.append([ts, float(r[1]), float(r[2]), float(r[3]),
                    float(r[4]), float(r[5])])
    out.sort(key=lambda x: x[0])
    return out


def fetch_bybit_tickers(base: str = API) -> dict:
    """Все линейные USDT тикеры Bybit с 24h оборотом."""
    out: dict = {}
    cursor: str | None = None
    while True:
        params: dict = {"category": "linear", "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        res = _get("/v5/market/tickers", params)
        result = res.get("result") or {}
        for it in result.get("list", []):
            sym = it.get("symbol")
            if not sym:
                continue
            out[sym] = {
                "turnover24h": float(it.get("turnover24h") or 0),
                "volume24h": float(it.get("volume24h") or 0),
                "lastPrice": float(it.get("lastPrice") or 0),
            }
        cursor = result.get("nextPageCursor")
        if not cursor:
            break
    return out


def fetch_bybit_instruments(base: str = API) -> dict:
    """Инструменты Bybit: status, symbolType для LinearPerpetual USDT."""
    out: dict = {}
    cursor: str | None = None
    while True:
        params: dict = {"category": "linear", "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        res = _get("/v5/market/instruments-info", params)
        result = res.get("result") or {}
        for it in result.get("list", []):
            sym = it.get("symbol")
            if not sym:
                continue
            if it.get("contractType") != "LinearPerpetual" or it.get("quoteCoin") != "USDT":
                continue
            out[sym] = {
                "status": it.get("status"),
                "symbolType": it.get("symbolType"),
            }
        cursor = result.get("nextPageCursor")
        if not cursor:
            break
    return out


def build_universe_by_turnover(top_n: int = 600, min_turnover_usdt: float = 1_000_000) -> tuple[list[str], dict[str, int]]:
    """Вселенная по 24h обороту Bybit вместо ранга CoinGecko.

    Возвращает (symbols отсортированные по убыванию оборота, rank_map symbol->rank).
    Ранг = позиция по обороту (1 = самый высокий оборот).
    """
    instr = fetch_bybit_instruments()
    if not instr:
        raise RuntimeError("не удалось получить инструменты Bybit")
    tickers = fetch_bybit_tickers()
    if not tickers:
        raise RuntimeError("не удалось получить тикеры Bybit")

    candidates = []
    for sym, meta in instr.items():
        if meta.get("status") != "Trading":
            continue
        if meta.get("symbolType") in EXCLUDED_SYMBOL_TYPES:
            continue
        tk = tickers.get(sym, {})
        turnover = tk.get("turnover24h", 0)
        if turnover < min_turnover_usdt:
            continue
        candidates.append((sym, turnover))

    candidates.sort(key=lambda x: x[1], reverse=True)
    top = candidates[:top_n]

    symbols = [s for s, _ in top]
    rank_map = {s: i + 1 for i, (s, _) in enumerate(top)}
    return symbols, rank_map


# ── журнал и состояние ──────────────────────────────────────────────────────

class Journal:
    """Дописывает короткие JSONL-строки; append атомарен на уровне строки."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, kind: str, **fields: Any) -> None:
        rec = dict(fields)
        rec["kind"] = kind
        rec["ts"] = int(time.time() * 1000)
        try:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001 - журнал не должен ронять скринер
            pass


def load_state(path: Path = STATE_FILE) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:  # noqa: BLE001
            pass
    return {"last_seen": {}, "last_signal_ts": {}, "ticks": 0, "signals": 0,
            "signals_by_symbol": {}}


def save_state(state: dict, path: Path = STATE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    state["updated_ms"] = int(time.time() * 1000)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False))
    tmp.replace(path)


# ── конфиг и вселенная ──────────────────────────────────────────────────────

def load_cfg(path: Path) -> dict:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cfg = raw.get("scalp")
    if not isinstance(cfg, dict):
        raise SystemExit(f"{path}: нет секции scalp")
    return cfg


def load_universe(path: Path) -> tuple[list[str], dict[str, int]]:
    raw = json.loads(path.read_text())
    symbols = [str(s) for s in raw.get("symbols") or []]
    rank_map = {str(k): int(v) for k, v in (raw.get("rank_map") or {}).items()}
    return symbols, rank_map


# ── правила ─────────────────────────────────────────────────────────────────

def _htf_index(ser_htf: TFSeries, ts1: int) -> int | None:
    """Индекс последнего закрытого HTF-бара, известного к закрытию 1m-бара."""
    if len(ser_htf) == 0:
        return None
    known_at = ts1 + 60_000
    target = known_at - ser_htf.tf_ms
    j = int(ser_htf.ts.searchsorted(target, side="right")) - 1
    if j < 0:
        return None
    closed_at = int(ser_htf.ts[j]) + ser_htf.tf_ms
    if known_at - closed_at > ser_htf.tf_ms:   # дыра в данных — не подтверждаем
        return None
    return j


def _payload(sym: str, rank: int, ser1: TFSeries, ser5: TFSeries, i: int,
             side: int, natr: float, dmi_period: int) -> dict:
    ts_ms = int(ser1.ts[i])
    price = float(ser1.close[i])
    diag: dict[str, Any] = {
        "natr": round(natr, 4),
        "natr_period": 14,
        "engine": "uhlo1m+dmi5m",
        "uhlo_1m_length": 15,
        "dmi_period": int(dmi_period),
    }
    j = _htf_index(ser5, ts_ms)
    if j is not None:
        pdi, ndi, adx = ser5.dmi(int(dmi_period))
        try:
            p, n, a = float(pdi[j]), float(ndi[j]), float(adx[j])
            if math.isfinite(p) and math.isfinite(n) and math.isfinite(a):
                diag.update(
                    pdi=round(p, 3),
                    ndi=round(n, 3),
                    adx=round(a, 3),
                    di_spread=round(p - n, 3) if side > 0 else round(n - p, 3),
                )
        except Exception:  # noqa: BLE001
            pass
    vr = float(ser1.vol_ratio(20)[i])
    # Shadow-фильтр только пишется в журнал; вход не блокируется.
    if j is not None:
        shadow = evaluate_shadow_values(
            ser5.high[:j + 1].tolist(), ser5.low[:j + 1].tolist(),
            ser5.close[:j + 1].tolist(),
            "Buy" if side > 0 else "Sell", di_period=dmi_period)
    else:
        shadow = {
            "would_filter": None,
            "shadow_filter": {"error": "no_htf_bar"},
        }
    payload = {
        "signal_id": f"{sym}:{SOURCE}:{ts_ms}",
        "symbol": sym,
        "side": "Buy" if side > 0 else "Sell",
        "price": price,
        "ts": ts_ms,
        "rank": rank,
        "atr": round(natr, 4),
        "volume_ratio": round(vr, 3) if math.isfinite(vr) else None,
        "source": SOURCE,
        "diagnostics": diag,
    }
    payload.update(shadow)
    return payload


def candidates_new(ser1: TFSeries, ser5: TFSeries, cfg: dict, *,
                   last_seen_ms: int, last_signal_ms: int, now_ms: int,
                   cooldown_ms: int) -> list[tuple[int, int, float]]:
    """Новые кандидаты: (bar_i, side, natr) после last_seen и cooldown."""
    idx, sides_arr, atr_arr, _conf = signal_candidates(ser1, ser5, cfg)
    out: list[tuple[int, int, float]] = []
    if idx.size == 0:
        return out
    # Окно свежести действует всегда: после долгого простоя/рестарта state
    # может отставать на часы, и без cap мы бы выплюнули пачку старых баров.
    fresh_from = max(last_seen_ms, now_ms - FRESH_SEC * 1000)
    for i, side, atr in zip(idx, sides_arr, atr_arr, strict=False):
        i = int(i)
        ts = int(ser1.ts[i])
        if ts <= fresh_from:
            continue
        if cooldown_ms > 0 and ts - last_signal_ms < cooldown_ms:
            continue
        a = float(atr)
        if not math.isfinite(a) or a <= 0:
            continue
        out.append((i, int(side), a))
    return out


# ── такт ────────────────────────────────────────────────────────────────────

def tick(state: dict, symbols: list[str], rank_map: dict[str, int], cfg: dict,
         journal: Journal, *, workers: int, quiet: bool,
         signal_kind: str = "signal_sent",
         state_path: Path = STATE_FILE) -> tuple[int, int]:
    now_ms = int(time.time() * 1000)
    refetch5 = now_ms - int(state.get("last5_ms", 0)) >= REFETCH_5M_SEC * 1000

    def one(sym: str):
        try:
            b1 = fetch_bars(sym, "1", BARS_1M)
        except Exception as exc:  # noqa: BLE001
            return sym, None, None, str(exc)
        b5 = None
        if refetch5:
            try:
                b5 = fetch_bars(sym, "5", BARS_5M)
            except Exception:  # noqa: BLE001
                b5 = None
        return sym, b1, b5, None

    fetched: dict[str, tuple] = {}
    errors = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for sym, b1, b5, err in pool.map(one, symbols):
            if err or not b1:
                errors += 1
                continue
            fetched[sym] = (b1, b5)
    if refetch5:
        state["last5_ms"] = now_ms

    cooldown_ms = int(float((cfg.get("filters") or {}).get("cooldown_sec", 300)) * 1000)
    dmi_period = int(((cfg.get("confirm") or {}).get("dmi") or {}).get("period", 7))
    new_signals = 0
    for sym, (b1, b5) in fetched.items():
        prev_seen = int(state["last_seen"].get(sym, 0))
        if not b5:
            # без свежего 5m-подтверждения двигаем last_seen, чтобы не
            # выплюнуть пачку старых сигналов на следующем такте
            state["last_seen"][sym] = int(b1[-1][0])
            continue
        try:
            ser1 = TFSeries.from_df(_df(b1), BAR_MS["1m"])
            ser5 = TFSeries.from_df(_df(b5), TF_5M_MS)
        except Exception:  # noqa: BLE001
            continue
        cand = candidates_new(
            ser1, ser5, cfg,
            last_seen_ms=prev_seen,
            last_signal_ms=int(state["last_signal_ts"].get(sym, 0)),
            now_ms=now_ms, cooldown_ms=cooldown_ms,
        )
        state["last_seen"][sym] = int(ser1.ts[-1])
        for i, side, atr in cand:
            ts_ms = int(ser1.ts[i])
            # cooldown внутри пачки: candidates_new фильтрует по состоянию на
            # входе в такт, а здесь учитываем сигналы, отправленные этим же тактом
            if cooldown_ms > 0 and ts_ms - int(state["last_signal_ts"].get(sym, 0)) < cooldown_ms:
                continue
            payload = _payload(sym, int(rank_map.get(sym, 0)), ser1, ser5,
                               i, side, atr, dmi_period)
            journal.write(signal_kind, signal=payload, screener=SOURCE)
            # кулдаун ставим только после фактической записи сигнала
            state["last_signal_ts"][sym] = int(payload["ts"])
            state["signals"] = int(state.get("signals", 0)) + 1
            by_sym = state.setdefault("signals_by_symbol", {})
            by_sym[sym] = int(by_sym.get(sym, 0)) + 1
            new_signals += 1
            if not quiet:
                print(f"[{_ky(payload['ts'])}] SIGNAL {sym} {payload['side']} "
                      f"price={payload['price']:.6g} atr={payload['atr']:.3f} "
                      f"di_spread={payload['diagnostics'].get('di_spread')}",
                      flush=True)

    state["ticks"] = int(state.get("ticks", 0)) + 1
    state["last_tick_ms"] = now_ms
    state["last_fetched"] = len(fetched)
    save_state(state, state_path)
    if not quiet:
        print(f"[{_ky(now_ms)}] такт {state['ticks']}: получено {len(fetched)}/"
              f"{len(symbols)}, ошибок {errors}, сигналов {new_signals}, "
              f"всего {state.get('signals', 0)}", flush=True)
    return len(fetched), new_signals


def _df(bars: list[list]):
    import pandas as pd
    return pd.DataFrame(bars, columns=["ts", "open", "high", "low",
                                       "close", "volume"])


def _ky(ms: int) -> str:
    tz: tzinfo
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Europe/Kyiv")
    except Exception:  # noqa: BLE001
        tz = timezone.utc
    return datetime.fromtimestamp(ms / 1000, timezone.utc).astimezone(tz).strftime(
        "%Y-%m-%d %H:%M:%S")


def status(state: dict) -> dict:
    return {
        "source": SOURCE,
        "ticks": state.get("ticks", 0),
        "signals": state.get("signals", 0),
        "symbols_with_signals": len(state.get("signals_by_symbol") or {}),
        "top": sorted((state.get("signals_by_symbol") or {}).items(),
                      key=lambda kv: kv[1], reverse=True)[:10],
        "last_tick_kyiv": _ky(int(state["last_tick_ms"]))
        if state.get("last_tick_ms") else None,
        "updated_kyiv": _ky(int(state["updated_ms"])) if state.get("updated_ms") else None,
        "journal": str(DEFAULT_JOURNAL),
    }


# ── CLI ─────────────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="UHLO 1m + DMI/ADX 5m live screener")
    ap.add_argument("--once", action="store_true", help="один такт")
    ap.add_argument("--loop", action="store_true", help="демон (по умолчанию)")
    ap.add_argument("--status", action="store_true", help="сводка и выход")
    ap.add_argument("--dry-run", action="store_true",
                    help="писать signal_dry_run в отдельный журнал, бот не торгует")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--universe", default=str(DEFAULT_UNIVERSE))
    ap.add_argument("--journal", default="",
                    help="журнал событий (по умолчанию screener-events.jsonl)")
    ap.add_argument("--state", default=str(STATE_FILE),
                    help="файл состояния (для тестов — временный путь)")
    ap.add_argument("--universe-refresh-sec", type=int, default=3600,
                    help="как часто перечитывать вселенную (0 — не перечитывать)")
    # Вселенная по обороту Bybit (вместо CoinGecko rank через data/midcap_universe.json)
    ap.add_argument("--use-turnover-universe", action="store_true",
                    help="выбирать вселенную по 24h обороту Bybit вместо ранга CoinGecko")
    ap.add_argument("--top-n-turnover", type=int, default=600,
                    help="топ-N по 24h обороту для вселенной (по умолчанию 600)")
    ap.add_argument("--min-turnover-usdt", type=float, default=1000000,
                    help="минимальный 24h оборот Bybit, USDT (по умолчанию 1 000 000)")
    ap.add_argument("--limit", type=int, default=0, help="ограничить вселенную")
    ap.add_argument("--workers", type=int, default=WORKERS)
    ap.add_argument("--poll-sec", type=int, default=POLL_SEC)
    ap.add_argument("--di-spread-min", type=float, default=None)
    ap.add_argument("--adx-min", type=float, default=None)
    ap.add_argument("--natr-min", type=float, default=None)
    ap.add_argument("--natr-max", type=float, default=None)
    ap.add_argument("--vol-mult", type=float, default=None)
    ap.add_argument("--cooldown-sec", type=int, default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    state = load_state(Path(args.state))
    if args.status:
        print(json.dumps(status(state), ensure_ascii=False, indent=2))
        return 0

    cfg = load_cfg(Path(args.config))
    # CLI-переопределения — те же ключи, что в scalp.yml.
    confirm_dmi = cfg.setdefault("confirm", {}).setdefault("dmi", {})
    if args.di_spread_min is not None:
        confirm_dmi["di_spread_min"] = float(args.di_spread_min)
    if args.adx_min is not None:
        confirm_dmi["adx_min"] = float(args.adx_min)
    filters = cfg.setdefault("filters", {})
    if args.natr_min is not None:
        filters["natr_min"] = float(args.natr_min)
    if args.natr_max is not None:
        filters["natr_max"] = float(args.natr_max)
    if args.vol_mult is not None:
        filters["vol_mult"] = float(args.vol_mult)
    if args.cooldown_sec is not None:
        filters["cooldown_sec"] = int(args.cooldown_sec)

    if args.use_turnover_universe:
        try:
            symbols, rank_map = build_universe_by_turnover(args.top_n_turnover,
                                                           args.min_turnover_usdt)
            print(f"вселенная по обороту Bybit: {len(symbols)} символов "
                  f"(top {args.top_n_turnover}, min_turnover {args.min_turnover_usdt:.0f} USDT)",
                  flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"ошибка вселенной по обороту: {exc!r}, fallback к {args.universe}",
                  file=sys.stderr, flush=True)
            symbols, rank_map = load_universe(Path(args.universe))
    else:
        symbols, rank_map = load_universe(Path(args.universe))
    if args.limit:
        symbols = symbols[: args.limit]
    if not symbols:
        print("пустая вселенная", file=sys.stderr)
        return 2

    journal_path = Path(args.journal) if args.journal else (
        DEFAULT_DRY_JOURNAL if args.dry_run else DEFAULT_JOURNAL)
    journal = Journal(journal_path)
    signal_kind = "signal_dry_run" if args.dry_run else "signal_sent"

    # Первый такт процесса обязан загрузить 5m-подтверждение: иначе после
    # рестарта (last5_ms ещё «свежий» в state) символы молча пропускаются.
    state["last5_ms"] = 0

    print(f"live_screener_dmi: {len(symbols)} символов, такт {args.poll_sec}s, "
          f"сигнал UHLO(15)1m + DMI/ADX(7)5m adx>={confirm_dmi.get('adx_min')} "
          f"spread>{confirm_dmi.get('di_spread_min')}, "
          f"NATR {filters.get('natr_min')}-{filters.get('natr_max')}, "
          f"журнал {journal_path} ({signal_kind})", flush=True)

    if args.once:
        tick(state, symbols, rank_map, cfg, journal, workers=args.workers,
             quiet=args.quiet, signal_kind=signal_kind,
             state_path=Path(args.state))
        return 0

    if not args.loop:
        args.loop = True

    empty_ticks = 0
    next_universe = time.time() + max(0, args.universe_refresh_sec)
    while True:
        if args.universe_refresh_sec > 0 and time.time() >= next_universe:
            try:
                if args.use_turnover_universe:
                    fresh_syms, fresh_rank = build_universe_by_turnover(
                        args.top_n_turnover, args.min_turnover_usdt)
                else:
                    fresh_syms, fresh_rank = load_universe(Path(args.universe))
                if args.limit:
                    fresh_syms = fresh_syms[: args.limit]
                if fresh_syms:
                    symbols, rank_map = fresh_syms, fresh_rank
                    print(f"вселенная обновлена: {len(symbols)} символов", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"universe refresh: {exc!r}", file=sys.stderr, flush=True)
            next_universe = time.time() + args.universe_refresh_sec
        try:
            got, _signals = tick(state, symbols, rank_map, cfg, journal,
                                 workers=args.workers, quiet=args.quiet,
                                 signal_kind=signal_kind,
                                 state_path=Path(args.state))
            empty_ticks = 0 if got > 0 else empty_ticks + 1
        except Exception as exc:  # noqa: BLE001 - демон не должен падать
            print(f"tick error: {exc!r}", file=sys.stderr, flush=True)
            journal.write("error", error=repr(exc), screener=SOURCE)
            empty_ticks += 1
        # 10 пустых тактов подряд — выходим, runsv перезапустит
        if empty_ticks >= 10:
            print("10 тактов без данных — выход для рестарта runsv", file=sys.stderr)
            return 1
        time.sleep(args.poll_sec)


if __name__ == "__main__":
    raise SystemExit(main())
