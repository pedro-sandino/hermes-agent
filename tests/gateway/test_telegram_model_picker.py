"""Tests for Telegram model picker thread fallback."""

import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


def _ensure_telegram_mock():
    if "telegram" in sys.modules and hasattr(sys.modules["telegram"], "__file__"):
        return

    mod = MagicMock()
    mod.ext.ContextTypes.DEFAULT_TYPE = type(None)
    mod.constants.ParseMode.MARKDOWN = "Markdown"
    mod.constants.ParseMode.MARKDOWN_V2 = "MarkdownV2"
    mod.constants.ParseMode.HTML = "HTML"
    mod.constants.ChatType.PRIVATE = "private"
    mod.constants.ChatType.GROUP = "group"
    mod.constants.ChatType.SUPERGROUP = "supergroup"
    mod.constants.ChatType.CHANNEL = "channel"
    mod.error.NetworkError = type("NetworkError", (OSError,), {})
    mod.error.TimedOut = type("TimedOut", (OSError,), {})
    mod.error.BadRequest = type("BadRequest", (Exception,), {})

    for name in ("telegram", "telegram.ext", "telegram.constants", "telegram.request"):
        sys.modules.setdefault(name, mod)
    sys.modules.setdefault("telegram.error", mod.error)


_ensure_telegram_mock()

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.run import GatewayRunner
from plugins.platforms.telegram.adapter import TelegramAdapter


def _make_adapter(*, platform_extra=None):
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    adapter._bot = AsyncMock()
    adapter._app = MagicMock()
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(
        platforms={
            Platform.TELEGRAM: PlatformConfig(
                enabled=True,
                token="test-token",
                extra=platform_extra or {},
            )
        }
    )
    runner._is_user_authorized = lambda _source: True
    adapter.set_message_handler(runner._handle_message)
    adapter.set_authorization_check(runner._make_adapter_auth_check(Platform.TELEGRAM))
    adapter.set_slash_access_check(runner._check_slash_access)
    return adapter


