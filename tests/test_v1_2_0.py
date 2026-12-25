"""v1.2.0: stable tool turns and 710020702 stream-error recovery."""
from __future__ import annotations

import json
import time

import pytest

from doubao_work2api.accounts import Account, AccountPool
from doubao_work2api.errors import UpstreamError
from doubao_work2api.models import ChatCompletionRequest
from doubao_work2api.routing import RoutingPolicy
from doubao_work2api.service import ChatService

TOOLS = [{
    "type": "function",
    "function": {
        "name": "terminal",
        "description": "Run a shell command",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
    },
}]


def make_service(tmp_path, transport, *, native_sessions=False):
    pool = AccountPool(tmp_path / "accounts", account_max_concurrent=1)
    pool._accounts = [Account(
        id="one", cookies={"sessionid": "x"}, device_id="d", web_id="w",
    )]
    service = ChatService(
        pool, transport, model_key="unused", app_id="582478",
        workspace_root=tmp_path / "work",
    )
    service.routing.configure({"native_sessions": native_sessions})
    return service, pool


class ScriptedTransport:
    """Each script item is either an exception or a list of SSE events."""

    def __init__(self, script):
        self.script = list(script)
        self.payloads = []
        self.calls = 0

    async def stream(self, account, payload):
        self.calls += 1
        self.payloads.append(json.loads(json.dumps(payload)))
        item = self.script[min(self.calls - 1, len(self.script) - 1)]
        if isinstance(item, Exception):
            raise item
            yield  # pragma: no cover
        for event in item:
            if isinstance(event, Exception):
                raise event
            yield event


def ok_events(text="OK", conv="conv-new", section="sec-new"):
    return [
        {"_event": "SSE_ACK", "ack_client_meta": {"conversation_id": conv, "section_id": section}},
        {"_event": "CHUNK_DELTA", "text": text},
        {"_event": "SSE_REPLY_END", "end_type": 3},
    ]


def stream_error():
    return UpstreamError("Doubao error 710020702: upstream stream error", code="710020702")


def test_native_sessions_default_is_off():
    assert RoutingPolicy().config["native_sessions"] is False


async def test_710020702_on_reused_branch_falls_back_to_fresh_without_cooling(tmp_path):
    transport = ScriptedTransport([
        ok_events("第一轮", conv="conv-old", section="sec-old"),
        stream_error(),
        ok_events("第二轮成功", conv="conv-fresh", section="sec-fresh"),
    ])
    service, pool = make_service(tmp_path, transport, native_sessions=True)
    first = [{"role": "user", "content": "hello"}]
    await service.complete(ChatCompletionRequest(messages=first, session_id="s"), key_id="key-a")
    assert transport.payloads[0]["option"]["need_create_conversation"] is True

    history = first + [
        {"role": "assistant", "content": "第一轮"},
        {"role": "user", "content": "next"},
    ]
    result = await service.complete(
        ChatCompletionRequest(messages=history, session_id="s"), key_id="key-a",
    )
    assert result["choices"][0]["message"]["content"] == "第二轮成功"
    assert transport.calls == 3
    reused, fallback = transport.payloads[1], transport.payloads[2]
    assert reused["option"]["need_create_conversation"] is False
    assert reused["client_meta"]["conversation_id"] == "conv-old"
    assert fallback["option"]["need_create_conversation"] is True
    assert fallback["client_meta"]["conversation_id"] == ""
    assert fallback["client_meta"]["last_section_id"] == ""
    assert result["gateway_context"]["native_session_reused"] is False
    # 710020702 is a stream/system failure, never an account ban.
    account = pool.find("one")
    assert account.available
    assert (account.cooldown_until or 0) <= time.time()
    # Native continuation is suspended for this model after the failure.
    assert service._native_reuse_allowed("person-deepseek-v4-1-flash-261017") is False


async def test_710020702_on_fresh_chat_retries_once_fresh(tmp_path):
    transport = ScriptedTransport([
        stream_error(),
        ok_events("恢复成功", conv="conv-2", section="sec-2"),
    ])
    service, pool = make_service(tmp_path, transport, native_sessions=False)
    result = await service.complete(
        ChatCompletionRequest(messages=[{"role": "user", "content": "hello"}], session_id="s"),
        key_id="key-a",
    )
    assert result["choices"][0]["message"]["content"] == "恢复成功"
    assert transport.calls == 2
    assert all(p["option"]["need_create_conversation"] is True for p in transport.payloads)
    assert not transport.payloads[0]["client_meta"]["conversation_id"]
    assert not transport.payloads[1]["client_meta"]["conversation_id"]
    account = pool.find("one")
    assert account.available
    assert (account.cooldown_until or 0) <= time.time()


async def test_710020702_after_partial_answer_is_not_retried_and_does_not_cool_account(tmp_path):
    transport = ScriptedTransport([[
        {"_event": "SSE_ACK", "ack_client_meta": {"conversation_id": "conv-1", "section_id": "sec-1"}},
        {"_event": "CHUNK_DELTA", "text": "已经输出的两句话"},
        stream_error(),
    ]])
    service, pool = make_service(tmp_path, transport)
    with pytest.raises(UpstreamError) as raised:
        await service.complete(
            ChatCompletionRequest(messages=[{"role": "user", "content": "hello"}], session_id="s"),
            key_id="key-a",
        )
    assert raised.value.code == "710020702"
    assert transport.calls == 1
    account = pool.find("one")
    assert account.available
    assert (account.cooldown_until or 0) <= time.time()


