---
name: bot-log-analysis
description: Разбор журналов midcap-бота: циклы сделок, WR, PnL, источники dmi5/midcap, окна Kyiv. Use when нужен отчёт по сделкам за час или день, статистика, поиск аномалий, причин убытка или расхождений с биржей.
---

# Разбор журналов

Оперируй закрытыми циклами и говори, что именно посчитано: сигнал, вход, закрытый цикл или открытая позиция — это разные знаменатели.

## Источники

- `logs/bot-events.jsonl` — сделки и состояние бота. Поле типа — `kind`, не `event`.
  - цикл: `cycle_opened`, `order_filled` (роли `entry` / `close` / `close_maker`), `cycle_closed`
  - сопровождение: `stop_armed`, `trail_activated`, `stop_tightened_after_dca`, `risk_pause_started/ended`
  - исключения: `orphan_closed`, `pnl_missing`, `pnl_pending`, `cycle_corrected`, `cycle_recovered`, `cycle_synced`, `reconcile`
  - отказы: `signal_rejected` с `reason` (`limit`, `stale`, `exchange_limits`, `cooldown`) и `source`
- `logs/screener-events.jsonl` — `signal_sent`, `reject`, `universe_reject`, `rejected_snapshot`, `reseed`.
- `logs/bot.log` — heartbeat и текстовый контекст.
- `live_100_700_timeline.csv` — пульс скринера.

Схема менялась между версиями. Перед расчётом посмотри 2–3 реальные строки нужного `kind` и бери поля оттуда, а не по памяти.

## Сборка цикла

1. `cycle_opened`: `cycle_id`, `symbol`, `open_ts`.
2. `order_filled` role=`entry`: `avg_fill_price`, `ts_confirmed`; количество может быть только в закрытии.
3. `order_filled` role=`close`/`close_maker`: `avg_fill_price`, `qty_closed`, `fee`, `mode`.
4. `cycle_closed`: `exit_reason`, `pnl`, `close_ts`, `duration_ms`.

Notional бери из `qty_closed * avg_fill_price` закрытия; если количества нет — из `cycle_opened`/конфига и пометь допущение. `pnl` — в USDT, не в процентах.

## Ловушки

- `pnl` есть только у `cycle_closed`; у `pnl_missing`/`pnl_pending` его нет — исключай и указывай долю.
- `fee` логируется на закрытии и покрывает обе ноги; на входе `fee` нет. Не удваивай.
- `orphan_closed` — закрытие без открытия; не смешивай с нормальными циклами.
- `cycle_corrected`/`recovered`/`synced` — правки задним числом: бери последнюю версию, не суммируй все записи.
- Источник — второй сегмент `signal_id`: `dmi5` или `1` (midcap). Не выводи источник из символа.
- `steps: 0` — рабочий cutoff с 2026-11-26 07:37 Europe/Kyiv; более ранние циклы в статистику не включай.
- Время: `ZoneInfo("Europe/Kyiv")`, не фиксированный UTC+3. В отчёте обе метки: Kyiv (EEST/EET) и UTC.
- `exit_reason` — `take_profit`, `trailing`, `hard_sl`, `exchange_sl`, `unknown_exchange`, `external_close`, `time_exit`, `manual`; не своди всё к «стоп/тейк».

## Отчёт

Считай: окно, n закрытых циклов, сумму и средний PnL на цикл (USDT и % notional), WR, медиану удержания, распределение `exit_reason`, долю `pnl_missing`. Для среднего — 95 % ДИ (bootstrap по циклам). Открытые циклы и отказы сигналов — отдельными строками, не внутри PnL.

Готовые инструменты: `python3 tools/last_hour_kyiv.py --hours 1` для часа, `python3 tools/geometry_report.py` для геометрии и MFE/MAE. Повторяющийся ad-hoc разбор оформляй скриптом в `tools/`, одноразовый — в `/tmp/opencode`.

**Готово, когда** каждое число воспроизводится командой или скриптом, указаны окно, cutoff, n и источники, а `orphan`/`missing`/`corrected` перечислены отдельно.