def _query(*, user_id=111, data="mb", chat_type="group"):
    query = SimpleNamespace(
        data=data,
        message=SimpleNamespace(
            chat_id=12345,
            chat=SimpleNamespace(type=chat_type),
            message_thread_id=None,
        ),
        from_user=(
            SimpleNamespace(
                id=user_id,
                username="alice",
                full_name="Alice Example",
                first_name="Alice",
            )
            if user_id is not None
            else None
        ),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    return query


class TestTelegramModelPicker:
    @pytest.mark.asyncio
    async def test_send_model_picker_escapes_dynamic_provider_label(self):
        adapter = _make_adapter()
        sent = {}

        async def mock_send_message(**kwargs):
            sent.update(kwargs)
            return SimpleNamespace(message_id=101)

        adapter._bot.send_message = AsyncMock(side_effect=mock_send_message)

        result = await adapter.send_model_picker(
            chat_id="12345",
            providers=[
                {"slug": "provider_one", "name": "Provider One", "total_models": 1, "is_current": True}
            ],
            current_model="model_1",
            current_provider="provider_one",
            session_key="s",
            on_model_selected=AsyncMock(),
            metadata={"thread_id": "99999"},
        )

        assert result.success is True
        assert "MARKDOWN_V2" in repr(sent["parse_mode"])
        assert "provider\\_one" in sent["text"]
        assert "`model_1`" in sent["text"]

    @pytest.mark.asyncio
    async def test_back_button_escapes_dynamic_provider_label(self):
        adapter = _make_adapter()
        adapter._model_picker_state["12345"] = {
            "providers": [{"slug": "provider_one", "name": "Provider One", "total_models": 1, "is_current": True}],
            "current_model": "model_1",
            "current_provider": "provider_one",
            "session_key": "s",
            "on_model_selected": AsyncMock(),
            "msg_id": 42,
        }

        query = _query()

        await adapter._handle_model_picker_callback(query, "mb", "12345")

        edit_kwargs = query.edit_message_text.call_args[1]
        assert "MARKDOWN_V2" in repr(edit_kwargs["parse_mode"])
        assert "provider\\_one" in edit_kwargs["text"]
        assert "`model_1`" in edit_kwargs["text"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("user_id", [222, None], ids=["non-admin", "missing-actor"])
    async def test_model_picker_callback_denies_before_navigation_or_selection(
        self, user_id
    ):
        adapter = _make_adapter(
            platform_extra={
                "group_allow_admin_from": ["111"],
                "group_user_allowed_commands": [],
            }
        )
        selected = AsyncMock(return_value="switched")
        adapter._model_picker_state["12345"] = {
            "providers": [
                {"slug": "openrouter", "name": "OpenRouter", "models": ["gpt-x"]}
            ],
            "current_model": "old",
            "current_provider": "openrouter",
            "session_key": "agent:main:telegram:group:12345",
            "on_model_selected": selected,
            "msg_id": 42,
        }
        query = _query(user_id=user_id, data="mp:openrouter")

        await adapter._handle_callback_query(
            SimpleNamespace(callback_query=query), SimpleNamespace()
        )

        selected.assert_not_awaited()
        query.edit_message_text.assert_not_awaited()
        assert "not authorized" in query.answer.await_args.kwargs["text"]

    def test_model_picker_callback_checks_actor_auth_before_slash_policy(self):
        adapter = _make_adapter(
            platform_extra={
                "group_allow_admin_from": ["111"],
                "group_user_allowed_commands": [],
            }
        )
        slash_check = MagicMock(return_value=None)
        adapter.set_authorization_check(lambda *_args: False)
        adapter.set_slash_access_check(slash_check)

        assert adapter._is_model_picker_callback_authorized(_query(user_id=222)) is False
        slash_check.assert_not_called()

    def test_model_picker_callback_fails_closed_without_slash_policy_checker(self):
        adapter = _make_adapter()
        adapter.set_slash_access_check(None)

        assert adapter._is_model_picker_callback_authorized(_query(user_id=111)) is False

    @pytest.mark.parametrize(
        ("chat_type", "thread_id"),
        [("private", None), ("group", None), ("supergroup", "77")],
        ids=["dm", "group", "topic"],
    )
    def test_primary_multiplex_production_shape_authorizes_all_telegram_surfaces(
        self, monkeypatch, chat_type, thread_id
    ):
        import gateway.run as gateway_run

        adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
        runner = object.__new__(GatewayRunner)
        runner.config = GatewayConfig(
            multiplex_profiles=True,
            platforms={
                Platform.TELEGRAM: PlatformConfig(
                    enabled=True,
                    token="test-token",
                    extra={
                        "allow_admin_from": ["111"],
                        "group_allow_admin_from": ["111"],
                    },
                )
            },
        )
        runner._is_user_authorized = lambda _source: True
        entered = []

        @contextmanager
        def fake_scope(home):
            entered.append(Path(home))
            yield

        monkeypatch.setattr(gateway_run, "_profile_runtime_scope", fake_scope)
        monkeypatch.setattr(gateway_run, "get_hermes_home", lambda: "/profiles/default")
        handler = runner._make_default_profile_message_handler()
        adapter.set_message_handler(handler)
        adapter.set_authorization_check(runner._make_adapter_auth_check(Platform.TELEGRAM))
        adapter.set_slash_access_check(runner._primary_slash_access_check())
        query = _query(user_id=111, chat_type=chat_type)
        query.message.message_thread_id = thread_id

        assert getattr(handler, "__self__", None) is None
        assert adapter._is_model_picker_callback_authorized(query) is True
        assert entered == [Path("/profiles/default")]

    def test_secondary_multiplex_configuration_uses_profile_policy_and_scope(
        self, monkeypatch
    ):
        import gateway.run as gateway_run

        adapter = TelegramAdapter(PlatformConfig(enabled=True, token="secondary-token"))
        runner = object.__new__(GatewayRunner)
        runner.config = GatewayConfig(
            multiplex_profiles=True,
            platforms={
                Platform.TELEGRAM: PlatformConfig(
                    enabled=True,
                    token="primary-token",
                    extra={"group_allow_admin_from": ["999"]},
                )
            },
        )
        runner.session_store = MagicMock()
        runner._busy_text_mode = "interrupt"
        runner._is_user_authorized = lambda _source: True
        secondary_config = GatewayConfig(
            multiplex_profiles=True,
            platforms={
                Platform.TELEGRAM: PlatformConfig(
                    enabled=True,
                    token="secondary-token",
                    extra={"group_allow_admin_from": ["111"]},
                )
            },
        )
        entered = []

        @contextmanager
        def fake_scope(home):
            entered.append(Path(home))
            yield

        monkeypatch.setattr(gateway_run, "_profile_runtime_scope", fake_scope)
        monkeypatch.setattr(
            "hermes_cli.profiles.get_profile_dir",
            lambda profile: Path("/profiles") / profile,
        )

        runner._configure_profile_adapter(
            adapter,
            "reviewer",
            Platform.TELEGRAM,
            gateway_config=secondary_config,
        )

        assert getattr(adapter._message_handler, "__self__", None) is None
        assert adapter._is_model_picker_callback_authorized(_query(user_id=111)) is True
        assert entered == [Path("/profiles/reviewer")]

    @pytest.mark.asyncio
    async def test_authorized_model_picker_callback_applies_model_slash_policy(
        self, monkeypatch
    ):
        adapter = _make_adapter(
            platform_extra={
                "group_allow_admin_from": ["111"],
                "group_user_allowed_commands": [],
            }
        )
        selected = AsyncMock(return_value="Model switched")
        shared_key = "agent:main:telegram:group:12345"
        adapter._model_picker_state["12345"] = {
            "providers": [
                {"slug": "openrouter", "name": "OpenRouter", "models": ["gpt-x"]}
            ],
            "selected_provider": "openrouter",
            "selected_provider_name": "OpenRouter",
            "model_list": ["gpt-x"],
            "current_model": "old",
            "current_provider": "openrouter",
            "session_key": shared_key,
            "on_model_selected": selected,
            "msg_id": 42,
        }
        monkeypatch.setattr(
            "hermes_cli.model_selection_guards.combined_selection_warning",
            lambda *_args, **_kwargs: None,
        )
        query = _query(user_id=111, data="mm:0")

        await adapter._handle_callback_query(
            SimpleNamespace(callback_query=query), SimpleNamespace()
        )

        selected.assert_awaited_once_with("12345", "gpt-x", "openrouter")
        assert "12345" not in adapter._model_picker_state


