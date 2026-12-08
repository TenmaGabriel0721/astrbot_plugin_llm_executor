import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.message.components import At, Plain, Reply
from astrbot.core.platform.astrbot_message import (
    AstrBotMessage,
    Group,
    MessageMember,
)
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter
from astrbot.core.star.star_handler import EventType, StarHandlerMetadata
from data.plugins.astrbot_plugin_llm_executor.main import LLMExecutorPlugin

soft_whitelist = pytest.importorskip("data.plugins.astrbot_plugin_soft_whitelist.main")
split_wake = pytest.importorskip("data.plugins.astrbot_plugin_split_wake_prefix.main")
SoftWhitelist = soft_whitelist.SoftWhitelist
SplitWakePrefixPlugin = split_wake.SplitWakePrefixPlugin
if not hasattr(SplitWakePrefixPlugin, "_install_command_gates") or not hasattr(
    split_wake, "COMMAND_BYPASS_EXTRA_KEY"
):
    pytest.skip(
        "Requires Split Wake Prefix with command activation gates",
        allow_module_level=True,
    )
COMMAND_BYPASS_EXTRA_KEY = split_wake.COMMAND_BYPASS_EXTRA_KEY


EXECUTION_KEY = "llm_executor_command_execution"


class MemoryConfig(dict):
    def save_config(self):
        self.saved = True


@pytest.fixture
def harness(monkeypatch):
    context = SimpleNamespace(
        get_config=lambda umo=None: {
            "admins_id": ["request-user", "bot-user"],
            "wake_prefix": ["~"],
        }
    )
    target = object.__new__(SoftWhitelist)
    target.config = MemoryConfig(group_whitelist=[])
    handler = StarHandlerMetadata(
        event_type=EventType.AdapterMessageEvent,
        handler_full_name="test_add_group_white",
        handler_name="add_group_white",
        handler_module_path=SoftWhitelist.__module__,
        handler=SoftWhitelist.add_group_white,
        event_filters=[],
    )
    command_filter = CommandFilter("加群白", handler_md=handler)
    handler.event_filters = [
        command_filter,
        PermissionTypeFilter(PermissionType.ADMIN),
    ]
    handler.handler = target.add_group_white

    executor = object.__new__(LLMExecutorPlugin)
    executor.context = context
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
    executor._handler_cache = {
        "加群白": {
            "plugin": "astrbot_plugin_soft_whitelist",
            "reserved": False,
            "support_platforms": ["aiocqhttp"],
            "is_admin": True,
            "handler": handler,
            "module_path": handler.handler_module_path,
        }
    }
    monkeypatch.setattr(executor, "_get_plugin_instance", lambda module_path: target)

    split_wake = object.__new__(SplitWakePrefixPlugin)
    split_wake.context = context
    split_wake.config = {"disable_at_command_trigger": True}
    split_wake._terminating = False
    monkeypatch.setattr(
        SplitWakePrefixPlugin,
        "_is_enabled_for_event",
        staticmethod(lambda event: True),
    )
    split_wake._install_command_gates([handler])
    return SimpleNamespace(
        executor=executor,
        target=target,
        handler=handler,
        command_filter=command_filter,
        split_wake=split_wake,
    )


def make_event(trigger):
    text = "把 target-group 加入白名单"
    message = AstrBotMessage()
    message.type = MessageType.GROUP_MESSAGE
    message.self_id = "bot-user"
    message.session_id = "source-group"
    message.message_id = "test-message"
    message.group = Group(group_id="source-group")
    message.sender = MessageMember(user_id="request-user", nickname="User")
    component = (
        At(qq="bot-user")
        if trigger == "at"
        else Reply(id="previous-message", sender_id="bot-user")
    )
    message.message = [component, Plain(text=text)]
    message.message_str = text
    message.raw_message = {
        "post_type": "message",
        "message_type": "group",
        "group_id": "source-group",
        "user_id": "request-user",
    }
    event = AiocqhttpMessageEvent(
        text,
        message,
        PlatformMetadata(name="aiocqhttp", description="Test", id="test-adapter"),
        "source-group",
        None,
    )
    event.role = "admin"
    event.plugins_name = None
    event.send = AsyncMock()
    event.set_extra(
        COMMAND_BYPASS_EXTRA_KEY,
        {
            "reason": "direct_at_command"
            if trigger == "at"
            else "reply_without_prefix_command"
        },
    )
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["at", "reply"])
@pytest.mark.parametrize("as_bot", [False, True])
async def test_whitelist_command_executes_after_at_or_reply(harness, trigger, as_bot):
    event = make_event(trigger)
    original_text = event.message_str
    original_messages = list(event.message_obj.message)
    original_bypass = event.get_extra(COMMAND_BYPASS_EXTRA_KEY)

    result = await harness.executor.execute_command(
        event, command="加群白", args="target-group", as_bot=as_bot
    )
    response = json.loads(result.content[0].text)

    assert response["success"] is True, response
    assert response["executed_as"] == ("bot" if as_bot else "user")
    assert harness.target.config["group_whitelist"] == ["target-group"]
    event.send.assert_awaited_once()
    assert event.message_str == event.message_obj.message_str == original_text
    assert event.message_obj.message == original_messages
    assert event.get_sender_id() == "request-user"
    assert event.role == "admin"
    assert event.get_extra(COMMAND_BYPASS_EXTRA_KEY) == original_bypass
    assert EXECUTION_KEY not in event._extras


@pytest.mark.parametrize("trigger", ["at", "reply"])
def test_incoming_at_and_reply_still_cannot_activate_commands(harness, trigger):
    event = make_event(trigger)
    event.is_at_or_wake_command = True

    assert harness.command_filter.custom_filter_ok(event, {}) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("as_bot", [False, True])
async def test_executor_still_rejects_identity_without_admin_permission(
    harness, as_bot
):
    event = make_event("at")
    event.role = "member"
    harness.executor.context.get_config = lambda umo=None: {"admins_id": []}

    response = json.loads(
        await harness.executor.execute_command(
            event, command="加群白", args="target-group", as_bot=as_bot
        )
    )

    assert response["success"] is False
    assert "需要管理员权限" in response["error"]
    assert harness.target.config["group_whitelist"] == []
    event.send.assert_not_awaited()
    assert EXECUTION_KEY not in event._extras


@pytest.mark.asyncio
@pytest.mark.parametrize("raise_error", [False, True])
async def test_other_filters_still_enforce_policy_and_restore_execution_scope(
    harness, raise_error
):
    class DenyFilter:
        checked = False

        def filter(self, event, cfg):
            self.checked = True
            assert event.get_extra(EXECUTION_KEY) is True
            if raise_error:
                raise ValueError("test rejection")
            return False

    deny_filter = DenyFilter()
    harness.handler.event_filters.append(deny_filter)
    event = make_event("reply")
    event.set_extra(EXECUTION_KEY, False)

    response = json.loads(
        await harness.executor.execute_command(
            event, command="加群白", args="target-group", as_bot=True
        )
    )

    assert response["success"] is False
    assert deny_filter.checked is True
    assert harness.target.config["group_whitelist"] == []
    event.send.assert_not_awaited()
    assert event.get_extra(EXECUTION_KEY) is False
