from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp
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

Platform = Literal["max", "telegram"]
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

STOP_TEXT = (
    "🔕 Вы отписались от уведомлений о состоянии электричества.\n"
    "Чтобы снова получать уведомления, отправьте /start."
)

TELEGRAM_COMMANDS: list[dict[str, str]] = [
    {"command": "start", "description": "Подписаться на уведомления и показать справку"},
    {"command": "status", "description": "Показать текущее состояние электропитания"},
    {"command": "stop", "description": "Отписаться от уведомлений"},
]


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
    camera_host: str
    camera_port: int
    max_bot_token: str = ""
    telegram_bot_token: str = ""
    max_owner_chat_id: int | None = None
    telegram_owner_chat_id: int | None = None
    check_interval: float = 45.0
    check_timeout: float = 7.0
    fail_threshold: int = 2
    timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo("Europe/Moscow"))
    health_port: int = 8080
    state_file: Path = Path("state.json")

    @classmethod
    def from_env(cls) -> Config:
        max_token = os.environ.get("MAX_BOT_TOKEN", "").strip()
        telegram_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not max_token and not telegram_token:
            raise ValueError(
                "Не задан ни один токен бота: укажите TELEGRAM_BOT_TOKEN и/или MAX_BOT_TOKEN"
            )

        camera_host = os.environ.get("CAMERA_HOST", "").strip()
        if not camera_host:
            raise ValueError("Не задана обязательная переменная окружения CAMERA_HOST")

        camera_port = _parse_int_env("CAMERA_PORT", required=True)
        assert camera_port is not None
        if not 1 <= camera_port <= 65535:
            raise ValueError(f"CAMERA_PORT должен быть в диапазоне 1..65535, получено: {camera_port}")

        legacy_owner_chat_id = _parse_int_env("OWNER_CHAT_ID", default=None, required=False)
        max_owner_chat_id = _parse_int_env("MAX_OWNER_CHAT_ID", default=None, required=False)
        telegram_owner_chat_id = _parse_int_env("TELEGRAM_OWNER_CHAT_ID", default=None, required=False)

        if legacy_owner_chat_id is not None:
            if max_owner_chat_id is None and max_token:
                max_owner_chat_id = legacy_owner_chat_id
            if telegram_owner_chat_id is None and telegram_token and not max_token:
                telegram_owner_chat_id = legacy_owner_chat_id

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
            camera_host=camera_host,
            camera_port=camera_port,
            max_bot_token=max_token,
            telegram_bot_token=telegram_token,
            max_owner_chat_id=max_owner_chat_id,
            telegram_owner_chat_id=telegram_owner_chat_id,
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


def _parse_subscribers(raw: Any, field_name: str) -> list[int]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"Поле {field_name} должно быть списком")

    subscribers: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError(f"Некорректный ID подписчика в {field_name}: {item!r}")
        if item not in seen:
            seen.add(item)
            subscribers.append(item)
    return subscribers


def _merge_unique_ids(*lists: list[int]) -> list[int]:
    merged: list[int] = []
    seen: set[int] = set()
    for items in lists:
        for item in items:
            if item not in seen:
                seen.add(item)
                merged.append(item)
    return merged


