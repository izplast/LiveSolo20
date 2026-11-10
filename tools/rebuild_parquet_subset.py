#!/usr/bin/env python3
"""Rebuild ``data/<SYM>_1m.parquet`` for an explicit symbol subset.

``build_parquet_from_cache.py`` exports *every* symbol found in the cache and
rewrites ``data/symbol_universe.txt``. When the cache holds far more symbols
than the research set, that is too invasive: a data refresh for 128 symbols
would also create/overwrite parquet for everything else.

This script does the same merge (all ``{SYM}-*-{int}.json`` pages → dedup by
ts → parquet + resampled 15m) but only for the symbols you name, and never
touches the universe file.

Usage:
    python3 tools/rebuild_parquet_subset.py --from-parquet data
    python3 tools/rebuild_parquet_subset.py --symbols AKEUSDT,BTWUSDT
    python3 tools/rebuild_parquet_subset.py --from-parquet data --dry-run
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.build_parquet_from_cache import load_symbol_1m, resample_15m  # noqa: E402

MIN_DAYS = 60.0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cache", default=str(ROOT / "data" / "cache"))
    ap.add_argument("--out", default=str(ROOT / "data"))
    ap.add_argument("--from-parquet", default="",
                    help="каталог с <SYM>_1m.parquet: взять список символов оттуда")
    ap.add_argument("--symbols", default="")
    ap.add_argument("--min-days", type=float, default=MIN_DAYS)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    cache = Path(args.cache)
    out = Path(args.out)

    syms: list[str] = []
    if args.symbols:
        syms = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    elif args.from_parquet:
        syms = sorted(p.name.split("_1m")[0]
                      for p in Path(args.from_parquet).glob("*_1m.parquet"))
    if not syms:
        print("нет символов: задай --symbols или --from-parquet", file=sys.stderr)
        return 2

    min_span_ms = args.min_days * 86_400_000
    written, short, empty = [], [], []
    for i, sym in enumerate(syms, 1):
        try:
            d1 = load_symbol_1m(sym)
        except Exception as exc:  # noqa: BLE001
            print(f"{sym}: skip ({exc})", file=sys.stderr)
            continue
        if d1 is None or d1.empty:
            empty.append(sym)
            continue
        span_ms = int(d1["ts"].max().value - d1["ts"].min().value) // 1_000_000
        if span_ms < min_span_ms:
            short.append((sym, span_ms / 86_400_000))
            continue
        span = f"{d1['ts'].min():%Y-%m-%d} → {d1['ts'].max():%Y-%m-%d}"
        if args.dry_run:
            print(f"{sym:<16} {len(d1):>7} bars {span}")
            continue
        d1.to_parquet(out / f"{sym}_1m.parquet", index=False)
        resample_15m(d1).to_parquet(out / f"{sym}_15m.parquet", index=False)
        written.append((sym, len(d1), span))
        if i % 25 == 0:
            print(f"  {i}/{len(syms)} ...", flush=True)

    if not args.dry_run:
        print(f"перезаписано {len(written)} символов в {out}")
        for sym, n, span in written[:5]:
            print(f"  {sym:<16} {n:>7} bars {span}")
    if short:
        print(f"короче {args.min_days:g}d: {len(short)} "
              f"({', '.join(s for s, _ in short[:5])}...)")
    if empty:
        print(f"нет в кэше: {len(empty)} ({', '.join(empty[:5])}...)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
