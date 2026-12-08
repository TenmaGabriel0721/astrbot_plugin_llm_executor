import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.message.components import At, Plain
from astrbot.core.message.message_event_result import MessageEventResult
from astrbot.core.platform.astrbot_message import AstrBotMessage, Group, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.custom_filter import CustomFilter
from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter
from astrbot.core.star.star_handler import EventType, StarHandlerMetadata
from data.plugins.astrbot_plugin_llm_executor import main as plugin_module

EXECUTION_KEY = "llm_executor_command_execution"


@pytest.fixture(scope="module")
def executor_module():
    return plugin_module


@pytest.fixture
def harness(monkeypatch, executor_module):
    class Target:
        calls = []

        async def run(self, event, amount: int):
            self.calls.append(
                (event.get_sender_id(), amount, event.get_extra(EXECUTION_KEY))
            )
            event.stop_event()
            yield event.plain_result(f"processed {amount}")

    class ActivationGate(CustomFilter):
        def __init__(self):
            super().__init__(raise_error=False)
            self.seen = []

        def filter(self, event, cfg):
            marker = event.get_extra(EXECUTION_KEY)
            self.seen.append(marker)
            return marker is True

    target = Target()
    target.calls = []
    handler = StarHandlerMetadata(
        event_type=EventType.AdapterMessageEvent,
        handler_full_name="test_scope_run",
        handler_name="run",
        handler_module_path="test_scope_target",
        handler=Target.run,
        event_filters=[],
    )
    command = CommandFilter("run", handler_md=handler)
    gate = ActivationGate()
    command.add_custom_filter(gate)
    handler.event_filters = [command]
    handler.handler = target.run
    executor = object.__new__(executor_module.LLMExecutorPlugin)
    executor.context = SimpleNamespace(
        get_config=lambda umo=None: {
            "admins_id": ["request-user", "bot-user"],
            "wake_prefix": ["~"],
        }
    )
    executor.config = {}
    executor.enabled = True
    executor.whitelist = []
    executor.blacklist = []
    executor.admin_users = []
    executor.allow_admin_commands = False
    executor.bot_user_id = "bot-user"
    executor.bot_user_id_by_platform = {}
    executor.bot_nickname = "Bot"
    executor.enable_forward = False
    executor.forward_threshold = 1500
    executor._alias_to_command = {}
    info = {
        "plugin": "test_scope_target",
        "reserved": False,
        "support_platforms": ["aiocqhttp"],
        "is_admin": False,
        "handler": handler,
        "module_path": handler.handler_module_path,
    }
    executor._handler_cache = {"run": info}
    monkeypatch.setattr(executor, "_get_plugin_instance", lambda module_path: target)
    return SimpleNamespace(
        executor=executor,
        target=target,
        handler=handler,
        command=command,
        gate=gate,
        info=info,
    )


def make_event(caller_stopped=False):
    message = AstrBotMessage()
    message.type = MessageType.GROUP_MESSAGE
    message.self_id = "bot-user"
    message.session_id = "source-group"
    message.message_id = "test-message"
    message.group = Group(group_id="source-group")
    message.sender = MessageMember(user_id="request-user", nickname="User")
    message.message = [At(qq="bot-user"), Plain(text="please run it")]
    message.message_str = "please run it"
    message.raw_message = {}
    event = AiocqhttpMessageEvent(
        message.message_str,
        message,
        PlatformMetadata(name="aiocqhttp", description="Test", id="test-adapter"),
        "source-group",
        None,
    )
    event.role = "member"
    event.plugins_name = None
    event.send = AsyncMock()
    event.set_result(MessageEventResult().message("caller result"))
    if caller_stopped:
        event.stop_event()
    return event


def response_of(result):
    if isinstance(result, str):
        return json.loads(result)
    return json.loads(result.content[0].text)