@dataclass(slots=True)
class BotState:
    current_state: StateLiteral = "ok"
    last_alarm_time: datetime | None = None
    last_restore_time: datetime | None = None
    previous_alarm_time: datetime | None = None
    max_subscribers: list[int] = field(default_factory=list)
    telegram_subscribers: list[int] = field(default_factory=list)

    def get_subscribers(self, platform: Platform) -> list[int]:
        if platform == "max":
            return self.max_subscribers
        return self.telegram_subscribers

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_state": self.current_state,
            "last_alarm_time": _format_iso_datetime(self.last_alarm_time),
            "last_restore_time": _format_iso_datetime(self.last_restore_time),
            "previous_alarm_time": _format_iso_datetime(self.previous_alarm_time),
            "max_subscribers": list(self.max_subscribers),
            "telegram_subscribers": list(self.telegram_subscribers),
        }

    @classmethod
    def from_dict(cls, data: Any) -> BotState:
        if not isinstance(data, dict):
            raise ValueError("Корневой элемент state.json должен быть JSON-объектом")

        current_state = data.get("current_state", "ok")
        if current_state not in ("ok", "alarm"):
            raise ValueError(f"Недопустимое значение current_state: {current_state!r}")

        # Поддержка обратной совместимости со старым полем subscribers (относилось к MAX)
        max_subs = _merge_unique_ids(
            _parse_subscribers(data.get("max_subscribers"), "max_subscribers"),
            _parse_subscribers(data.get("subscribers"), "subscribers"),
        )
        tg_subs = _parse_subscribers(data.get("telegram_subscribers"), "telegram_subscribers")

        return cls(
            current_state=current_state,
            last_alarm_time=_parse_iso_datetime(data.get("last_alarm_time"), "last_alarm_time"),
            last_restore_time=_parse_iso_datetime(data.get("last_restore_time"), "last_restore_time"),
            previous_alarm_time=_parse_iso_datetime(
                data.get("previous_alarm_time"), "previous_alarm_time"
            ),
            max_subscribers=max_subs,
            telegram_subscribers=tg_subs,
        )

    def copy(self) -> BotState:
        return BotState(
            current_state=self.current_state,
            last_alarm_time=self.last_alarm_time,
            last_restore_time=self.last_restore_time,
            previous_alarm_time=self.previous_alarm_time,
            max_subscribers=list(self.max_subscribers),
            telegram_subscribers=list(self.telegram_subscribers),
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
                "Загружено состояние из %s: state=%s, подписчиков MAX=%d, Telegram=%d",
                self.path,
                state.current_state,
                len(state.max_subscribers),
                len(state.telegram_subscribers),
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
        notifiers: Mapping[Platform, NotifyFn],
        *,
        probe: ProbeFn = check_tcp_port,
        clock: ClockFn | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.state = state
        self.notifiers: dict[Platform, NotifyFn] = dict(notifiers)
        self.probe = probe
        self.clock: ClockFn = clock or (lambda: datetime.now(timezone.utc))
        self.lock = asyncio.Lock()
        self.consecutive_failures = 0

    async def add_subscriber(self, platform: Platform, chat_id: int) -> bool:
        async with self.lock:
            subscribers = self.state.get_subscribers(platform)
            if chat_id in subscribers:
                return False
            subscribers.append(chat_id)
            self.store.save(self.state)
            logger.info(
                "[%s] Добавлен подписчик chat_id=%s (всего: %d)",
                platform.upper(),
                chat_id,
                len(subscribers),
            )
            return True

    async def remove_subscriber(self, platform: Platform, chat_id: int) -> bool:
        async with self.lock:
            subscribers = self.state.get_subscribers(platform)
            if chat_id not in subscribers:
                return False
            subscribers.remove(chat_id)
            self.store.save(self.state)
            logger.info(
                "[%s] Удалён подписчик chat_id=%s (всего: %d)",
                platform.upper(),
                chat_id,
                len(subscribers),
            )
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
        delivery_batches: list[tuple[Platform, NotifyFn, list[int]]] = []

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
                    logger.warning(
                        "Смена состояния: Норма -> Тревога (достигнут порог %d)",
                        self.config.fail_threshold,
                    )

            if message_text is not None:
                for platform, notify_fn in self.notifiers.items():
                    recipients = list(self.state.get_subscribers(platform))
                    delivery_batches.append((platform, notify_fn, recipients))

        if message_text is not None:
            for platform, notify_fn, recipients in delivery_batches:
                if recipients:
                    try:
                        await notify_fn(recipients, message_text)
                    except Exception as exc:
                        logger.error(
                            "[%s] Ошибка рассылки уведомления (%s): %s",
                            platform.upper(),
                            transition,
                            exc,
                        )
                else:
                    logger.info(
                        "[%s] Событие %s зафиксировано, но список подписчиков пуст",
                        platform.upper(),
                        transition,
                    )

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


async def _broadcast(
    sender: Callable[[int, str], Awaitable[Any]],
    platform_label: str,
    chat_ids: list[int],
    text: str,
) -> None:
    for chat_id in chat_ids:
        try:
            await sender(chat_id, text)
            logger.info("[%s] Уведомление отправлено в chat_id=%s", platform_label, chat_id)
        except Exception as exc:
            logger.error(
                "[%s] Не удалось отправить уведомление в chat_id=%s: %s",
                platform_label,
                chat_id,
                exc,
            )


async def broadcast_message(bot: Bot, chat_ids: list[int], text: str) -> None:
    await _broadcast(lambda cid, msg: bot.send_message(chat_id=cid, text=msg), "MAX", chat_ids, text)


async def broadcast_telegram_message(bot: TelegramBot, chat_ids: list[int], text: str) -> None:
    await _broadcast(bot.send_message, "Telegram", chat_ids, text)


class TelegramApiError(RuntimeError):
    """Ошибка вызова Telegram Bot API."""

    def __init__(self, method: str, description: str, error_code: int | None = None) -> None:
        self.method = method
        self.description = description
        self.error_code = error_code
        code_part = f" [{error_code}]" if error_code is not None else ""
        super().__init__(f"Telegram API {method}{code_part}: {description}")


class TelegramBot:
    """Лёгкий асинхронный клиент Telegram Bot API на базе aiohttp."""

    def __init__(
        self,
        token: str,
        *,
        api_base_url: str = "https://api.telegram.org",
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.token = token
        self.api_base_url = api_base_url.rstrip("/")
        self._session = session
        self._owns_session = session is None
        self.username: str | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()

    async def _request(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout_seconds: float = 15.0,
    ) -> Any:
        session = await self._get_session()
        url = f"{self.api_base_url}/bot{self.token}/{method}"
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        async with session.post(url, json=payload or {}, timeout=timeout) as resp:
            try:
                data = await resp.json(content_type=None)
            except Exception as exc:
                body = await resp.text()
                raise TelegramApiError(
                    method,
                    f"некорректный JSON-ответ (HTTP {resp.status}): {body[:200]}",
                    error_code=resp.status,
                ) from exc

        if not isinstance(data, dict) or not data.get("ok"):
            description = (
                str(data.get("description"))
                if isinstance(data, dict) and data.get("description")
                else "неизвестная ошибка API"
            )
            error_code = data.get("error_code") if isinstance(data, dict) else resp.status
            raise TelegramApiError(
                method,
                description,
                error_code=error_code if isinstance(error_code, int) else None,
            )

        return data.get("result")

    async def get_me(self) -> dict[str, Any]:
        result = await self._request("getMe")
        if isinstance(result, dict):
            username = result.get("username")
            if isinstance(username, str) and username:
                self.username = username
            return result
        return {}

    async def delete_webhook(self, *, drop_pending_updates: bool = False) -> bool:
        result = await self._request(
            "deleteWebhook",
            {"drop_pending_updates": drop_pending_updates},
        )
        return bool(result)

    async def set_my_commands(self, commands: list[dict[str, str]]) -> bool:
        result = await self._request("setMyCommands", {"commands": commands})
        return bool(result)

    async def send_message(self, chat_id: int, text: str) -> dict[str, Any]:
        result = await self._request("sendMessage", {"chat_id": chat_id, "text": text})
        return result if isinstance(result, dict) else {}

    async def get_updates(
        self,
        *,
        offset: int | None = None,
        timeout: int = 30,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message", "my_chat_member"],
        }
        if offset is not None:
            payload["offset"] = offset
        result = await self._request(
            "getUpdates",
            payload,
            timeout_seconds=float(timeout) + 15.0,
        )
        return result if isinstance(result, list) else []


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
        await monitor.add_subscriber("max", event.chat_id)
        try:
            await bot.send_message(chat_id=event.chat_id, text=WELCOME_TEXT)
        except Exception as exc:
            logger.error("[MAX] Ошибка отправки приветствия (bot_started) в chat_id=%s: %s", event.chat_id, exc)

    @dp.bot_added()
    async def on_bot_added(event: BotAdded) -> None:
        await monitor.add_subscriber("max", event.chat_id)
        try:
            await bot.send_message(chat_id=event.chat_id, text=WELCOME_TEXT)
        except Exception as exc:
            logger.error("[MAX] Ошибка отправки приветствия (bot_added) в chat_id=%s: %s", event.chat_id, exc)

    @dp.bot_stopped()
    async def on_bot_stopped(event: BotStopped) -> None:
        await monitor.remove_subscriber("max", event.chat_id)

    @dp.bot_removed()
    async def on_bot_removed(event: BotRemoved) -> None:
        await monitor.remove_subscriber("max", event.chat_id)

    @dp.dialog_removed()
    async def on_dialog_removed(event: DialogRemoved) -> None:
        await monitor.remove_subscriber("max", event.chat_id)

    @dp.message_created(CommandStart())
    async def on_cmd_start(event: MessageCreated) -> None:
        chat_id = await _extract_message_chat_id(event)
        if chat_id is not None:
            await monitor.add_subscriber("max", chat_id)
        await event.message.answer(WELCOME_TEXT)

    @dp.message_created(Command("status"))
    async def on_cmd_status(event: MessageCreated) -> None:
        status_text = await monitor.get_status_text()
        await event.message.answer(status_text)

    @dp.message_created(Command("stop"))
    async def on_cmd_stop(event: MessageCreated) -> None:
        chat_id = await _extract_message_chat_id(event)
        if chat_id is not None:
            await monitor.remove_subscriber("max", chat_id)
        await event.message.answer(STOP_TEXT)

    return dp


def _extract_telegram_command(text: str, bot_username: str | None) -> str | None:
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    token = stripped.split(maxsplit=1)[0]
    if "@" in token:
        cmd_part, mention = token.split("@", 1)
        if bot_username and mention.lower() != bot_username.lower():
            return None
        return cmd_part.lower()
    return token.lower()


async def _safe_send_telegram(
    tg_bot: TelegramBot,
    chat_id: int,
    text: str,
    context: str,
) -> None:
    try:
        await tg_bot.send_message(chat_id=chat_id, text=text)
    except Exception as exc:
        logger.error("[Telegram] Ошибка отправки (%s) в chat_id=%s: %s", context, chat_id, exc)


async def handle_telegram_update(
    update: dict[str, Any],
    monitor: PowerMonitor,
    tg_bot: TelegramBot,
) -> None:
    message = update.get("message")
    if isinstance(message, dict):
        chat = message.get("chat")
        text = message.get("text")
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        if isinstance(chat_id, int) and not isinstance(chat_id, bool) and isinstance(text, str):
            cmd = _extract_telegram_command(text, tg_bot.username)
            if cmd == "/start":
                await monitor.add_subscriber("telegram", chat_id)
                await _safe_send_telegram(tg_bot, chat_id, WELCOME_TEXT, "ответ на /start")
            elif cmd == "/status":
                status_text = await monitor.get_status_text()
                await _safe_send_telegram(tg_bot, chat_id, status_text, "ответ на /status")
            elif cmd == "/stop":
                await monitor.remove_subscriber("telegram", chat_id)
                await _safe_send_telegram(tg_bot, chat_id, STOP_TEXT, "ответ на /stop")

    member_update = update.get("my_chat_member")
    if isinstance(member_update, dict):
        chat = member_update.get("chat")
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        chat_type = chat.get("type") if isinstance(chat, dict) else None
        old_member = member_update.get("old_chat_member")
        new_member = member_update.get("new_chat_member")
        old_status = old_member.get("status") if isinstance(old_member, dict) else None
        new_status = new_member.get("status") if isinstance(new_member, dict) else None
        if isinstance(chat_id, int) and not isinstance(chat_id, bool):
            if new_status in ("kicked", "left"):
                await monitor.remove_subscriber("telegram", chat_id)
            elif new_status in ("member", "administrator"):
                await monitor.add_subscriber("telegram", chat_id)
                if chat_type in ("group", "supergroup") and old_status in (
                    "left",
                    "kicked",
                    "restricted",
                    None,
                ):
                    await _safe_send_telegram(
                        tg_bot,
                        chat_id,
                        WELCOME_TEXT,
                        "приветствие при добавлении в группу",
                    )


async def run_telegram_polling(
    tg_bot: TelegramBot,
    monitor: PowerMonitor,
    stop_event: asyncio.Event,
    *,
    poll_timeout: int = 30,
    retry_delay: float = 5.0,
) -> None:
    offset: int | None = None
    logger.info("Запуск Telegram Long Polling...")
    while not stop_event.is_set():
        try:
            updates = await tg_bot.get_updates(offset=offset, timeout=poll_timeout)
            for update in updates:
                update_id = update.get("update_id")
                try:
                    await handle_telegram_update(update, monitor, tg_bot)
                except Exception as exc:
                    logger.exception("[Telegram] Ошибка обработки update_id=%s: %s", update_id, exc)
                if isinstance(update_id, int) and not isinstance(update_id, bool):
                    offset = update_id + 1
        except asyncio.CancelledError:
            logger.info("Telegram Long Polling остановлен")
            raise
        except TelegramApiError as exc:
            if exc.error_code in (401, 404):
                logger.error("[Telegram] Критическая ошибка авторизации: %s", exc)
                raise
            logger.warning("[Telegram] Ошибка API при polling: %s. Повтор через %s с", exc, retry_delay)
            await asyncio.sleep(retry_delay)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.warning("[Telegram] Сетевая ошибка при polling: %s. Повтор через %s с", exc, retry_delay)
            await asyncio.sleep(retry_delay)
        except Exception as exc:
            logger.exception("[Telegram] Неожиданная ошибка при polling: %s. Повтор через %s с", exc, retry_delay)
            await asyncio.sleep(retry_delay)


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
        force=True,
    )


async def _send_startup_notification(
    platform_label: str,
    owner_chat_id: int | None,
    sender: Callable[[int, str], Awaitable[Any]],
) -> None:
    if owner_chat_id is None:
        return
    try:
        await sender(owner_chat_id, "Бот запущен")
        logger.info("[%s] Отправлено сервисное уведомление о запуске владельцу %s", platform_label, owner_chat_id)
    except Exception as exc:
        logger.warning(
            "[%s] Не удалось отправить уведомление «Бот запущен» владельцу %s: %s",
            platform_label,
            owner_chat_id,
            exc,
        )


async def run_bot(config: Config) -> None:
    store = StateStore(config.state_file)
    state = store.load()

    state_dirty = False
    if (
        config.max_bot_token
        and config.max_owner_chat_id is not None
        and config.max_owner_chat_id not in state.max_subscribers
    ):
        state.max_subscribers.append(config.max_owner_chat_id)
        state_dirty = True
        logger.info("[MAX] Владелец MAX_OWNER_CHAT_ID=%s добавлен в список подписчиков", config.max_owner_chat_id)

    if (
        config.telegram_bot_token
        and config.telegram_owner_chat_id is not None
        and config.telegram_owner_chat_id not in state.telegram_subscribers
    ):
        state.telegram_subscribers.append(config.telegram_owner_chat_id)
        state_dirty = True
        logger.info(
            "[Telegram] Владелец TELEGRAM_OWNER_CHAT_ID=%s добавлен в список подписчиков",
            config.telegram_owner_chat_id,
        )

    if state_dirty:
        store.save(state)

    health_app = create_health_app()
    runner = web.AppRunner(health_app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=config.health_port)
    await site.start()
    logger.info("HTTP health-check сервер запущен на 0.0.0.0:%d/health", config.health_port)

    max_bot: Bot | None = Bot(token=config.max_bot_token) if config.max_bot_token else None
    tg_bot: TelegramBot | None = (
        TelegramBot(token=config.telegram_bot_token) if config.telegram_bot_token else None
    )

    notifiers: dict[Platform, NotifyFn] = {}
    if max_bot is not None:
        notifiers["max"] = lambda chat_ids, text, b=max_bot: broadcast_message(b, chat_ids, text)
    if tg_bot is not None:
        notifiers["telegram"] = lambda chat_ids, text, b=tg_bot: broadcast_telegram_message(b, chat_ids, text)

    monitor = PowerMonitor(
        config=config,
        store=store,
        state=state,
        notifiers=notifiers,
    )

    dp: Dispatcher | None = create_dispatcher(monitor, max_bot) if max_bot is not None else None
    stop_event = asyncio.Event()
    tasks: list[asyncio.Task[None]] = []

    def request_stop() -> None:
        stop_event.set()
        if dp is not None and dp.polling:
            asyncio.create_task(dp.stop_polling())
        for task in tasks:
            if task.get_name() in ("telegram_polling", "power_monitor") and not task.done():
                task.cancel()

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            with suppress(NotImplementedError):
                loop.add_signal_handler(sig, request_stop)

    try:
        if max_bot is not None and dp is not None:
            try:
                await max_bot.delete_webhook()
            except Exception as exc:
                logger.warning("[MAX] Не удалось проверить/удалить активный webhook перед Long Polling: %s", exc)

            try:
                await max_bot.set_my_commands(
                    BotCommand(name="start", description="Подписаться на уведомления и показать справку"),
                    BotCommand(name="status", description="Показать текущее состояние электропитания"),
                    BotCommand(name="stop", description="Отписаться от уведомлений"),
                )
            except Exception as exc:
                logger.warning("[MAX] Не удалось зарегистрировать команды бота: %s", exc)

            await _send_startup_notification(
                "MAX",
                config.max_owner_chat_id,
                lambda cid, txt, b=max_bot: b.send_message(chat_id=cid, text=txt),
            )

        if tg_bot is not None:
            try:
                me = await tg_bot.get_me()
                logger.info("[Telegram] Авторизован бот @%s", me.get("username", "unknown"))
            except Exception as exc:
                logger.warning("[Telegram] Не удалось получить информацию о боте (getMe): %s", exc)

            try:
                await tg_bot.delete_webhook()
            except Exception as exc:
                logger.warning("[Telegram] Не удалось проверить/удалить активный webhook перед Long Polling: %s", exc)

            try:
                await tg_bot.set_my_commands(TELEGRAM_COMMANDS)
            except Exception as exc:
                logger.warning("[Telegram] Не удалось зарегистрировать команды бота: %s", exc)

            await _send_startup_notification(
                "Telegram",
                config.telegram_owner_chat_id,
                lambda cid, txt, b=tg_bot: b.send_message(chat_id=cid, text=txt),
            )

        tasks.append(asyncio.create_task(monitor.run_forever(), name="power_monitor"))
        if max_bot is not None and dp is not None:
            logger.info("Запуск MAX Long Polling...")
            tasks.append(asyncio.create_task(dp.start_polling(max_bot), name="max_polling"))
        if tg_bot is not None:
            tasks.append(
                asyncio.create_task(
                    run_telegram_polling(tg_bot, monitor, stop_event),
                    name="telegram_polling",
                )
            )

        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if not task.cancelled():
                exc = task.exception()
                if exc is not None:
                    raise exc
    finally:
        stop_event.set()
        if dp is not None and dp.polling:
            with suppress(Exception):
                await dp.stop_polling()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await runner.cleanup()
        if max_bot is not None:
            await max_bot.close_session()
        if tg_bot is not None:
            await tg_bot.close()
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
