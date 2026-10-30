"""Фильтр неторгуемых инструментов: не-крипто в пуле + denylist делистинга.

Что проверяем:
  1. tools/tradability.py — запись/чтение/TTL/битый файл;
  2. executor.denylist_if_untradable — учится только на retCode 30228/110126;
  3. скринер убирает такой символ из пула (и перестаёт его оценивать);
  4. build_midcap_universe не пускает в пул symbolType stock/ETF/commodity/forex.

Живой случай: INTWUSDT (symbolType=ETF, требуется соглашение — 110126) и
PTBUSDT (делистинг — 30228, при этом status=Trading в метаданных).

Запуск:  python3 tests/test_tradability_filter.py   (код 0 = ок)
"""
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FAILS = []
TMP_DIR = ROOT / "tests" / "_tmp_tradability"
TMP_DIR.mkdir(exist_ok=True)
DENY = TMP_DIR / "untradable.json"


def check(name, cond, got=None):
    if cond:
        print(f"ok   {name}")
    else:
        print(f"FAIL {name} got={got}")
        FAILS.append(name)


def reset_deny():
    if DENY.exists():
        DENY.unlink()


# ── 1. модуль denylist ───────────────────────────────────────────────────────
import tools.tradability as T  # noqa: E402

reset_deny()
check("empty: not blocked", T.is_blocked("PTBUSDT", path=DENY) is None)
T.add("PTBUSDT", "delisting", retcode="30228", path=DENY)
check("after add: blocked", T.is_blocked("PTBUSDT", path=DENY) == "delisting")
check("other symbol unaffected", T.is_blocked("BTCUSDT", path=DENY) is None)
raw = json.loads(DENY.read_text())
check("file stores retcode", raw["PTBUSDT"]["retcode"] == "30228", raw)

# TTL: запись старше 7 дней не считается активной
T.add("OLDUSDT", "delisting", retcode="30228", path=DENY,
      now=time.time() - T.DENY_TTL_SEC - 10)
check("expired entry ignored", T.is_blocked("OLDUSDT", path=DENY) is None)

DENY.write_text("{not json", encoding="utf-8")
check("corrupt file tolerated", T.is_blocked("PTBUSDT", path=DENY) is None)
reset_deny()

# ── 2. executor учится на отказе биржи ───────────────────────────────────────
import executor as E  # noqa: E402

orig_path = T.DENY_PATH
T.DENY_PATH = DENY
try:
    reset_deny()
    r1 = E.denylist_if_untradable(
        "PTBUSDT", "Bybit retCode 30228: No new positions during delisting.")
    check("30228 -> delisting", r1 == "delisting", r1)
    check("30228 written", T.is_blocked("PTBUSDT") == "delisting")

    r2 = E.denylist_if_untradable(
        "INTWUSDT", "Bybit retCode 110126: You must sign the required agreement "
                    "before trading this contract.")
    check("110126 -> agreement_required", r2 == "agreement_required", r2)
    check("110126 written", T.is_blocked("INTWUSDT") == "agreement_required")

    r3 = E.denylist_if_untradable("BTCUSDT", "Bybit retCode 170131: insufficient balance")
    check("other retCodes ignored", r3 is None and T.is_blocked("BTCUSDT") is None, r3)
    r4 = E.denylist_if_untradable("ETHUSDT", "Read timed out")
    check("network error ignored", r4 is None and T.is_blocked("ETHUSDT") is None, r4)
    r5 = E.denylist_if_untradable(
        "SOLUSDT", "Bybit retCode 0: OrderLinkedID 30228 qty=30228.110126")
    check("digits outside retCode ignored",
          r5 is None and T.is_blocked("SOLUSDT") is None, r5)

    # ── 3. скринер убирает символ из пула ────────────────────────────────────
    import live_screener_midcap as M

    s = M.MidcapScreener(concurrency=1, duration_sec=1, interval_sec=1,
                         csv_path=str(TMP_DIR / "s.csv"),
                         timeline_path=str(TMP_DIR / "t.csv"))
    s.symbols = ["PTBUSDT", "BTCUSDT", "ETHUSDT"]
    s.rank_map = {"PTBUSDT": 600, "BTCUSDT": 1, "ETHUSDT": 2}
    s.klines_cache = {sym: [1, 2, 3] for sym in s.symbols}
    s.klines_cache_15m = {sym: [1, 2] for sym in s.symbols}

    dropped = s._refresh_denylist()
    check("screener drops denylisted symbol", dropped == 1, dropped)
    check("pool keeps tradable symbols", s.symbols == ["BTCUSDT", "ETHUSDT"], s.symbols)
    check("dropped symbol cache removed", "PTBUSDT" not in s.klines_cache)
    check("blocked symbol rejected as untradable",
          s._evaluate_symbol("INTWUSDT")[3] == "untradable",
          s._evaluate_symbol("INTWUSDT")[3])
finally:
    T.DENY_PATH = orig_path
    reset_deny()

# ── 4. в пул не попадают не-крипто инструменты ───────────────────────────────
import live_screener_midcap as M  # noqa: E402

coins = [
    {"id": "bitcoin", "symbol": "btc", "market_cap_rank": 100},
    {"id": "ethereum", "symbol": "eth", "market_cap_rank": 200},
    {"id": "sp500-token", "symbol": "spy", "market_cap_rank": 300},
]
instruments = {
    "BTCUSDT": {"status": "Trading", "symbolType": ""},
    "ETHUSDT": {"status": "Trading", "symbolType": "innovation"},
    "SPYUSDT": {"status": "Trading", "symbolType": "ETF"},
    "TSLAUSDT": {"status": "Trading", "symbolType": "stock"},
    "OILUSDT": {"status": "Trading", "symbolType": "commodity"},
    "EURUSDT": {"status": "Trading", "symbolType": "forex"},
    "DEADUSDT": {"status": "Delivering", "symbolType": ""},
}
orig_cg, orig_instr = M.fetch_coingecko_ranked, M.fetch_bybit_instruments
M.fetch_coingecko_ranked = lambda limit=700: coins
M.fetch_bybit_instruments = lambda base=None: instruments
try:
    symbols, rank_map, _ = M.build_midcap_universe(rank_start=1, rank_end=700,
                                                  save_cache=None)
finally:
    M.fetch_coingecko_ranked, M.fetch_bybit_instruments = orig_cg, orig_instr

check("universe drops ETF/stock/commodity/forex",
      all(instruments[s]["symbolType"] not in M.EXCLUDED_SYMBOL_TYPES for s in symbols),
      symbols)
check("universe drops non-Trading status", "DEADUSDT" not in symbols, symbols)
check("universe keeps crypto perps", {"BTCUSDT", "ETHUSDT"} <= set(symbols), symbols)
check("EXCLUDED_SYMBOL_TYPES covers the four types",
      M.EXCLUDED_SYMBOL_TYPES == {"stock", "ETF", "commodity", "forex"},
      M.EXCLUDED_SYMBOL_TYPES)

print()
if FAILS:
    print(f"FAILED: {len(FAILS)} -> {FAILS}")
    raise SystemExit(1)
print("all tradability checks passed")