async def test_tool_request_never_reuses_native_branch_even_when_switch_on(tmp_path):
    transport = ScriptedTransport([
        ok_events('done', conv="conv-tool-1", section="sec-1"),
        ok_events('done', conv="conv-tool-2", section="sec-2"),
    ])
    service, _ = make_service(tmp_path, transport, native_sessions=True)
    first = [{"role": "user", "content": "run"}]
    await service.complete(
        ChatCompletionRequest(messages=first, tools=TOOLS, session_id="s"),
        key_id="key-a",
    )
    history = first + [
        {"role": "assistant", "content": "calling", "tool_calls": [{
            "id": "call-1", "type": "function",
            "function": {"name": "terminal", "arguments": '{"command":"ls"}'},
        }]},
        {"role": "tool", "tool_call_id": "call-1", "content": "ok"},
    ]
    await service.complete(
        ChatCompletionRequest(messages=history, tools=TOOLS, session_id="s"),
        key_id="key-a",
    )
    assert [p["option"]["need_create_conversation"] for p in transport.payloads] == [True, True]
    assert all(p["client_meta"]["conversation_id"] == "" for p in transport.payloads)

def test_plain_chat_uses_canonical_work_surface_without_sandbox(tmp_path):
    """Work model keys need the work surface, but never Doubao's own sandbox."""
    from doubao_work2api.protocol import upstream_payload

    request = ChatCompletionRequest(
        model="person-deepseek-v4-1-flash-261017",
        messages=[{"role": "user", "content": "只回复 OK"}],
        max_completion_tokens=64,
    )
    payload = upstream_payload(
        request, model_key="person-deepseek-v4-1-flash-261017",
        workspace=tmp_path, device_name="LINUX", app_id="497858", device_id="web-1",
    )
    assert payload["option"]["agent_mode"] == 1
    assert payload["option"]["aggregate_params"]["agent_mode"] == "1"
    assert payload["ext"]["agent_mode"] == "1"
    assert payload["option"]["conversation_mode"] == 2
    assert payload["option"]["need_deep_think"] == 10001
    assert payload["ext"]["use_deep_think"] == "10001"
    assert "general_task_param" not in payload["option"]
    assert "agent_task_param" not in payload["option"]["conversation_init_ext"]


async def test_probe_retries_710020702_once_without_cooling(tmp_path):
    """A transient 710020702 before output gets one fresh retry, even in probe."""
    from doubao_work2api.models import ChatMessage
    from doubao_work2api.service import ChatService

    transport = ScriptedTransport([stream_error(), ok_events("OK")])
    service, pool = make_service(tmp_path, transport, native_sessions=False)
    request = service.prepare(ChatCompletionRequest(
        model="person-deepseek-v4-1-flash-261017",
        messages=[ChatMessage(role="user", content="只回复 OK")],
        max_completion_tokens=64, reasoning_effort="low",
    ))
    result = await service.probe(request, account_id="one")
    assert result["verified"] == "first_content"
    assert transport.calls == 2
    assert pool.find("one").available


async def test_probe_persistent_710020702_stops_after_one_retry(tmp_path):
    from doubao_work2api.models import ChatMessage
    from doubao_work2api.service import ChatService

    transport = ScriptedTransport([stream_error()])
    service, pool = make_service(tmp_path, transport, native_sessions=False)
    request = service.prepare(ChatCompletionRequest(
        model="person-deepseek-v4-1-flash-261017",
        messages=[ChatMessage(role="user", content="只回复 OK")],
        max_completion_tokens=64, reasoning_effort="low",
    ))
    with pytest.raises(UpstreamError):
        await service.probe(request, account_id="one")
    assert transport.calls == 2
    assert pool.find("one").available


def test_legacy_web_flag_does_not_downgrade_payload(tmp_path):
    """A stale client_profile=web must never switch chat back to web fields."""
    from doubao_work2api.protocol import upstream_payload

    request = ChatCompletionRequest(
        model="person-deepseek-v4-1-flash-261017",
        messages=[{"role": "user", "content": "只回复 OK"}],
        reasoning_effort="low",
        max_completion_tokens=64,
    )
    payload = upstream_payload(
        request, model_key="person-deepseek-v4-1-flash-261017",
        workspace=tmp_path, device_name="LINUX", app_id="497858",
        device_id="web-1", web_mode=True, fingerprint="fp-1",
    )
    assert payload["option"]["agent_mode"] == 1
    assert payload["option"]["conversation_mode"] == 2
    assert payload["option"]["aggregate_params"]["agent_mode"] == "1"
    assert payload["ext"]["agent_mode"] == "1"
    assert payload["option"]["need_deep_think"] == 10001
    assert payload["ext"]["use_deep_think"] == "10001"
    assert "general_task_param" not in payload["option"]
    assert "agent_task_param" not in payload["option"]["conversation_init_ext"]
    assert "chat_ability" not in payload and "fp" not in payload["ext"]
    assert payload["option"]["conversation_init_ext"]["model_item_key"] == (
        "person-deepseek-v4-1-flash-261017"
    )
