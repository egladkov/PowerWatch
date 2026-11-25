from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiohttp import web
from maxapi import Bot, Dispatcher
from maxapi.filters.command import Command, CommandStart
from maxapi.types import (
    BotAdded,
    BotCommand,
    BotRemoved,
    BotStarted,
    BotStopped,
    DialogRemoved,
    MessageCreated,
)

logger = logging.getLogger("power_watch")

StateLiteral = Literal["ok", "alarm"]
ProbeFn = Callable[[str, int, float], Awaitable[tuple[bool, str | None]]]
NotifyFn = Callable[[list[int], str], Awaitable[None]]
ClockFn = Callable[[], datetime]

NO_PREVIOUS_ALARM_TEXT = "ранее отключений не зафиксировано"

WELCOME_TEXT = (
    "👋 Привет! Я бот мониторинга наличия электричества.\n\n"
    "Я периодически проверяю сетевую доступность домашней IP-камеры "
    "и отправляю уведомления при пропадании и восстановлении питания.\n\n"
    "Доступные команды:\n"
    "/start — подписаться на уведомления и показать справку\n"
    "/status — узнать текущее состояние и статистику\n"
    "/stop — отписаться от уведомлений"
)


def _parse_int_env(name: str, default: int | None = None, *, required: bool = False) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        if required:
            raise ValueError(f"Не задана обязательная переменная окружения {name}")
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Переменная {name} должна быть целым числом, получено: {raw!r}") from exc


def _parse_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"Переменная {name} должна быть числом, получено: {raw!r}") from exc


@dataclass(frozen=True, slots=True)
class Config:
    max_bot_token: str
    camera_host: str
    camera_port: int
    owner_chat_id: int | None = None
    check_interval: float = 45.0
    check_timeout: float = 7.0
    fail_threshold: int = 2
    timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo("Europe/Moscow"))
    health_port: int = 8080
    state_file: Path = Path("state.json")

    @classmethod
    def from_env(cls) -> Config:
        token = os.environ.get("MAX_BOT_TOKEN", "").strip()
        if not token:
            raise ValueError("Не задана обязательная переменная окружения MAX_BOT_TOKEN")

        camera_host = os.environ.get("CAMERA_HOST", "").strip()
        if not camera_host:
            raise ValueError("Не задана обязательная переменная окружения CAMERA_HOST")

        camera_port = _parse_int_env("CAMERA_PORT", required=True)
        assert camera_port is not None
        if not 1 <= camera_port <= 65535:
            raise ValueError(f"CAMERA_PORT должен быть в диапазоне 1..65535, получено: {camera_port}")

        owner_chat_id = _parse_int_env("OWNER_CHAT_ID", default=None, required=False)

        check_interval = _parse_float_env("CHECK_INTERVAL", 45.0)
        if check_interval <= 0:
            raise ValueError(f"CHECK_INTERVAL должен быть > 0, получено: {check_interval}")

        check_timeout = _parse_float_env("CHECK_TIMEOUT", 7.0)
        if check_timeout <= 0:
            raise ValueError(f"CHECK_TIMEOUT должен быть > 0, получено: {check_timeout}")

        fail_threshold = _parse_int_env("FAIL_THRESHOLD", default=2, required=False)
        assert fail_threshold is not None
        if fail_threshold < 1:
            raise ValueError(f"FAIL_THRESHOLD должен быть >= 1, получено: {fail_threshold}")

        tz_name = os.environ.get("TIMEZONE", "Europe/Moscow").strip() or "Europe/Moscow"
        try:
            tz = ZoneInfo(tz_name)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Неизвестный часовой пояс TIMEZONE: {tz_name!r}") from exc

        port_raw = os.environ.get("PORT", "").strip() or os.environ.get("HEALTH_PORT", "").strip()
        if port_raw:
            try:
                health_port = int(port_raw)
            except ValueError as exc:
                raise ValueError(f"PORT должен быть целым числом, получено: {port_raw!r}") from exc
        else:
            health_port = 8080

        if not 1 <= health_port <= 65535:
            raise ValueError(f"PORT должен быть в диапазоне 1..65535, получено: {health_port}")

        state_file_raw = os.environ.get("STATE_FILE", "state.json").strip() or "state.json"

        return cls(
            max_bot_token=token,
            camera_host=camera_host,
            camera_port=camera_port,
            owner_chat_id=owner_chat_id,
            check_interval=check_interval,
            check_timeout=check_timeout,
            fail_threshold=fail_threshold,
            timezone=tz,
            health_port=health_port,
            state_file=Path(state_file_raw),
        )


