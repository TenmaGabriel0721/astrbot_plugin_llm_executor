"""Exercise command dialogue and cleanup with the real AstrBot event model."""

import asyncio
import inspect
import json
from types import SimpleNamespace

import pytest

from astrbot.core.message.components import Node, Plain
from astrbot.core.message.message_event_result import CommandResult, MessageEventResult
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, Group, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from data.plugins.astrbot_plugin_llm_executor import main as executor_module


def result_text(result):
    return "".join(part.text for part in result.chain if isinstance(part, Plain))


def response_data(result):
    if isinstance(result, str):
        return json.loads(result)
    return json.loads(result.content[0].text)


@pytest.fixture
def harness(monkeypatch):
    message = AstrBotMessage()
    message.type = MessageType.GROUP_MESSAGE
    message.self_id = "bot-account"
    message.session_id = "group"
    message.message_id = "request"
    message.group = Group(group_id="group", group_name="Test group")
    message.sender = MessageMember(user_id="caller-account", nickname="Caller")
    message.message = [Plain(text="please choose a song")]
    message.message_str = "please choose a song"
    message.raw_message = {"message_id": "request", "group_id": "group"}
    event = AstrMessageEvent(
        message.message_str,
        message,
        PlatformMetadata(name="aiocqhttp", description="Test", id="test-adapter"),
        "group",
    )
    old_result = event.plain_result("unrelated caller output")
    event.set_result(old_result)
    original = {
        "result": old_result,
        "text": event.message_str,
        "message": list(message.message),
        "raw": dict(message.raw_message),
        "role": event.role,
        "stopped": event._force_stopped,
    }

    executor = object.__new__(executor_module.LLMExecutorPlugin)
    executor.context = SimpleNamespace(
        get_config=lambda umo=None: {"admins_id": ["bot-account"]}
    )
    executor.config = {}
    executor.enabled = True
    executor.whitelist = []
    executor.blacklist = []
    executor.admin_users = []
    executor.allow_admin_commands = False
    executor.bot_user_id = "bot-account"
    executor.bot_user_id_by_platform = {}
    executor.bot_nickname = "Bot"
    executor.enable_forward = False
    executor.forward_threshold = 1500
    executor._alias_to_command = {}
    target = object()
    monkeypatch.setattr(executor, "_get_plugin_instance", lambda module_path: target)
    state = SimpleNamespace(
        executor=executor,
        event=event,
        original=original,
        sent=[],
        opened_handlers=[],
    )

    async def legacy_call_handler(command_event, handler, *args, **kwargs):
        # Older AstrBot delegates generators without closing them on early exit.
        ready = handler(command_event, *args, **kwargs)
        if inspect.isasyncgen(ready):
            # A retained reference prevents GC from hiding missing explicit cleanup.
            state.opened_handlers.append(ready)
            async for result in ready:
                if isinstance(result, (MessageEventResult, CommandResult)):
                    command_event.set_result(result)
                    yield None
                else:
                    yield result
        elif inspect.isawaitable(ready):
            result = await ready
            if isinstance(result, (MessageEventResult, CommandResult)):
                command_event.set_result(result)
                yield None
            else:
                yield result

    monkeypatch.setattr(executor_module, "call_handler", legacy_call_handler)
    return state


def install_handler(harness, handler):
    harness.executor._handler_cache = {
        "choose": {
            "plugin": "test_plugin",
            "reserved": False,
            "support_platforms": [],
            "is_admin": False,
            "handler": SimpleNamespace(handler=handler, event_filters=[]),
            "module_path": "test_plugin",
        }
    }


def assert_original_event_restored(harness):
    event, original = harness.event, harness.original
    assert event.message_str == event.message_obj.message_str == original["text"]
    assert event.message_obj.message == original["message"]
    assert event.message_obj.raw_message == original["raw"]
    assert event.get_sender_id() == "caller-account"
    assert event.role == original["role"]
    assert event._force_stopped == original["stopped"]
    assert event.get_result() is original["result"]


