# HANDOFF — midcap-бот (Bybit demo) — 2026-12-17 11:00 Kyiv (EET) / 09:00 UTC

## 1. Цель

Живой импульсный бот на Bybit **demo** должен либо выйти в плюс, либо честно
показать, почему не может. Базовая линия: dmi5 + midcap, маркет-вход,
TP 1.2 % / ATR-стоп (`sl_atr_mult: 1.5`, clamp 1–8 %, медиана ~1.67 %),
`steps: 0`, `leverage: 4`, `entry_usdt: 20`. Критерии постфактум не меняем:
любое изменение конфига/геометрии — только через предрегистрацию.

## 2. Окружение и статус

- Репо: `/root/my-project`, ветка `main`. На 17.12 08:33 Kyiv live запущен на
  правках, которые до этого были незакоммичены; в этой сессии они проверены
  (60/60 тестов, `ruff` чисто, `mypy` 0 ошибок) и закоммичены.
- Сервисы runsv: `midcap-bot` (bot.py + executor.py), `midcap-screener`,
  `midcap-screener-dmi`. Статус: `sv status midcap-bot midcap-screener midcap-screener-dmi`.
  Рестарт — **отдельной** командой: `sv restart midcap-bot`. Дубли `bot.py`/
  `executor.py` запрещены. Перезапуск 17.12 08:33 Kyiv (последний деплой).
- Bybit demo: `config/config.yml` → `bybit.demo: true`, `testnet: false`.
  Ключи только в env: `/root/.bybit_demo_env` (chmod 600, вне репо).
- Отчёт по умолчанию: `python3 tools/last_hour_kyiv.py --hours 24`.
- Гейты: `ruff check .`; `mypy bot.py executor.py live_screener_midcap.py
  live_screener_dmi.py fade_ab.py`; тесты — `python3 tests/test_*.py`
  (pytest нет; 60 файлов, код 0 = ок).
- Время в отчётах: Europe/Kyiv (EET/EEST) + UTC.

## 3. Что сделано к 17.12 (закоммичено)

- `config/config.yml`:
  - `dca.max_entry_slippage_pct: 1.0` — не входить, если venue-цена уже хуже
    цены сигнала больше чем на 1 % (кейс EVAA 12.12: +2.53 % → −0.48 USDT);
  - `bot.paper_sources: [midcap]` — midcap только журналируется (`signal_paper`),
    ордера не выставляются; live остался только dmi5;
  - `risk_guard.max_daily_loss_per_symbol_usdt: 1.0` — блокировка новых входов
    по символу после −1 USDT за сутки (кейс EVAA: −1.62 за 7 ре-входов),
    сброс по `day_reset_utc_hour`, состояние в стейте (`symbol_daily_pnl_usdt`).
- `executor.py`: проверка проскальзывания до входа (`_entry_slippage_pct`,
  `reject_reason="entry_slippage"`), paper-ветка (`signal_paper` с
  `would_filter`/`shadow_filter`), дневной лимит по символу
  (`symbol_daily_limit_hit`, `entry_blocked`/`symbol_daily_loss_limit`),
  проброс `would_filter`/`shadow_filter` в `cycle_opened`;
  `_exchange_exit_reason` — fallback для обычной reduce-only TP-лимитки
  (Bybit отдаёт `stopOrderType=""`): распознавание `take_profit` по
  `orderLinkId` (`..._tp1`) и по цене выхода == `tp_price` в пределах тика
  (иначе писалось `unknown_exchange`, 15 раз с 08.12, последний — 15.12 10:20).
- `tools/shadow_filter.py` + `live_screener_dmi.py` / `live_screener_midcap.py`:
  shadow-фильтр растяжения/DMI **только флаг в журнал, вход не блокируется**:
  `would_filter=True` при ext от EMA20(5m) > 3.5 ATR(14) **или** DI spread(7)
  в сторону сигнала > 50; мало истории → `would_filter=None`. В `dmi` —
  REST 5m (timeout 5 c), ошибки не ломают сигнал.
- `data/untradable.json`: `PNUTUSDT` (delisting, retcode 30228).
- Тесты: `tests/test_entry_slippage.py`, `tests/test_shadow_paper.py`,
  `tests/test_unknown_exchange_tp.py`, `tests/test_risk_guard.py` (+98 строк).
  `tests/exit_fake.py` — `make_bot()` отключает новые фичи, старые тесты не тронуты.
- `tools/paper_outcomes.py` + снимок `tools/paper_outcomes_2026-12-17.json`:
  офлайн-симулятор (Bybit public 1m, TP 1.2 %, ATR-стоп, 0.055 %/сторона,
  стоп-слип 0.3 %, горизонт 240 мин; при TP и SL в одной свече побеждает стоп):
  - paper midcap (n=70): **avg +0.129 %/цикл, WR 70.0 %, PF 1.20,
    ДИ95 [−0.216, +0.475]**; `would_filter=True` n=7 (+0.141 %), `False` n=60
    (+0.178 %) — на paper фильтр разделения не дал (выборка мала);
  - отклонённые по `entry_slippage` (n=32, вход по `venue_price`):
    **avg −0.449 %, WR 53.1 %, PF 0.56, ДИ95 [−1.020, +0.122]**;
    слип 1–2 % (n=26): **−0.661 %, ДИ95 [−1.288, −0.034]**; ≥2 % (n=6):
    +0.471 % — но выборка мала. Отказ по 1 % выглядит оправданным.

