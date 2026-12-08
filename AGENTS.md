# AGENTS.md — постоянные правила проекта

## Часовой пояс и время (дефолт, не спрашивать)
- Всегда использовать **Europe/Kyiv (киевское время, UTC+2/+3)**.
- Никогда не спрашивать у пользователя дату/время сессии — брать системное время и конвертировать в Kyiv.
- В отчётах всегда указывать обе метки: `Kyiv (EEST/EET)` + `UTC`.
- Команда для текущего времени: `TZ=Europe/Kyiv date '+%Y-%m-%d %H:%M:%S %Z'`.

## Отчёт «что по сделкам за 1 час» (дефолт, не спрашивать период)
- По умолчанию период = **последние 60 минут от текущего киевского времени**.
- Не спрашивать даты сессии — просто запускать:
  `python3 tools/last_hour_kyiv.py [--hours 1]`
- Скрипт сам читает:
  - `logs/screener-events.jsonl` (сигналы),
  - `logs/bot-events.jsonl` (сделки),
  - `logs/bot.log` (heartbeat),
  - `live_100_700_timeline.csv` (пульс скринера).
- Если процессов нет (`pgrep -f live_screener|bot.py|executor` пусто) и логи старше 5 мин —
  прямо сказать, что боты стоят с `HH:MM Kyiv`, и предложить
  `SVDIR=/data/data/com.termux/files/usr/var/service sv restart midcap-bot` /
  `... sv restart midcap-screener`.

## Live-процессы: runsv (Termux)
- `bot.py`, `executor.py` и `live_screener_midcap.py` управляются через **runsv**,
  не вручную.
- Сервисы: `midcap-bot` (бот + исполнитель) и `midcap-screener`.
- `sv` теперь работает **без префикса**: обёртка `/usr/local/bin/sv` подставляет
  `SVDIR`/`LOGDIR`, плюс значения прописаны в `~/.bashrc` и `/etc/profile.d/midcap-sv.sh`.
  Старая форма с префиксом тоже валидна —
  `SVDIR=/data/data/com.termux/files/usr/var/service sv status midcap-bot midcap-screener`.
- Статус: `... sv status midcap-bot midcap-screener`.
- Рестарт: `... sv restart midcap-bot` / `... sv restart midcap-screener`.
- Рестарт вызывать **отдельной командой** (не в одной строке с `sleep`/проверками):
  runsv убивает процессную группу, и хвост команды может умереть от SIGTERM.
- Автозапуск после перезагрузки устройства: `~/.termux/boot/00-start-services.sh`
  (его выполняет Termux:Boot) — берёт wake-lock, ждёт proot-контейнер, поднимает
  runsvdir, если его нет, и пишет статус сервисов в `~/.termux/boot/boot.log`.
  Старые `start-linux.sh` / `start_bot.sh` убраны в `~/.termux/boot-disabled/`
  (первый открывал мёртвый интерактивный proot, второй — устаревший dry-run скринер).
- Где живые логи:
  - бот/исполнитель → `logs/bot.log` (heartbeat каждую минуту);
  - скринер → svlogd: `/data/data/com.termux/files/usr/var/service/midcap-screener/log/main/current`
    (`logs/screener.log` — мёртвый, последняя запись 23 августа);
  - сигналы → `logs/screener-events.jsonl`, сделки → `logs/bot-events.jsonl`.

## Тесты
- `pytest` в системе не установлен: тесты — самодостаточные скрипты,
  запуск `python3 tests/test_<name>.py` (код 0 = ок, иначе `FAILED: N`).
- Импорт `executor` не должен дёргать файловое логирование: `_setup_logging()`
  вызывается только из `__main__`, чтобы прогон тестов не дописывал `logs/bot.log`.

## Bybit-контур: DEMO (не testnet, не mainnet)
- `config/config.yml`: `bybit.demo: true`, `bybit.testnet: false`.
- Ключи демо — **только через env, не в файл**: `/root/.bybit_demo_env` (chmod 600, вне репо).
- Сервис `midcap-bot` должен получать окружение из `/root/.bybit_demo_env`, иначе
  исполнитель падает с `требует API-ключи`.
- Не плодить дубли: один `bot.py --live` → один `executor.py --live` (дубли = двойные ордера
  на одном демо-счёте). Проверка: `pgrep -a python3`.

## Проектные skills
- `bot-live-ops` — статус runsv, рестарт, дубли, heartbeat, открытые циклы, env.
- `bot-log-analysis` — циклы, WR, PnL, источники, окна Kyiv, аномалии журналов.
- `bot-experiments` — предрегистрация, train/test, ДИ, издержки, selection bias.
- `bot-testing` — тесты без pytest, `PaperClient`, replay, fault injection.

