from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from maxapi.enums.chat_type import ChatType
from maxapi.types import (
    BotAdded,
    BotRemoved,
    BotStarted,
    BotStopped,
    DialogRemoved,
    MessageCreated,
)
from maxapi.types.message import Message, MessageBody, Recipient
from maxapi.types.users import User

import bot as pw


MSK = ZoneInfo("Europe/Moscow")


def _make_config(tmp_path: Path, **overrides: object) -> pw.Config:
    defaults: dict[str, object] = {
        "max_bot_token": "test-max-token",
        "telegram_bot_token": "test-tg-token",
        "camera_host": "127.0.0.1",
        "camera_port": 60002,
        "max_owner_chat_id": None,
        "telegram_owner_chat_id": None,
        "check_interval": 45.0,
        "check_timeout": 1.0,
        "fail_threshold": 2,
        "timezone": MSK,
        "health_port": 8080,
        "state_file": tmp_path / "state.json",
    }
    defaults.update(overrides)
    return pw.Config(**defaults)  # type: ignore[arg-type]


def _make_user(user_id: int = 101) -> User:
    return User(
        user_id=user_id,
        first_name="Test",
        is_bot=False,
        last_activity_time=1700000000000,
    )


def _make_message_created(
    chat_id: int, text: str, user_id: int = 101, bot: MagicMock | None = None
) -> MessageCreated:
    msg = Message(
        recipient=Recipient(chat_id=chat_id, chat_type=ChatType.DIALOG),
        timestamp=1700000000000,
        sender=_make_user(user_id),
        body=MessageBody(mid="mid-1", seq=1, text=text),
        bot=bot,
    )
    return MessageCreated(timestamp=1700000000000, message=msg, bot=bot)


def _clear_bot_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "MAX_BOT_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "OWNER_CHAT_ID",
        "MAX_OWNER_CHAT_ID",
        "TELEGRAM_OWNER_CHAT_ID",
        "CHECK_INTERVAL",
        "CHECK_TIMEOUT",
        "FAIL_THRESHOLD",
        "TIMEZONE",
        "HEALTH_HOST",
        "HEALTH_PORT",
        "STATE_FILE",
    ):
        monkeypatch.delenv(var, raising=False)