## 4. Наблюдаемая статистика (на 17.12 11:00 Kyiv)

- С 08.12 00:00: **554 цикла, −13.82 USDT, −0.0250/цикл, WR 57.0 %**
  (316 TP, 212 exchange_sl, 15 unknown_exchange, 7 time_exit, 4 trailing).
  dmi5: 460 циклов, −8.08 (−0.0176, WR 58.5 %); midcap: 94 цикла, −5.74
  (−0.0611, WR 50.0 %; с 13.12 08:54 midcap в paper, live только dmi5).
- Last 24h: 62 цикла (все dmi5), −1.54, −0.0249/цикл, WR 58.1 %.
- Shadow-фильтр (включён 13.12 09:19): по 206 `cycle_opened` с `would_filter`
  (все dmi5, live), сопоставлено с закрытием: `wf=True` 63 цикла avg −0.0444
  (WR 58.7 %), `wf=False` 143 цикла avg −0.0018 (WR 62.9 %) — направление
  обнадёживает, но выборка мала (63); `signal_paper` 70 сигналов, `wf=True` 7.
- `unknown_exchange`: последний 15.12 10:20; после фикса (17.12 08:33) — **0**
  за ~2.5 ч наблюдения. Тест `tests/test_unknown_exchange_tp.py` покрывает.
- DNS-обрывы (`api_error`, NameResolutionError `api-demo.bybit.com`): всего
  2677 за историю; пики 07.12 — 693, 06.11 — 356, 08.12 — 291; последние дни
  умеренно (12.12 — 2, 13.12 — 4, 14.12 — 27, 15.12 — 22, 16.12 — 29,
  17.12 — 2 + 17 за последние 24 ч). Это локальный DNS, не троттлинг demo;
  `reconcile` в такие моменты слеп, позиции на бирже при этом 0.
- Поток сигналов: `signal_sent` 08.12–16.12 — 90–176/сутки, 17.12 к 11:00 — 30.
  Скринер пишет `Timeline: 0 сигналов, всего NATR 1–4` — крайне мало монет
  проходит NATR-фильтр (низковолатильный режим, не поломка).
- `signal_rejected` за 24 ч: risk_pause 8, entry_slippage 3, signal_stale 1,
  symbol_daily_loss_limit 1; `signal_paper` 14.

## 5. Решения (актуальны)

- `dca.steps: 0` — навсегда, лестницу не возвращать.
- Лимитный вход отвергнут по предрегистрированному критерию (+0.023 п.п. < +0.10),
  `entry_maker_enabled: false`; код/тест оставлены, без нового основания не включать.
- `fade_ab`, `moon-shadow`, probe-скрипты (задержка/горизонт/погоня/DCA-
  контрфактуал) эффекта не дали — не повторять.
- Геометрия: безубыточный WR 63.3 % (модель) / 65.8 % (эмпирика); пары TP/SL
  с BE ≤ 60 % на истории убыточны. Менять — только с предрегистрацией и «да».

## 6. Открытые вопросы / следующий шаг

1. **Paper midcap**: накопить больше `signal_paper` (сейчас 70; avg +0.129 %/цикл,
   ДИ включает 0). Решение о возврате midcap в live — по предрегистрированному
   критерию (n, ДИ, издержки); сейчас оснований мало. Симулятор:
   `python3 tools/paper_outcomes.py --what paper`.
2. **Shadow-фильтр**: `wf=True` в live dmi5 — 63 закрытых цикла, avg −0.0444
   против −0.0018; нужна большая выборка, прежде чем делать блокирующим.
3. **Анти-слиппедж 1 %**: контрфактуал 32 отказов: avg −0.449 %, PF 0.56
   (1–2 %: −0.661 %, ДИ [−1.288, −0.034]) → фильтр скорее полезен; следить
   за `entry_slippage` в `signal_rejected`, при накоплении ≥50 пересчитать.
4. **`unknown_exchange`**: после фикса 17.12 08:33 — 0; наблюдать неделю на
   новых TP-закрытиях (именно через TP-лимитку). При появлении — кейс в тест.
5. **DNS-обрывы**: локальный DNS Termux/Android (NameResolutionError);
   следить за частотой, не лечить риск-правилами. Низкий поток NATR —
   рыночный режим; мониторить `NATR`-count в логе скринера.
6. Termux:Boot / «Батарея → Без ограничений» — за пользователем.

## 7. Suggested skills

- `bot-live-ops` — статус runsv, рестарт, дубли, heartbeat, открытые циклы, env.
- `bot-log-analysis` — отчёты по сделкам/источникам/окнам Kyiv, аномалии.
- `bot-experiments` — предрегистрация, train/test, ДИ, издержки, selection bias.
- `bot-testing` — тесты без pytest, `PaperClient`, replay, fault injection.