def _parse_iso_datetime(value: Any, field_name: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Поле {field_name} должно быть строкой ISO 8601 или null")
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _format_iso_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


@dataclass(slots=True)
class BotState:
    current_state: StateLiteral = "ok"
    last_alarm_time: datetime | None = None
    last_restore_time: datetime | None = None
    previous_alarm_time: datetime | None = None
    subscribers: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_state": self.current_state,
            "last_alarm_time": _format_iso_datetime(self.last_alarm_time),
            "last_restore_time": _format_iso_datetime(self.last_restore_time),
            "previous_alarm_time": _format_iso_datetime(self.previous_alarm_time),
            "subscribers": list(self.subscribers),
        }

    @classmethod
    def from_dict(cls, data: Any) -> BotState:
        if not isinstance(data, dict):
            raise ValueError("Корневой элемент state.json должен быть JSON-объектом")

        current_state = data.get("current_state", "ok")
        if current_state not in ("ok", "alarm"):
            raise ValueError(f"Недопустимое значение current_state: {current_state!r}")

        raw_subscribers = data.get("subscribers", [])
        if not isinstance(raw_subscribers, list):
            raise ValueError("Поле subscribers должно быть списком")

        subscribers: list[int] = []
        seen: set[int] = set()
        for item in raw_subscribers:
            if isinstance(item, bool) or not isinstance(item, int):
                raise ValueError(f"Некорректный ID подписчика в subscribers: {item!r}")
            if item not in seen:
                seen.add(item)
                subscribers.append(item)

        return cls(
            current_state=current_state,
            last_alarm_time=_parse_iso_datetime(data.get("last_alarm_time"), "last_alarm_time"),
            last_restore_time=_parse_iso_datetime(data.get("last_restore_time"), "last_restore_time"),
            previous_alarm_time=_parse_iso_datetime(
                data.get("previous_alarm_time"), "previous_alarm_time"
            ),
            subscribers=subscribers,
        )

    def copy(self) -> BotState:
        return BotState(
            current_state=self.current_state,
            last_alarm_time=self.last_alarm_time,
            last_restore_time=self.last_restore_time,
            previous_alarm_time=self.previous_alarm_time,
            subscribers=list(self.subscribers),
        )


