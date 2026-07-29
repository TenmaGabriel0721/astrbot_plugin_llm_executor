from types import SimpleNamespace

import pytest

from astrbot.core.message.components import Node, Nodes, Plain, Reply
from astrbot.core.message.message_event_result import MessageEventResult
from astrbot.core.platform.message_type import MessageType
from astrbot.core.star.filter.platform_adapter_type import (
    PlatformAdapterType,
    PlatformAdapterTypeFilter,
)
from data.plugins.astrbot_plugin_llm_executor.main import (
    QQ_OFFICIAL_TEXT_LIMIT,
    BotIdentityEventWrapper,
    LLMExecutorPlugin,
)


class FakeContext:
    def __init__(self, admins_id=None):
        self.admins_id = admins_id or []
        self.requested_umo = None

    def get_config(self, umo=None):
        self.requested_umo = umo
        return {"admins_id": self.admins_id}


class FakeEvent:
    def __init__(self, platform_name="qq_official"):
        self.platform_name = platform_name
        self.platform_id = "official-adapter"
        self.plugins_name = ["target_plugin"]
        self.message_str = "hello"
        self.role = "member"
        self.is_wake = False
        self.is_at_or_wake_command = False
        self._extras = {}
        self.unified_msg_origin = f"{platform_name}:GroupMessage:group-openid"
        self.message_obj = SimpleNamespace(
            sender=SimpleNamespace(user_id="member-openid", nickname="member"),
            raw_message=SimpleNamespace(
                author=SimpleNamespace(
                    id="author-id",
                    member_openid="member-openid",
                    user_openid="user-openid",
                    username="member",
                ),
                group_openid="group-openid",
            ),
            message=[],
            message_str="hello",
        )

    def get_platform_name(self):
        return self.platform_name

    def get_platform_id(self):
        return self.platform_id

    def get_sender_id(self):
        return self.message_obj.sender.user_id

    def get_message_type(self):
        return MessageType.GROUP_MESSAGE

    def is_admin(self):
        return self.role == "admin"


def make_plugin(admins_id=None):
    plugin = object.__new__(LLMExecutorPlugin)
    plugin.context = FakeContext(admins_id)
    plugin.config = {}
    plugin.enabled = True
    plugin.whitelist = []
    plugin.blacklist = []
    plugin.allow_admin_commands = False
    plugin.admin_users = []
    plugin.bot_user_id = "bot_self"
    plugin.bot_user_id_by_platform = {}
    plugin.bot_nickname = "Bot"
    plugin._alias_to_command = {}
    plugin._handler_cache = {}
    return plugin


@pytest.mark.parametrize("platform_name", ["qq_official", "qq_official_webhook"])
def test_official_platform_filters_out_aiocqhttp_only_command(platform_name):
    plugin = make_plugin()
    event = FakeEvent(platform_name)
    handler = SimpleNamespace(
        event_filters=[PlatformAdapterTypeFilter(PlatformAdapterType.AIOCQHTTP)]
    )
    plugin._handler_cache["ban"] = {
        "plugin": "target_plugin",
        "reserved": False,
        "support_platforms": [],
        "is_admin": False,
        "handler": handler,
    }

    allowed, reason = plugin._can_execute("ban", event)

    assert not allowed
    assert "当前平台" in reason


def test_current_profile_plugin_set_is_enforced():
    plugin = make_plugin()
    event = FakeEvent()
    event.plugins_name = ["another_plugin"]
    plugin._handler_cache["daily"] = {
        "plugin": "target_plugin",
        "reserved": False,
        "support_platforms": [],
        "is_admin": False,
        "handler": SimpleNamespace(event_filters=[]),
    }

    allowed, reason = plugin._can_execute("daily", event)

    assert not allowed
    assert "未在当前 Bot 配置中启用" in reason


def test_platform_bot_identity_uses_profile_config_and_keeps_raw_route():
    plugin = make_plugin(admins_id=["official-bot-openid"])
    plugin.bot_user_id_by_platform = {"qq_official": "official-bot-openid"}
    event = FakeEvent()

    bot_user_id = plugin._resolve_bot_user_id(event)
    wrapped = BotIdentityEventWrapper(event, bot_user_id, "Official Bot")

    assert bot_user_id == "official-bot-openid"
    assert plugin._is_bot_framework_admin(event, bot_user_id)
    assert plugin.context.requested_umo == event.unified_msg_origin
    assert wrapped.get_sender_id() == "official-bot-openid"
    assert wrapped.get_sender_name() == "Official Bot"
    assert wrapped.message_obj.sender.user_id == "official-bot-openid"
    assert wrapped.message_obj.raw_message.author.member_openid == "official-bot-openid"
    assert event.message_obj.sender.user_id == "member-openid"
    assert event.message_obj.raw_message.author.member_openid == "member-openid"
    assert event.message_obj.raw_message.group_openid == "group-openid"


def test_official_results_flatten_forward_nodes_drop_reply_and_split_text():
    plugin = make_plugin()
    original_text = "x" * (QQ_OFFICIAL_TEXT_LIMIT * 2 + 201)
    result = MessageEventResult(
        chain=[
            Reply(id="message-id", chain=[Plain(text="quoted")]),
            Nodes(
                nodes=[Node(name="Bot", uin="bot", content=[Plain(text=original_text)])]
            ),
        ]
    )

    prepared = plugin._prepare_results_for_platform([result], "qq_official")

    assert len(prepared) == 3
    assert all(
        not isinstance(comp, (Node, Nodes, Reply))
        for chunk in prepared
        for comp in chunk.chain
    )
    chunk_texts = [
        "".join(comp.text for comp in chunk.chain if isinstance(comp, Plain))
        for chunk in prepared
    ]
    assert all(len(text) <= QQ_OFFICIAL_TEXT_LIMIT for text in chunk_texts)
    assert "".join(chunk_texts) == "Bot:\n" + original_text
    assert "quoted" not in "".join(chunk_texts)


def test_nested_forward_content_is_returned_to_llm():
    plugin = make_plugin()
    result = MessageEventResult(
        chain=[Nodes(nodes=[Node(name="Bot", content=[Plain(text="nested")])])]
    )

    extracted = plugin._extract_content_from_result(result)

    assert extracted["texts"] == ["nested"]