@pytest.mark.asyncio
@pytest.mark.parametrize("as_bot", [False, True])
@pytest.mark.parametrize("original_stopped", [False, True])
async def test_choice_prompt_is_sent_before_handler_waits_for_choice(
    harness, as_bot, original_stopped
):
    choice = asyncio.Event()
    order = []
    harness.event._force_stopped = original_stopped
    harness.original["stopped"] = original_stopped

    async def handler(event):
        assert event.get_result() is None
        assert event._force_stopped is False
        yield event.plain_result("choose one")
        order.append("wait for choice")
        await asyncio.wait_for(choice.wait(), timeout=0.5)
        yield event.plain_result("song selected")

    async def send(result):
        text = result_text(result)
        harness.sent.append(text)
        order.append(text)
        if text == "choose one":
            choice.set()

    harness.event.send = send
    install_handler(harness, handler)
    result = await asyncio.wait_for(
        harness.executor.execute_command(
            harness.event, command="choose", as_bot=as_bot
        ),
        timeout=1,
    )

    assert response_data(result)["success"] is True
    assert order == ["choose one", "wait for choice", "song selected"]
    assert harness.sent == ["choose one", "song selected"]
    assert "unrelated caller output" not in response_data(result)["result"]
    assert_original_event_restored(harness)


@pytest.mark.asyncio
@pytest.mark.parametrize("return_string", [False, True])
async def test_coroutine_commands_keep_standard_result_dispatch(harness, return_string):
    called = []

    async def handler(event):
        called.append(event.message_str)
        return "ready" if return_string else event.plain_result("ready")

    async def send(result):
        harness.sent.append(result_text(result))

    harness.event.send = send
    install_handler(harness, handler)
    result = await harness.executor.execute_command(harness.event, command="choose")

    assert response_data(result)["success"] is True
    assert called == ["/choose"]
    assert harness.sent == ["ready"]
    assert response_data(result)["result"] == "ready"
    assert_original_event_restored(harness)


@pytest.mark.asyncio
async def test_new_filter_stop_state_is_visible_to_command_and_caller_is_restored(
    harness,
):
    observed = []

    class StopAfterCommandFilter:
        def filter(self, event, cfg):
            assert event._force_stopped is False
            event.stop_event()
            return True

    async def handler(event):
        observed.append(event._force_stopped)
        return event.plain_result("ready")

    async def send(result):
        harness.sent.append(result_text(result))

    harness.event._force_stopped = True
    harness.original["stopped"] = True
    harness.event.send = send
    install_handler(harness, handler)
    harness.executor._handler_cache["choose"]["handler"].event_filters.append(
        StopAfterCommandFilter()
    )
    result = await harness.executor.execute_command(harness.event, command="choose")

    assert response_data(result)["success"] is True
    assert observed == [True]
    assert harness.sent == ["ready"]
    assert_original_event_restored(harness)


@pytest.mark.asyncio
@pytest.mark.parametrize("as_bot", [False, True])
async def test_send_failure_closes_handler_before_restoring_event(harness, as_bot):
    cleanup = []
    resumed = []

    async def handler(event):
        try:
            event.stop_event()
            yield event.plain_result("choose one")
            resumed.append(True)
        finally:
            cleanup.append((event.message_str, event.get_sender_id(), event.role))

    async def send(result):
        raise RuntimeError("transport unavailable")

    harness.event.send = send
    install_handler(harness, handler)
    result = await harness.executor.execute_command(
        harness.event, command="choose", as_bot=as_bot
    )

    assert response_data(result)["success"] is False
    assert "transport unavailable" in response_data(result)["error"]
    assert resumed == []
    assert cleanup == [
        (
            "/choose",
            "bot-account" if as_bot else "caller-account",
            "admin" if as_bot else "member",
        )
    ]
    assert harness.opened_handlers[0].ag_frame is None
    assert_original_event_restored(harness)


