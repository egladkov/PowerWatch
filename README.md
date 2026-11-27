# Бот «Электричество: мониторинг» (Telegram и MAX)

Асинхронный бот для **Telegram** и мессенджера **MAX**, который отслеживает наличие электричества в домашней сети по TCP-доступности IP-камеры и отправляет уведомления при отключении и восстановлении питания.

Приложение поддерживает три режима работы (определяются автоматически по заданным токенам):
- **только Telegram** (задан `TELEGRAM_BOT_TOKEN`);
- **только MAX** (задан `MAX_BOT_TOKEN`);
- **одновременно Telegram и MAX** в одном процессе (заданы оба токена).

## Возможности

- **TCP-мониторинг порта камеры** через `asyncio.open_connection` с настраиваемым таймаутом, интервалом проверки и порогом срабатывания тревоги (`FAIL_THRESHOLD`).
- **Защита от ложных срабатываний и спама:** уведомление об отключении отправляется только после серии из `FAIL_THRESHOLD` неудачных попыток подряд, а при стабильной работе лишние сообщения не приходят.
- **Независимые списки подписчиков для Telegram и MAX:** у каждой платформы свой список чатов в `state.json`, а состояние питания и история отключений общие.
- **Учёт часового пояса (`TIMEZONE`):** все даты и время в уведомлениях форматируются в заданном часовом поясе (по умолчанию `Europe/Moscow`).
- **Доступ по ссылке и работа в группах:** любой пользователь или групповой чат, запустивший бота (`/start` или добавление в чат), подписывается на уведомления и может запрашивать `/status`; команда `/stop` (или блокировка/удаление бота) отключает уведомления.
- **Атомарное хранение истории (`state.json`):** текущее состояние, временные метки отключений/восстановлений и списки подписчиков сохраняются через временный файл и `os.replace`. Поддерживается обратная совместимость со старым форматом (`subscribers` автоматически переносится в `max_subscribers`).
- **HTTP Health Check (`GET /health`):** встроенный локальный сервер `aiohttp`, возвращающий `200 OK` для проверки состояния контейнера в Docker (`HEALTHCHECK`).

## Структура проекта

```text
PowerWatch/
├── bot.py              # Основной код (мониторинг TCP + Telegram/MAX Long Polling + HTTP /health)
├── requirements.txt    # Зависимости (maxapi, aiohttp, tzdata)
├── Dockerfile          # Образ Docker (Python 3.12-slim + HEALTHCHECK)
├── docker-compose.yml  # Конфигурация Docker Compose с persistent volume для state.json
├── .dockerignore
├── .env.example        # Пример переменных окружения
├── .gitignore
├── tests/
│   └── test_bot.py     # Автотесты
└── README.md
```

## Команды бота

- `/start` — подписаться на уведомления и показать справку;
- `/status` — запросить текущее состояние (`✅ Норма` / `⚠️ Тревога`), длительность текущего периода и время предыдущего отключения;
- `/stop` — отписаться от уведомлений.

## Настройка токенов ботов

### 1. Telegram (через `@BotFather`)