class TestConfig:
    def test_from_env_max_only_defaults_and_legacy_owner(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _clear_bot_env(monkeypatch)
        monkeypatch.setenv("MAX_BOT_TOKEN", "123:ABC")
        monkeypatch.setenv("CAMERA_HOST", "home.ddns.net")
        monkeypatch.setenv("CAMERA_PORT", "60002")
        monkeypatch.setenv("OWNER_CHAT_ID", "777")
        monkeypatch.setenv("STATE_FILE", str(tmp_path / "state.json"))

        cfg = pw.Config.from_env()
        assert cfg.max_bot_token == "123:ABC"
        assert cfg.telegram_bot_token == ""
        assert cfg.camera_host == "home.ddns.net"
        assert cfg.camera_port == 60002
        assert cfg.max_owner_chat_id == 777
        assert cfg.telegram_owner_chat_id is None
        assert cfg.check_interval == 45.0
        assert cfg.check_timeout == 7.0
        assert cfg.fail_threshold == 2
        assert cfg.timezone == ZoneInfo("Europe/Moscow")
        assert cfg.health_host == "127.0.0.1"
        assert cfg.health_port == 8080

        monkeypatch.setenv("HEALTH_HOST", "0.0.0.0")
        monkeypatch.setenv("HEALTH_PORT", "9090")
        custom_health_cfg = pw.Config.from_env()
        assert custom_health_cfg.health_host == "0.0.0.0"
        assert custom_health_cfg.health_port == 9090

    def test_from_env_telegram_only_and_both_platforms(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clear_bot_env(monkeypatch)
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999:TG")
        monkeypatch.setenv("CAMERA_HOST", "home.ddns.net")
        monkeypatch.setenv("CAMERA_PORT", "60002")
        monkeypatch.setenv("OWNER_CHAT_ID", "555")

        tg_only = pw.Config.from_env()
        assert tg_only.telegram_bot_token == "999:TG"
        assert tg_only.max_bot_token == ""
        assert tg_only.telegram_owner_chat_id == 555
        assert tg_only.max_owner_chat_id is None

        monkeypatch.setenv("MAX_BOT_TOKEN", "123:MAX")
        monkeypatch.setenv("MAX_OWNER_CHAT_ID", "111")
        monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "-100222")
        both = pw.Config.from_env()
        assert both.max_bot_token == "123:MAX"
        assert both.telegram_bot_token == "999:TG"
        assert both.max_owner_chat_id == 111
        assert both.telegram_owner_chat_id == -100222

    def test_from_env_requires_at_least_one_token_and_validates_fields(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clear_bot_env(monkeypatch)
        monkeypatch.setenv("CAMERA_HOST", "home.ddns.net")
        monkeypatch.setenv("CAMERA_PORT", "60002")
        with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN"):
            pw.Config.from_env()

        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999:TG")
        monkeypatch.setenv("CAMERA_PORT", "70000")
        with pytest.raises(ValueError, match="CAMERA_PORT"):
            pw.Config.from_env()

        monkeypatch.setenv("CAMERA_PORT", "60002")
        monkeypatch.setenv("TIMEZONE", "Invalid/Zone")
        with pytest.raises(ValueError, match="TIMEZONE"):
            pw.Config.from_env()


class TestStateStore:
    def test_load_missing_returns_default_ok(self, tmp_path: Path) -> None:
        store = pw.StateStore(tmp_path / "missing.json")
        state = store.load()
        assert state.current_state == "ok"
        assert state.last_alarm_time is None
        assert state.last_restore_time is None
        assert state.previous_alarm_time is None
        assert state.max_subscribers == []
        assert state.telegram_subscribers == []

    def test_load_corrupted_json_falls_back_gracefully(self, tmp_path: Path) -> None:
        state_path = tmp_path / "state.json"
        state_path.write_text("{corrupted json", encoding="utf-8")
        store = pw.StateStore(state_path)
        state = store.load()
        assert state.current_state == "ok"
        assert state.max_subscribers == []
        assert state.telegram_subscribers == []

    def test_save_and_load_roundtrip_atomic(self, tmp_path: Path) -> None:
        state_path = tmp_path / "state.json"
        store = pw.StateStore(state_path)
        t1 = datetime(2026, 11, 25, 10, 0, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 11, 25, 12, 30, 0, tzinfo=timezone.utc)
        t3 = datetime(2026, 11, 25, 15, 0, 0, tzinfo=timezone.utc)

        original = pw.BotState(
            current_state="alarm",
            last_alarm_time=t3,
            last_restore_time=t2,
            previous_alarm_time=t1,
            max_subscribers=[111, 222],
            telegram_subscribers=[333, -100444],
        )
        store.save(original)

        loaded = store.load()
        assert loaded == original
        leftovers = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
        assert leftovers == []

    def test_load_legacy_subscribers_migrates_to_max_subscribers(self, tmp_path: Path) -> None:
        state_path = tmp_path / "state.json"
        state_path.write_text(
            json.dumps(
                {
                    "current_state": "ok",
                    "subscribers": [101, 202, 101],
                }
            ),
            encoding="utf-8",
        )
        loaded = pw.StateStore(state_path).load()
        assert loaded.max_subscribers == [101, 202]
        assert loaded.telegram_subscribers == []


class TestFormatting:
    def test_format_duration(self) -> None:
        assert pw.format_duration(timedelta(seconds=30)) == "0 ч 0 мин"
        assert pw.format_duration(timedelta(minutes=45)) == "0 ч 45 мин"
        assert pw.format_duration(timedelta(hours=2, minutes=15)) == "2 ч 15 мин"
        assert pw.format_duration(timedelta(hours=26, minutes=5)) == "26 ч 5 мин"
        assert pw.format_duration(timedelta(seconds=-10)) == "0 ч 0 мин"

    def test_alarm_message_without_and_with_previous_alarm(self) -> None:
        t1 = datetime(2026, 11, 25, 10, 0, 0, tzinfo=timezone.utc)  # 13:00:00 MSK
        state_first = pw.BotState(current_state="alarm", last_alarm_time=t1, previous_alarm_time=None)
        msg_first = pw.format_alarm_message(state_first, MSK)
        assert "⚠️ Похоже, электричество отключено." in msg_first
        assert "Время отключения: 25.11.2026 13:00:00" in msg_first
        assert "Предыдущее отключение: ранее отключений не зафиксировано" in msg_first
        assert "Питание отсутствует уже" not in msg_first

        t2 = datetime(2026, 11, 25, 15, 5, 10, tzinfo=timezone.utc)  # 18:05:10 MSK
        state_second = pw.BotState(current_state="alarm", last_alarm_time=t2, previous_alarm_time=t1)
        msg_second = pw.format_alarm_message(state_second, MSK)
        assert "Время отключения: 25.11.2026 18:05:10" in msg_second
        assert "Предыдущее отключение: 25.11.2026 13:00:00" in msg_second

    def test_restore_message(self) -> None:
        t_alarm = datetime(2026, 11, 25, 10, 0, 0, tzinfo=timezone.utc)
        t_restore = datetime(2026, 11, 25, 12, 15, 0, tzinfo=timezone.utc)  # 15:15:00 MSK
        msg = pw.format_restore_message(t_restore, t_alarm, MSK)
        assert "✅ Электричество включено." in msg
        assert "Время включения: 25.11.2026 15:15:00" in msg
        assert "Отсутствовало: 2 ч 15 мин" in msg

    def test_status_message_ok_and_alarm(self) -> None:
        t_prev = datetime(2026, 11, 24, 8, 0, 0, tzinfo=timezone.utc)
        t_alarm = datetime(2026, 11, 25, 10, 0, 0, tzinfo=timezone.utc)
        t_restore = datetime(2026, 11, 25, 11, 30, 0, tzinfo=timezone.utc)
        now = datetime(2026, 11, 25, 13, 45, 0, tzinfo=timezone.utc)

        ok_state = pw.BotState(
            current_state="ok",
            last_alarm_time=t_alarm,
            last_restore_time=t_restore,
            previous_alarm_time=t_prev,
        )
        ok_msg = pw.format_status_message(ok_state, now, MSK)
        assert "Текущее состояние: ✅ Норма" in ok_msg
        assert "Время включения: 25.11.2026 14:30:00" in ok_msg
        assert "Электричество в наличии: 2 ч 15 мин" in ok_msg
        assert "Предыдущее отключение: 25.11.2026 13:00:00" in ok_msg

        alarm_state = pw.BotState(
            current_state="alarm",
            last_alarm_time=t_alarm,
            last_restore_time=None,
            previous_alarm_time=t_prev,
        )
        alarm_msg = pw.format_status_message(alarm_state, now, MSK)
        assert "Текущее состояние: ⚠️ Тревога" in alarm_msg
        assert "Время отключения: 25.11.2026 13:00:00" in alarm_msg
        assert "Питание отсутствует уже: 3 ч 45 мин" in alarm_msg
        assert "Предыдущее отключение: 24.11.2026 11:00:00" in alarm_msg


class TestPowerMonitor:
    @pytest.mark.asyncio
    async def test_state_transitions_and_multiplatform_persistence(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path, fail_threshold=2)
        store = pw.StateStore(cfg.state_file)
        state = pw.BotState(max_subscribers=[1001, 1002], telegram_subscribers=[2001, -1002002])

        current_time = datetime(2026, 11, 25, 10, 0, 0, tzinfo=timezone.utc)
        probe_results: list[tuple[bool, str | None]] = [
            (True, None),
            (False, "timeout"),
            (True, None),   # Single fail recovered -> no alarm
            (False, "timeout"),
            (False, "timeout"),  # Threshold=2 reached -> alarm #1
            (False, "timeout"),  # Still alarm -> no duplicate
            (True, None),   # Restore -> restore #1
            (False, "refused"),
            (False, "refused"),  # Alarm #2 -> previous_alarm_time is alarm #1
        ]
        sent_max: list[tuple[list[int], str]] = []
        sent_tg: list[tuple[list[int], str]] = []

        async def fake_probe(_host: str, _port: int, _timeout: float) -> tuple[bool, str | None]:
            return probe_results.pop(0)

        async def fake_notify_max(chat_ids: list[int], text: str) -> None:
            sent_max.append((chat_ids, text))

        async def fake_notify_tg(chat_ids: list[int], text: str) -> None:
            sent_tg.append((chat_ids, text))

        def fake_clock() -> datetime:
            return current_time

        monitor = pw.PowerMonitor(
            cfg,
            store,
            state,
            {"max": fake_notify_max, "telegram": fake_notify_tg},
            probe=fake_probe,
            clock=fake_clock,
        )

        assert await monitor.run_check_once() is None
        assert await monitor.run_check_once() is None
        assert await monitor.run_check_once() is None
        assert sent_max == []
        assert sent_tg == []

        current_time += timedelta(minutes=1)
        assert await monitor.run_check_once() is None
        current_time += timedelta(minutes=1)
        alarm1_time = current_time
        assert await monitor.run_check_once() == "alarm"
        assert len(sent_max) == 1
        assert len(sent_tg) == 1
        assert sent_max[0][0] == [1001, 1002]
        assert sent_tg[0][0] == [2001, -1002002]
        assert "ранее отключений не зафиксировано" in sent_max[0][1]
        assert sent_tg[0][1] == sent_max[0][1]

        current_time += timedelta(minutes=1)
        assert await monitor.run_check_once() is None
        assert len(sent_max) == 1
        assert len(sent_tg) == 1

        current_time += timedelta(minutes=75)
        assert await monitor.run_check_once() == "restore"
        assert len(sent_max) == 2
        assert len(sent_tg) == 2
        assert "Отсутствовало: 1 ч 16 мин" in sent_tg[1][1]

        current_time += timedelta(minutes=10)
        assert await monitor.run_check_once() is None
        current_time += timedelta(minutes=1)
        assert await monitor.run_check_once() == "alarm"
        assert len(sent_max) == 3
        assert len(sent_tg) == 3
        assert pw.format_timestamp(alarm1_time, MSK) in sent_tg[2][1]

        persisted = store.load()
        assert persisted.current_state == "alarm"
        assert persisted.previous_alarm_time == alarm1_time
        assert persisted.last_alarm_time == current_time

    @pytest.mark.asyncio
    async def test_restore_after_restart_uses_persisted_alarm_time(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        store = pw.StateStore(cfg.state_file)
        alarm_time = datetime(2026, 11, 25, 9, 0, 0, tzinfo=timezone.utc)
        store.save(
            pw.BotState(
                current_state="alarm",
                last_alarm_time=alarm_time,
                max_subscribers=[555],
                telegram_subscribers=[666],
            )
        )

        reloaded = store.load()
        sent_tg: list[tuple[list[int], str]] = []

        async def ok_probe(_h: str, _p: int, _t: float) -> tuple[bool, str | None]:
            return True, None

        async def fake_notify_tg(chat_ids: list[int], text: str) -> None:
            sent_tg.append((chat_ids, text))

        now = datetime(2026, 11, 25, 11, 5, 0, tzinfo=timezone.utc)
        # Активен только Telegram; MAX-подписчики в state.json должны сохраниться нетронутыми
        monitor = pw.PowerMonitor(
            cfg,
            store,
            reloaded,
            {"telegram": fake_notify_tg},
            probe=ok_probe,
            clock=lambda: now,
        )

        assert await monitor.run_check_once() == "restore"
        assert len(sent_tg) == 1
        assert sent_tg[0][0] == [666]
        assert "Отсутствовало: 2 ч 5 мин" in sent_tg[0][1]
        assert store.load().max_subscribers == [555]


class TestTcpAndHealth:
    @pytest.mark.asyncio
    async def test_check_tcp_port_real_server_and_closed_port(self) -> None:
        async def handle_client(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.close()

        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            ok, err = await pw.check_tcp_port("127.0.0.1", port, timeout=1.0)
            assert ok is True
            assert err is None
        finally:
            server.close()
            await server.wait_closed()

        ok_closed, err_closed = await pw.check_tcp_port("127.0.0.1", port, timeout=1.0)
        assert ok_closed is False
        assert err_closed is not None

    @pytest.mark.asyncio
    async def test_health_endpoint_returns_200_ok(self) -> None:
        app = pw.create_health_app()
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/health")
            assert resp.status == 200
            data = await resp.json()
            assert data == {"status": "ok"}


class TestBotHandlersAndBroadcast:
    @pytest.mark.asyncio
    async def test_broadcast_continues_if_one_recipient_fails(self) -> None:
        max_bot = MagicMock()
        max_bot.send_message = AsyncMock(side_effect=[RuntimeError("blocked"), None])

        await pw.broadcast_message(max_bot, [111, 222], "test")
        assert max_bot.send_message.await_count == 2

        tg_bot = MagicMock()
        tg_bot.send_message = AsyncMock(side_effect=[RuntimeError("forbidden"), None])

        await pw.broadcast_telegram_message(tg_bot, [333, 444], "test")
        assert tg_bot.send_message.await_count == 2

    @pytest.mark.asyncio
    async def test_max_handlers_subscribe_status_and_unsubscribe(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        store = pw.StateStore(cfg.state_file)
        state = pw.BotState()
        monitor = pw.PowerMonitor(cfg, store, state, {"max": AsyncMock()})

        bot = MagicMock()
        bot.me = User(user_id=999, first_name="Bot", username="power_bot", is_bot=True, last_activity_time=0)
        bot.get_me = AsyncMock(return_value=bot.me)
        bot.auto_requests = False
        bot.auto_check_subscriptions = False
        bot.commands = []
        bot.send_message = AsyncMock()

        dp = pw.create_dispatcher(monitor, bot)
        await dp.startup(bot)

        # 1. bot_started subscribes user 42
        await dp.handle(BotStarted(timestamp=0, chat_id=42, user=_make_user(42), bot=bot))
        assert 42 in monitor.state.max_subscribers
        bot.send_message.assert_awaited_with(chat_id=42, text=pw.WELCOME_TEXT)

        # 2. /start subscribes user 77 and answers via Message.answer -> bot.send_message
        bot.send_message.reset_mock()
        await dp.handle(_make_message_created(77, "/start", user_id=77, bot=bot))
        assert 77 in monitor.state.max_subscribers
        assert bot.send_message.await_args.kwargs["chat_id"] == 77
        assert bot.send_message.await_args.kwargs["text"] == pw.WELCOME_TEXT

        # 3. /status answers without modifying state or triggering false alarms
        bot.send_message.reset_mock()
        await dp.handle(_make_message_created(77, "/status", user_id=77, bot=bot))
        assert bot.send_message.await_args.kwargs["chat_id"] == 77
        assert "Текущее состояние: ✅ Норма" in bot.send_message.await_args.kwargs["text"]

        # 4. /stop unsubscribes user 77
        bot.send_message.reset_mock()
        await dp.handle(_make_message_created(77, "/stop", user_id=77, bot=bot))
        assert 77 not in monitor.state.max_subscribers
        assert bot.send_message.await_args.kwargs["chat_id"] == 77

        # 5. bot_added subscribes group 500, bot_removed unsubscribes 500
        await dp.handle(BotAdded(timestamp=0, chat_id=500, user=_make_user(999), is_channel=False, bot=bot))
        assert 500 in monitor.state.max_subscribers
        await dp.handle(BotRemoved(timestamp=0, chat_id=500, user=_make_user(999), is_channel=False, bot=bot))
        assert 500 not in monitor.state.max_subscribers

        # 6. bot_stopped / dialog_removed unsubscribe user 42
        await dp.handle(BotStopped(timestamp=0, chat_id=42, user=_make_user(42), bot=bot))
        assert 42 not in monitor.state.max_subscribers
        await monitor.add_subscriber("max", 42)
        await dp.handle(DialogRemoved(timestamp=0, chat_id=42, user=_make_user(42), bot=bot))
        assert 42 not in monitor.state.max_subscribers


class TestTelegramBotAndHandlers:
    @pytest.mark.asyncio
    async def test_telegram_handlers_commands_and_chat_member(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        store = pw.StateStore(cfg.state_file)
        state = pw.BotState()
        monitor = pw.PowerMonitor(cfg, store, state, {"telegram": AsyncMock()})

        tg_bot = MagicMock(spec=pw.TelegramBot)
        tg_bot.username = "power_watch_bot"
        tg_bot.send_message = AsyncMock()

        # 1. /start with payload subscribes and sends welcome
        await pw.handle_telegram_update(
            {"update_id": 1, "message": {"chat": {"id": 100, "type": "private"}, "text": "/start ref"}},
            monitor,
            tg_bot,
        )
        assert 100 in monitor.state.telegram_subscribers
        tg_bot.send_message.assert_awaited_with(chat_id=100, text=pw.WELCOME_TEXT)

        # 2. /status@power_watch_bot responds with status
        tg_bot.send_message.reset_mock()
        await pw.handle_telegram_update(
            {
                "update_id": 2,
                "message": {"chat": {"id": 100, "type": "private"}, "text": "/status@Power_Watch_Bot"},
            },
            monitor,
            tg_bot,
        )
        assert "Текущее состояние: ✅ Норма" in tg_bot.send_message.await_args.kwargs["text"]

        # 3. Command for another bot in group is ignored
        tg_bot.send_message.reset_mock()
        await pw.handle_telegram_update(
            {
                "update_id": 3,
                "message": {"chat": {"id": -100500, "type": "supergroup"}, "text": "/status@other_bot"},
            },
            monitor,
            tg_bot,
        )
        tg_bot.send_message.assert_not_awaited()

        # 4. /stop unsubscribes and replies with STOP_TEXT
        await pw.handle_telegram_update(
            {"update_id": 4, "message": {"chat": {"id": 100, "type": "private"}, "text": "/stop"}},
            monitor,
            tg_bot,
        )
        assert 100 not in monitor.state.telegram_subscribers
        tg_bot.send_message.assert_awaited_with(chat_id=100, text=pw.STOP_TEXT)

        # 5. my_chat_member in group: added -> subscribe + welcome; kicked -> unsubscribe
        tg_bot.send_message.reset_mock()
        await pw.handle_telegram_update(
            {
                "update_id": 5,
                "my_chat_member": {
                    "chat": {"id": -100900, "type": "supergroup"},
                    "old_chat_member": {"status": "left"},
                    "new_chat_member": {"status": "member"},
                },
            },
            monitor,
            tg_bot,
        )
        assert -100900 in monitor.state.telegram_subscribers
        tg_bot.send_message.assert_awaited_with(chat_id=-100900, text=pw.WELCOME_TEXT)

        await pw.handle_telegram_update(
            {
                "update_id": 6,
                "my_chat_member": {
                    "chat": {"id": -100900, "type": "supergroup"},
                    "old_chat_member": {"status": "member"},
                    "new_chat_member": {"status": "kicked"},
                },
            },
            monitor,
            tg_bot,
        )
        assert -100900 not in monitor.state.telegram_subscribers

        # 6. Private chat unblock subscribes without duplicate welcome
        tg_bot.send_message.reset_mock()
        await pw.handle_telegram_update(
            {
                "update_id": 7,
                "my_chat_member": {
                    "chat": {"id": 200, "type": "private"},
                    "old_chat_member": {"status": "kicked"},
                    "new_chat_member": {"status": "member"},
                },
            },
            monitor,
            tg_bot,
        )
        assert 200 in monitor.state.telegram_subscribers
        tg_bot.send_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_telegram_bot_http_client_and_polling_against_mock_server(
        self, tmp_path: Path
    ) -> None:
        calls: list[tuple[str, dict[str, object]]] = []
        sent_messages: list[dict[str, object]] = []
        stop_event = asyncio.Event()

        async def api_handler(request: web.Request) -> web.Response:
            method = request.match_info["method"]
            payload = await request.json()
            calls.append((method, payload))

            if method == "getMe":
                return web.json_response({"ok": True, "result": {"id": 1, "username": "pw_test_bot"}})
            if method in ("deleteWebhook", "setMyCommands"):
                return web.json_response({"ok": True, "result": True})
            if method == "sendMessage":
                sent_messages.append(payload)
                return web.json_response({"ok": True, "result": {"message_id": 10}})
            if method == "getUpdates":
                if payload.get("offset") is None:
                    return web.json_response(
                        {
                            "ok": True,
                            "result": [
                                {
                                    "update_id": 50,
                                    "message": {
                                        "chat": {"id": 777, "type": "private"},
                                        "text": "/start",
                                    },
                                }
                            ],
                        }
                    )
                stop_event.set()
                return web.json_response({"ok": True, "result": []})
            return web.json_response({"ok": False, "error_code": 400, "description": "Unknown method"})

        app = web.Application()
        app.router.add_post("/bot{token}/{method}", api_handler)

        async with TestServer(app) as server:
            base_url = str(server.make_url("")).rstrip("/")
            tg_bot = pw.TelegramBot("secret-token", api_base_url=base_url)
            try:
                me = await tg_bot.get_me()
                assert me["username"] == "pw_test_bot"
                assert tg_bot.username == "pw_test_bot"
                assert await tg_bot.delete_webhook() is True
                assert await tg_bot.set_my_commands(pw.TELEGRAM_COMMANDS) is True

                cfg = _make_config(tmp_path)
                store = pw.StateStore(cfg.state_file)
                monitor = pw.PowerMonitor(cfg, store, pw.BotState(), {"telegram": AsyncMock()})

                await pw.run_telegram_polling(tg_bot, monitor, stop_event, poll_timeout=1)

                assert 777 in monitor.state.telegram_subscribers
                assert sent_messages == [{"chat_id": 777, "text": pw.WELCOME_TEXT}]
                get_updates_offsets = [p.get("offset") for m, p in calls if m == "getUpdates"]
                assert get_updates_offsets == [None, 51]

                with pytest.raises(pw.TelegramApiError, match="Unknown method"):
                    await tg_bot._request("unknownMethod")
            finally:
                await tg_bot.close()

    @pytest.mark.asyncio
    async def test_telegram_polling_fails_fast_on_401_unauthorized(self, tmp_path: Path) -> None:
        async def unauthorized_handler(request: web.Request) -> web.Response:
            return web.json_response(
                {"ok": False, "error_code": 401, "description": "Unauthorized"},
                status=401,
            )

        app = web.Application()
        app.router.add_post("/bot{token}/{method}", unauthorized_handler)

        async with TestServer(app) as server:
            base_url = str(server.make_url("")).rstrip("/")
            tg_bot = pw.TelegramBot("bad-token", api_base_url=base_url)
            try:
                cfg = _make_config(tmp_path)
                monitor = pw.PowerMonitor(cfg, pw.StateStore(cfg.state_file), pw.BotState(), {})
                stop_event = asyncio.Event()
                with pytest.raises(pw.TelegramApiError, match="401"):
                    await pw.run_telegram_polling(tg_bot, monitor, stop_event, poll_timeout=1)
            finally:
                await tg_bot.close()