@pytest.mark.asyncio
@pytest.mark.parametrize("as_bot", [False, True])
async def test_cancellation_during_send_closes_handler_before_restoring_event(
    harness, as_bot
):
    send_started = asyncio.Event()
    cleanup = []

    async def handler(event):
        try:
            event.stop_event()
            yield event.plain_result("choose one")
            await asyncio.Event().wait()
        finally:
            cleanup.append((event.message_str, event.get_sender_id(), event.role))

    async def send(result):
        send_started.set()
        await asyncio.Event().wait()

    harness.event.send = send
    install_handler(harness, handler)
    task = asyncio.create_task(
        harness.executor.execute_command(harness.event, command="choose", as_bot=as_bot)
    )
    await asyncio.wait_for(send_started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert cleanup == [
        (
            "/choose",
            "bot-account" if as_bot else "caller-account",
            "admin" if as_bot else "member",
        )
    ]
    assert harness.opened_handlers[0].ag_frame is None
    assert_original_event_restored(harness)


@pytest.mark.asyncio
async def test_handler_exception_preserves_already_sent_prompt_and_original_state(
    harness,
):
    cleanup = []

    async def handler(event):
        try:
            yield event.plain_result("choose one")
            event.stop_event()
            raise RuntimeError("selection failed")
        finally:
            cleanup.append(event.message_str)

    async def send(result):
        harness.sent.append(result_text(result))

    harness.event.send = send
    install_handler(harness, handler)
    result = await harness.executor.execute_command(harness.event, command="choose")

    assert response_data(result)["success"] is False
    assert "selection failed" in response_data(result)["error"]
    assert harness.sent == ["choose one"]
    assert cleanup == ["/choose"]
    assert_original_event_restored(harness)


@pytest.mark.asyncio
@pytest.mark.parametrize("forward_fails", [False, True])
async def test_onebot_forward_threshold_applies_to_each_output_and_falls_back(
    harness, forward_fails
):
    harness.executor.enable_forward = True
    harness.executor.forward_threshold = 10
    outputs = ["short-one", "short-two", "long-" + "x" * 20, "done"]
    attempts = []

    async def handler(event):
        for index, text in enumerate(outputs):
            yield event.plain_result(text)
            assert harness.sent == outputs[: index + 1]

    async def send(result):
        node = next((part for part in result.chain if isinstance(part, Node)), None)
        if node is not None:
            text = result_text(SimpleNamespace(chain=node.content))
            attempts.append(("forward", text))
            if forward_fails:
                raise RuntimeError("forward transport unavailable")
        else:
            text = result_text(result)
            attempts.append(("normal", text))
        harness.sent.append(text)

    harness.event.send = send
    install_handler(harness, handler)
    result = await harness.executor.execute_command(harness.event, command="choose")

    expected = [
        ("normal", outputs[0]),
        ("normal", outputs[1]),
        ("forward", outputs[2]),
    ]
    if forward_fails:
        expected.append(("normal", outputs[2]))
    expected.append(("normal", outputs[3]))
    response = response_data(result)
    assert response["success"] is True
    assert attempts == expected
    assert harness.sent == outputs
    assert response["result"] == "\n".join(outputs)
    assert ("send_warning" in response) is forward_fails
    if forward_fails:
        assert "forward transport unavailable" in response["send_warning"]
    assert_original_event_restored(harness)


@pytest.mark.asyncio
@pytest.mark.parametrize("platform_name", ["qq_official", "qq_official_webhook"])
async def test_official_long_prompt_sends_all_chunks_before_waiting_for_choice(
    harness, platform_name
):
    harness.event.platform_meta = PlatformMetadata(
        name=platform_name, description="Test", id="test-adapter"
    )
    harness.executor.enable_forward = True
    harness.executor.forward_threshold = 10
    choice = asyncio.Event()
    prompt = (
        "song selection\n"
        + "x" * (executor_module.QQ_OFFICIAL_TEXT_LIMIT * 2 + 111)
        + "\nselect one"
    )
    order = []

    async def handler(event):
        yield event.plain_result(prompt)
        order.append("wait for choice")
        await asyncio.wait_for(choice.wait(), timeout=0.5)
        yield event.plain_result("song selected")

    async def send(result):
        assert all(not isinstance(part, Node) for part in result.chain)
        text = result_text(result)
        assert len(text) <= executor_module.QQ_OFFICIAL_TEXT_LIMIT
        harness.sent.append(text)
        order.append(text)
        if "".join(harness.sent) == prompt:
            choice.set()

    harness.event.send = send
    install_handler(harness, handler)
    result = await asyncio.wait_for(
        harness.executor.execute_command(harness.event, command="choose"), timeout=1
    )

    chunks = harness.sent[:-1]
    assert response_data(result)["success"] is True
    assert len(chunks) >= 3
    assert "".join(chunks) == prompt
    assert harness.sent[-1] == "song selected"
    assert order == [*chunks, "wait for choice", "song selected"]
    assert_original_event_restored(harness)