@pytest.mark.asyncio
@pytest.mark.parametrize("as_bot", [False, True])
@pytest.mark.parametrize("caller_stopped", [False, True])
async def test_marker_scope_and_caller_result_restore(harness, as_bot, caller_stopped):
    event = make_event(caller_stopped)
    original_result = event.get_result()
    original_text = event.message_str
    event.set_extra(EXECUTION_KEY, False)

    response = response_of(
        await harness.executor.execute_command(
            event, command="run", args="7", as_bot=as_bot
        )
    )

    assert response["success"] is True
    assert harness.gate.seen == [True]
    assert harness.target.calls == [
        ("bot-user" if as_bot else "request-user", 7, False)
    ]
    event.send.assert_awaited_once()
    assert event.get_extra(EXECUTION_KEY) is False
    assert event.get_result() is original_result
    assert original_result.is_stopped() is caller_stopped
    assert event.is_stopped() is caller_stopped
    assert event.message_str == event.message_obj.message_str == original_text


@pytest.mark.parametrize("marker", [None, False, 1, "true"])
def test_normal_incoming_messages_do_not_get_executor_activation(harness, marker):
    event = make_event()
    if marker is not None:
        event.set_extra(EXECUTION_KEY, marker)
    assert harness.command.custom_filter_ok(event, {}) is False


@pytest.mark.asyncio
async def test_new_execution_marker_is_removed_after_success(harness):
    event = make_event()
    original_result = event.get_result()

    response = response_of(
        await harness.executor.execute_command(event, command="run", args="7")
    )

    assert response["success"] is True
    assert harness.gate.seen == [True]
    assert harness.target.calls == [("request-user", 7, None)]
    assert EXECUTION_KEY not in event._extras
    assert event.get_result() is original_result
    assert not event.is_stopped()


@pytest.mark.asyncio
@pytest.mark.parametrize("as_bot", [False, True])
async def test_admin_rejection_happens_before_execution_scope(harness, as_bot):
    event = make_event()
    harness.info["is_admin"] = True
    harness.handler.event_filters.append(PermissionTypeFilter(PermissionType.ADMIN))
    harness.executor.context.get_config = lambda umo=None: {"admins_id": []}

    response = response_of(
        await harness.executor.execute_command(
            event, command="run", args="7", as_bot=as_bot
        )
    )

    assert response["success"] is False
    assert "管理员权限" in response["error"]
    assert harness.gate.seen == []
    assert harness.target.calls == []
    assert EXECUTION_KEY not in event._extras
    event.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_platform_rejection_happens_before_execution_scope(harness):
    event = make_event()
    harness.info["support_platforms"] = ["qq_official"]

    response = response_of(
        await harness.executor.execute_command(event, command="run", args="7")
    )

    assert response["success"] is False
    assert "不兼容当前平台" in response["error"]
    assert harness.gate.seen == []
    assert harness.target.calls == []
    assert EXECUTION_KEY not in event._extras
    event.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("raise_error", [False, True])
@pytest.mark.parametrize("caller_stopped", [False, True])
async def test_rejecting_filter_cannot_mutate_caller_stop_result(
    harness, raise_error, caller_stopped
):
    class RejectFilter:
        def filter(self, event, cfg):
            assert event.get_extra(EXECUTION_KEY) is True
            event.stop_event()
            if raise_error:
                raise ValueError("rejected")
            return False

    event = make_event(caller_stopped)
    original_result = event.get_result()
    event.set_extra(EXECUTION_KEY, False)
    harness.handler.event_filters.append(RejectFilter())

    response = response_of(
        await harness.executor.execute_command(event, command="run", args="7")
    )

    assert response["success"] is False
    assert harness.gate.seen == [True]
    assert harness.target.calls == []
    assert event.get_extra(EXECUTION_KEY) is False
    assert event.get_result() is original_result
    assert original_result.is_stopped() is caller_stopped
    assert event.is_stopped() is caller_stopped
    event.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_command_parameters_are_still_validated(harness):
    event = make_event()
    event.set_extra(EXECUTION_KEY, False)

    response = response_of(
        await harness.executor.execute_command(
            event, command="run", args="not-an-integer"
        )
    )

    assert response["success"] is False
    assert harness.gate.seen == [True]
    assert harness.target.calls == []
    assert event.get_extra(EXECUTION_KEY) is False
    assert not event.is_stopped()
    event.send.assert_not_awaited()