class StateStore:
    """Атомарное хранение состояния мониторинга в JSON-файле."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> BotState:
        if not self.path.exists():
            logger.info("Файл состояния %s не найден, инициализировано состояние «Норма»", self.path)
            return BotState()

        try:
            raw_text = self.path.read_text(encoding="utf-8")
            data = json.loads(raw_text)
            state = BotState.from_dict(data)
            logger.info(
                "Загружено состояние из %s: state=%s, подписчиков=%d",
                self.path,
                state.current_state,
                len(state.subscribers),
            )
            return state
        except Exception as exc:
            logger.error(
                "Ошибка чтения/парсинга %s (%s). Инициализировано состояние «Норма» без истории.",
                self.path,
                exc,
            )
            return BotState()

    def save(self, state: BotState) -> None:
        parent = self.path.parent
        if parent:
            parent.mkdir(parents=True, exist_ok=True)

        payload = json.dumps(state.to_dict(), ensure_ascii=False, indent=2) + "\n"
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(parent) if str(parent) else ".",
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                tmp_file.write(payload)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())

            os.replace(tmp_path, self.path)
        except Exception:
            if tmp_path and os.path.exists(tmp_path):
                with suppress(OSError):
                    os.unlink(tmp_path)
            raise


def format_timestamp(dt: datetime, tz: ZoneInfo) -> str:
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return aware.astimezone(tz).strftime("%d.%m.%Y %H:%M:%S")


def format_duration(delta: timedelta) -> str:
    total_minutes = max(0, int(delta.total_seconds() // 60))
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours} ч {minutes} мин"


def format_alarm_message(state: BotState, tz: ZoneInfo) -> str:
    alarm_str = (
        format_timestamp(state.last_alarm_time, tz)
        if state.last_alarm_time is not None
        else "неизвестно"
    )
    prev_str = (
        format_timestamp(state.previous_alarm_time, tz)
        if state.previous_alarm_time is not None
        else NO_PREVIOUS_ALARM_TEXT
    )
    return (
        "⚠️ Похоже, электричество отключено.\n"
        f"Время отключения: {alarm_str}\n"
        f"Предыдущее отключение: {prev_str}"
    )


def format_restore_message(restore_time: datetime, alarm_time: datetime | None, tz: ZoneInfo) -> str:
    restore_str = format_timestamp(restore_time, tz)
    outage_duration = (
        format_duration(restore_time - alarm_time)
        if alarm_time is not None
        else format_duration(timedelta(0))
    )
    return (
        "✅ Электричество включено.\n"
        f"Время включения: {restore_str}\n"
        f"Отсутствовало: {outage_duration}"
    )


def format_status_message(state: BotState, now: datetime, tz: ZoneInfo) -> str:
    if state.current_state == "ok":
        lines = ["Текущее состояние: ✅ Норма"]
        if state.last_restore_time is not None:
            lines.append(f"Время включения: {format_timestamp(state.last_restore_time, tz)}")
            lines.append(f"Электричество в наличии: {format_duration(now - state.last_restore_time)}")
        prev_outage = (
            format_timestamp(state.last_alarm_time, tz)
            if state.last_alarm_time is not None
            else NO_PREVIOUS_ALARM_TEXT
        )
        lines.append(f"Предыдущее отключение: {prev_outage}")
        return "\n".join(lines)

    lines = ["Текущее состояние: ⚠️ Тревога"]
    if state.last_alarm_time is not None:
        lines.append(f"Время отключения: {format_timestamp(state.last_alarm_time, tz)}")
        lines.append(f"Питание отсутствует уже: {format_duration(now - state.last_alarm_time)}")
    prev_outage = (
        format_timestamp(state.previous_alarm_time, tz)
        if state.previous_alarm_time is not None
        else NO_PREVIOUS_ALARM_TEXT
    )
    lines.append(f"Предыдущее отключение: {prev_outage}")
    return "\n".join(lines)


async def check_tcp_port(host: str, port: int, timeout: float) -> tuple[bool, str | None]:
    """Проверяет доступность TCP-порта камеры с заданным таймаутом."""
    writer: asyncio.StreamWriter | None = None
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        return True, None
    except asyncio.TimeoutError:
        return False, f"таймаут {timeout} с"
    except OSError as exc:
        return False, str(exc) or exc.__class__.__name__
    except Exception as exc:
        return False, str(exc) or exc.__class__.__name__
    finally:
        if writer is not None:
            writer.close()
            with suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), timeout=2.0)


class PowerMonitor:
    """Асинхронный цикл мониторинга и управление состоянием."""

    def __init__(
        self,
        config: Config,
        store: StateStore,
        state: BotState,
        notify: NotifyFn,
        *,
        probe: ProbeFn = check_tcp_port,
        clock: ClockFn | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.state = state
        self.notify = notify
        self.probe = probe
        self.clock: ClockFn = clock or (lambda: datetime.now(timezone.utc))
        self.lock = asyncio.Lock()
        self.consecutive_failures = 0

    async def add_subscriber(self, chat_id: int) -> bool:
        async with self.lock:
            if chat_id in self.state.subscribers:
                return False
            self.state.subscribers.append(chat_id)
            self.store.save(self.state)
            logger.info("Добавлен подписчик chat_id=%s (всего: %d)", chat_id, len(self.state.subscribers))
            return True

    async def remove_subscriber(self, chat_id: int) -> bool:
        async with self.lock:
            if chat_id not in self.state.subscribers:
                return False
            self.state.subscribers.remove(chat_id)
            self.store.save(self.state)
            logger.info("Удалён подписчик chat_id=%s (всего: %d)", chat_id, len(self.state.subscribers))
            return True

    async def get_status_text(self) -> str:
        async with self.lock:
            snapshot = self.state.copy()
        return format_status_message(snapshot, self.clock(), self.config.timezone)

    async def run_check_once(self) -> Literal["alarm", "restore"] | None:
        ok, error = await self.probe(
            self.config.camera_host,
            self.config.camera_port,
            self.config.check_timeout,
        )
        now = self.clock()

        transition: Literal["alarm", "restore"] | None = None
        message_text: str | None = None
        recipients: list[int] = []

        async with self.lock:
            if ok:
                self.consecutive_failures = 0
                if self.state.current_state == "alarm":
                    alarm_time = self.state.last_alarm_time
                    self.state.current_state = "ok"
                    self.state.last_restore_time = now
                    self.store.save(self.state)

                    transition = "restore"
                    message_text = format_restore_message(now, alarm_time, self.config.timezone)
                    recipients = list(self.state.subscribers)
                    logger.info(
                        "TCP %s:%d OK -> смена состояния: Тревога -> Норма",
                        self.config.camera_host,
                        self.config.camera_port,
                    )
                else:
                    logger.info(
                        "TCP %s:%d OK (состояние: Норма)",
                        self.config.camera_host,
                        self.config.camera_port,
                    )
            else:
                self.consecutive_failures += 1
                logger.warning(
                    "TCP %s:%d FAIL (%s) [попытка %d/%d, состояние: %s]",
                    self.config.camera_host,
                    self.config.camera_port,
                    error,
                    self.consecutive_failures,
                    self.config.fail_threshold,
                    "Тревога" if self.state.current_state == "alarm" else "Норма",
                )
                if (
                    self.state.current_state == "ok"
                    and self.consecutive_failures >= self.config.fail_threshold
                ):
                    self.state.current_state = "alarm"
                    self.state.previous_alarm_time = self.state.last_alarm_time
                    self.state.last_alarm_time = now
                    self.store.save(self.state)

                    transition = "alarm"
                    message_text = format_alarm_message(self.state, self.config.timezone)
                    recipients = list(self.state.subscribers)
                    logger.warning(
                        "Смена состояния: Норма -> Тревога (достигнут порог %d)",
                        self.config.fail_threshold,
                    )

        if message_text is not None:
            if recipients:
                await self.notify(recipients, message_text)
            else:
                logger.info("Событие %s зафиксировано, но список подписчиков пуст", transition)

        return transition

    async def run_forever(self) -> None:
        logger.info(
            "Запуск цикла мониторинга %s:%d (интервал=%s с, таймаут=%s с, порог=%d)",
            self.config.camera_host,
            self.config.camera_port,
            self.config.check_interval,
            self.config.check_timeout,
            self.config.fail_threshold,
        )
        while True:
            try:
                await self.run_check_once()
            except asyncio.CancelledError:
                logger.info("Цикл мониторинга остановлен")
                raise
            except Exception as exc:
                logger.exception("Неожиданная ошибка в цикле мониторинга: %s", exc)

            await asyncio.sleep(self.config.check_interval)


async def broadcast_message(bot: Bot, chat_ids: list[int], text: str) -> None:
    for chat_id in chat_ids:
        try:
            await bot.send_message(chat_id=chat_id, text=text)
            logger.info("Уведомление отправлено в chat_id=%s", chat_id)
        except Exception as exc:
            logger.error("Не удалось отправить уведомление в chat_id=%s: %s", chat_id, exc)


def create_health_app() -> web.Application:
    async def health_handler(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"}, status=200)

    app = web.Application()
    app.router.add_get("/health", health_handler)
    return app


async def _extract_message_chat_id(event: MessageCreated) -> int | None:
    if event.message.recipient.chat_id is not None:
        return event.message.recipient.chat_id
    chat = await event.fetch_chat()
    return chat.chat_id if chat is not None else None


def create_dispatcher(monitor: PowerMonitor, bot: Bot) -> Dispatcher:
    dp = Dispatcher()

    @dp.bot_started()
    async def on_bot_started(event: BotStarted) -> None:
        await monitor.add_subscriber(event.chat_id)
        try:
            await bot.send_message(chat_id=event.chat_id, text=WELCOME_TEXT)
        except Exception as exc:
            logger.error("Ошибка отправки приветствия (bot_started) в chat_id=%s: %s", event.chat_id, exc)

    @dp.bot_added()
    async def on_bot_added(event: BotAdded) -> None:
        await monitor.add_subscriber(event.chat_id)
        try:
            await bot.send_message(chat_id=event.chat_id, text=WELCOME_TEXT)
        except Exception as exc:
            logger.error("Ошибка отправки приветствия (bot_added) в chat_id=%s: %s", event.chat_id, exc)

    @dp.bot_stopped()
    async def on_bot_stopped(event: BotStopped) -> None:
        await monitor.remove_subscriber(event.chat_id)

    @dp.bot_removed()
    async def on_bot_removed(event: BotRemoved) -> None:
        await monitor.remove_subscriber(event.chat_id)

    @dp.dialog_removed()
    async def on_dialog_removed(event: DialogRemoved) -> None:
        await monitor.remove_subscriber(event.chat_id)

    @dp.message_created(CommandStart())
    async def on_cmd_start(event: MessageCreated) -> None:
        chat_id = await _extract_message_chat_id(event)
        if chat_id is not None:
            await monitor.add_subscriber(chat_id)
        await event.message.answer(WELCOME_TEXT)

    @dp.message_created(Command("status"))
    async def on_cmd_status(event: MessageCreated) -> None:
        status_text = await monitor.get_status_text()
        await event.message.answer(status_text)

    @dp.message_created(Command("stop"))
    async def on_cmd_stop(event: MessageCreated) -> None:
        chat_id = await _extract_message_chat_id(event)
        if chat_id is not None:
            await monitor.remove_subscriber(chat_id)
        await event.message.answer(
            "🔕 Вы отписались от уведомлений о состоянии электричества.\n"
            "Чтобы снова получать уведомления, отправьте /start."
        )

    return dp


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
        force=True,
    )


async def run_bot(config: Config) -> None:
    store = StateStore(config.state_file)
    state = store.load()

    if config.owner_chat_id is not None and config.owner_chat_id not in state.subscribers:
        state.subscribers.append(config.owner_chat_id)
        store.save(state)
        logger.info("Владелец OWNER_CHAT_ID=%s добавлен в список подписчиков", config.owner_chat_id)

    health_app = create_health_app()
    runner = web.AppRunner(health_app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=config.health_port)
    await site.start()
    logger.info("HTTP health-check сервер запущен на 0.0.0.0:%d/health", config.health_port)

    bot = Bot(token=config.max_bot_token)
    dp = create_dispatcher(
        monitor := PowerMonitor(
            config=config,
            store=store,
            state=state,
            notify=lambda chat_ids, text: broadcast_message(bot, chat_ids, text),
        ),
        bot,
    )

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            with suppress(NotImplementedError):
                loop.add_signal_handler(sig, lambda: asyncio.create_task(dp.stop_polling()))

    monitor_task: asyncio.Task[None] | None = None
    try:
        try:
            await bot.delete_webhook()
        except Exception as exc:
            logger.warning("Не удалось проверить/удалить активный webhook перед Long Polling: %s", exc)

        try:
            await bot.set_my_commands(
                BotCommand(name="start", description="Подписаться на уведомления и показать справку"),
                BotCommand(name="status", description="Показать текущее состояние электропитания"),
                BotCommand(name="stop", description="Отписаться от уведомлений"),
            )
        except Exception as exc:
            logger.warning("Не удалось зарегистрировать команды бота: %s", exc)

        if config.owner_chat_id is not None:
            try:
                await bot.send_message(chat_id=config.owner_chat_id, text="Бот запущен")
                logger.info("Отправлено сервисное уведомление о запуске владельцу %s", config.owner_chat_id)
            except Exception as exc:
                logger.warning(
                    "Не удалось отправить уведомление «Бот запущен» владельцу %s: %s",
                    config.owner_chat_id,
                    exc,
                )

        monitor_task = asyncio.create_task(monitor.run_forever(), name="power_monitor")
        logger.info("Запуск MAX Long Polling...")
        await dp.start_polling(bot)
    finally:
        if monitor_task is not None and not monitor_task.done():
            monitor_task.cancel()
            with suppress(asyncio.CancelledError):
                await monitor_task
        if dp.polling:
            with suppress(Exception):
                await dp.stop_polling()
        await runner.cleanup()
        await bot.close_session()
        logger.info("Работа бота корректно завершена")


def main() -> None:
    setup_logging()
    try:
        config = Config.from_env()
    except ValueError as exc:
        logger.error("Ошибка конфигурации: %s", exc)
        sys.exit(1)

    try:
        asyncio.run(run_bot(config))
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот остановлен")


if __name__ == "__main__":
    main()