1. Откройте в Telegram официального бота [@BotFather](https://t.me/BotFather).
2. Отправьте команду `/newbot`, задайте отображаемое имя и уникальный `@username` (должен оканчиваться на `bot`).
3. Скопируйте выданный токен и укажите его в `TELEGRAM_BOT_TOKEN`.
4. *(Опционально)* Если хотите получать сообщение `«Бот запущен»` при рестарте контейнера/сервера и быть подписанным автоматически:
   - узнайте свой числовой Telegram ID (например, через `@userinfobot` или запустив бота и отправив ему `/start` — ваш `chat_id` появится в логах);
   - укажите его в `TELEGRAM_OWNER_CHAT_ID`.
   - Для группового чата Telegram ID начинается с `-` (например, `-1001234567890`).

### 2. MAX (опционально)

1. Когда создание ботов в MAX станет доступно, получите токен бота в платформе MAX и укажите его в `MAX_BOT_TOKEN`.
2. *(Опционально)* Укажите ID вашего чата в `MAX_OWNER_CHAT_ID`.
3. Если оставить `MAX_BOT_TOKEN` пустым, приложение запустится только с Telegram-ботом; если добавить `MAX_BOT_TOKEN` позже и перезапустить приложение, заработают оба бота одновременно.

## Переменные окружения

| Переменная | Обязательность | По умолчанию | Назначение |
|---|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Да* | — | Токен Telegram-бота от `@BotFather` (*обязателен хотя бы один из двух токенов) |
| `MAX_BOT_TOKEN` | Да* | — | Токен бота из MAX (*обязателен хотя бы один из двух токенов) |
| `CAMERA_HOST` | Да | — | Внешний IP-адрес или DDNS-имя домашней сети |
| `CAMERA_PORT` | Да | — | Внешний проброшенный TCP-порт камеры (`1..65535`) |
| `TELEGRAM_OWNER_CHAT_ID` | Нет | — | ID чата владельца в Telegram для уведомления `«Бот запущен»` и автоподписки |
| `MAX_OWNER_CHAT_ID` | Нет | — | ID чата владельца в MAX для уведомления `«Бот запущен»` и автоподписки |
| `OWNER_CHAT_ID` | Нет | — | Устаревший алиас: используется как `MAX_OWNER_CHAT_ID`, либо как `TELEGRAM_OWNER_CHAT_ID`, если задан только `TELEGRAM_BOT_TOKEN` |
| `CHECK_INTERVAL` | Нет | `45` | Интервал проверки доступности в секундах |
| `CHECK_TIMEOUT` | Нет | `7` | Таймаут TCP-соединения в секундах |
| `FAIL_THRESHOLD` | Нет | `2` | Количество неудачных попыток подряд для перехода в «Тревогу» |
| `TIMEZONE` | Нет | `Europe/Moscow` | Часовой пояс IANA для отображения времени |
| `HEALTH_HOST` | Нет | `127.0.0.1` | Адрес привязки локального HTTP-сервера `/health` |
| `HEALTH_PORT` | Нет | `8080` | Порт HTTP-сервера для эндпоинта `/health` |
| `STATE_FILE` | Нет | `state.json` | Путь к JSON-файлу состояния |

## Локальный запуск и тесты

```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# Linux/macOS:
# source .venv/bin/activate

pip install -r requirements.txt
```

Запуск тестов (после установки `pytest` и `pytest-asyncio`):

```bash
pytest -v
```

Локальный запуск бота:

1. Задайте переменные окружения (минимум `TELEGRAM_BOT_TOKEN` и/или `MAX_BOT_TOKEN`, а также `CAMERA_HOST` и `CAMERA_PORT`):

```powershell
# Пример для Windows PowerShell (только Telegram):
$env:TELEGRAM_BOT_TOKEN="123456789:AAH..."
$env:CAMERA_HOST="myhome.ddns.net"
$env:CAMERA_PORT="60002"
python bot.py
```

```bash
# Пример для Linux/macOS (из файла .env):
set -a; source .env; set +a
python bot.py
```

## Запуск на VPS с Docker (Docker Compose)

1. Подключитесь к VPS по SSH и клонируйте репозиторий:

```bash
git clone https://github.com/egladkov/PowerWatch.git
cd PowerWatch
```

2. Создайте `.env` из примера и заполните `TELEGRAM_BOT_TOKEN` и/или `MAX_BOT_TOKEN`, `CAMERA_HOST`, `CAMERA_PORT` (и при необходимости `TELEGRAM_OWNER_CHAT_ID`, `MAX_OWNER_CHAT_ID`, `TIMEZONE` и др.):

```bash
cp .env.example .env
nano .env
```

3. Запустите контейнер (история и подписчики сохраняются в Docker-томе `powerwatch_data`):

```bash
docker compose up -d --build
```

4. Проверьте статус и логи:

```bash
docker compose ps
docker compose logs -f powerwatch
```

Обновление после изменений в репозитории:

```bash
git pull && docker compose up -d --build
```

## Запуск на VPS без Docker (systemd)

Если вы запускаете бота напрямую на Linux VPS без Docker:

1. Клонируйте репозиторий, создайте виртуальное окружение и файл `.env`:

```bash
git clone https://github.com/egladkov/PowerWatch.git /opt/powerwatch
cd /opt/powerwatch
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
nano .env
```

2. Создайте unit-файл `/etc/systemd/system/powerwatch.service`:

```ini
[Unit]
Description=PowerWatch Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/powerwatch
EnvironmentFile=/opt/powerwatch/.env
ExecStart=/opt/powerwatch/.venv/bin/python /opt/powerwatch/bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

3. Включите и запустите сервис:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now powerwatch
sudo journalctl -u powerwatch -f
```

---

## Сетевая часть: безопасный проброс порта камеры

### Предупреждение по безопасности

Прямой проброс стандартного порта **RTSP (`TCP/554`)** в интернет нежелателен: открытый `TCP/554` регулярно сканируется ботами, а для ряда камер известны уязвимости или риск подбора заводских учётных данных.

Для работы мониторинга **не требуется** пробрасывать именно `554` или оставлять поток незашифрованным: боту важно лишь, чтобы TCP-соединение с выбранным внешним портом устанавливалось при наличии питания и переставало устанавливаться при отключении камеры.

### Рекомендуемая схема настройки роутера

1. **Зафиксируйте локальный IP камеры** в настройках роутера (DHCP reservation) или задайте статический IP на самой камере.
2. **Смените заводские пароли** на камере и на роутере.
3. **Измените внутренний порт на камере** (если позволяет прошивка): например, перенесите RTSP с `554` на нестандартный порт (`1554` / `8554`) или используйте **HTTPS** веб-интерфейса (`443` / `8443`) либо **RTSPS**.
4. **Настройте Port Forwarding (Virtual Server)** на роутере:
   - Внешний порт: нестандартный (например, `60002`);
   - Внутренний IP: зарезервированный IP камеры;
   - Внутренний порт: изменённый порт камеры;
   - Протокол: **TCP**.
5. **Проверьте наличие «белого» (публичного) WAN IP** у провайдера: за CGNAT («серый» IP) проброс портов работать не будет.
6. **Отключите UPnP** на роутере.

Если проброс порта камеры нежелателен, альтернативой может быть мониторинг внешнего порта веб-интерфейса самого роутера (если он безопасно доступен) или подключение через VPN-туннель (например, WireGuard) до домашней сети.
