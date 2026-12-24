"""Regression tests for complete answer streaming, stable session reuse and
request-scoped upstream failures introduced in v1.0.13."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from doubao_work2api.accounts import Account, AccountPool
from doubao_work2api.app import create_app
from doubao_work2api.config import Settings
from doubao_work2api.errors import UpstreamError
from doubao_work2api.models import ChatCompletionRequest
from doubao_work2api.native_sessions import NativeSessions
from doubao_work2api.protocol import UpstreamTextParser
from doubao_work2api.service import ChatService
from doubao_work2api.tool_bridge import ToolBridgeResponseError, parse_tool_response


def make_service(tmp_path, transport, *, cap=1):
    pool = AccountPool(tmp_path / "accounts", account_max_concurrent=cap)
    pool._accounts = [Account(
        id="one", cookies={"sessionid": "x"}, device_id="d", web_id="w",
    )]
    service = ChatService(
        pool, transport, model_key="unused", app_id="582478",
        workspace_root=tmp_path / "work",
    )
    return service, pool


def configured(tmp_path):
    return Settings(
        api_key="test-api-key", admin_password="test-admin-password",
        accounts_dir=tmp_path / "accounts", data_dir=tmp_path / "data",
    )


def test_tts_content_is_authoritative_and_discards_partial_channels():
    parser = UpstreamTextParser(defer_fallback=True)
    events = [
        {"_event": "STREAM_CHUNK", "patch_op": [
            {"patch_type": 1, "patch_value": {"content_block": [{
                "block_type": 10000, "block_id": "answer",
                "content": {"text_block": {"text": "只有第一句"}},
            }]}},
        ]},
        {"_event": "CHUNK_DELTA", "text": "不完整的切片"},
        {"_event": "STREAM_CHUNK", "patch_op": [
            {"patch_object": 111, "patch_value": {"tts_content": "完整正文第一段。"}},
        ]},
        {"_event": "STREAM_CHUNK", "patch_op": [
            {"patch_object": 111, "patch_value": {"tts_content": "第二段。"}},
        ]},
        {"_event": "SSE_REPLY_END", "end_type": 3},
    ]
    output = []
    for event in events:
        output.extend(parser.feed(event))
    output.extend(parser.finish())
    assert "".join(text for kind, text in output if kind == "content") == (
        "完整正文第一段。第二段。"
    )


def test_deferred_fallback_flushes_best_candidate_when_tts_absent():
    parser = UpstreamTextParser(defer_fallback=True)
    assert list(parser.feed({"_event": "CHUNK_DELTA", "text": "短"})) == []
    assert list(parser.finish()) == [("content", "短")]
    parser = UpstreamTextParser(defer_fallback=True)
    assert list(parser.feed({"_event": "STREAM_CHUNK", "patch_op": [
        {"patch_type": 1, "patch_value": {"content_block": [{
            "block_type": 10000, "block_id": "answer",
            "content": {"text_block": {"text": "完整备用内容"}},
        }]}},
    ]})) == []
    assert list(parser.finish()) == [("content", "完整备用内容")]


async def test_service_returns_complete_tts_text_instead_of_incomplete_delta(tmp_path):
    class Transport:
        async def stream(self, account, payload):
            yield {"_event": "STREAM_CHUNK", "patch_op": [
                {"patch_type": 1, "patch_value": {"content_block": [{
                    "block_type": 10000, "block_id": "answer",
                    "content": {"text_block": {"text": "第一句"}},
                }]}},
            ]}
            yield {"_event": "CHUNK_DELTA", "text": "残缺"}
            yield {"_event": "STREAM_CHUNK", "patch_op": [
                {"patch_object": 111, "patch_value": {"tts_content": "完整回答第一句。"}},
            ]}
            yield {"_event": "STREAM_CHUNK", "patch_op": [
                {"patch_object": 111, "patch_value": {"tts_content": "完整回答第二句。"}},
            ]}
            yield {"_event": "SSE_REPLY_END", "end_type": 3}

    service, _ = make_service(tmp_path, Transport())
    result = await service.complete(
        ChatCompletionRequest(messages=[{"role": "user", "content": "hi"}])
    )
    assert result["choices"][0]["message"]["content"] == "完整回答第一句。完整回答第二句。"


def test_native_sessions_keep_multiple_branches_and_pick_longest_prefix():
    cache = NativeSessions(limit=16)
    account = SimpleNamespace(
        id="one", cookies={"sessionid": "x"}, device_id="d", web_id="w",
    )
    signature = "sig"
    first_messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "A"},
        {"role": "user", "content": "branch-a"},
    ]
    second_messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "B"},
        {"role": "user", "content": "branch-b"},
    ]
    first = ChatCompletionRequest(messages=first_messages)
    second = ChatCompletionRequest(messages=second_messages)
    cache.save("key", account, signature, first.messages, "conv-a", "sec-a")
    cache.save("key", account, signature, second.messages, "conv-b", "sec-b")
    # A continuation of branch A must reuse conv-a even though conv-b was saved last.
    query_a = ChatCompletionRequest(messages=second_messages[:1] + [
        {"role": "assistant", "content": "A"},
        {"role": "user", "content": "branch-a"},
        {"role": "assistant", "content": "A2"},
        {"role": "user", "content": "more"},
    ])
    entry, reserved = cache.reserve("key", account, query_a, signature)
    assert reserved and entry["conversation_id"] == "conv-a"
    assert entry["count"] == 3
    cache.release("key")


def test_native_sessions_invalidate_only_selected_branch():
    cache = NativeSessions(limit=16)
    account = SimpleNamespace(
        id="one", cookies={"sessionid": "x"}, device_id="d", web_id="w",
    )
    base = [{"role": "user", "content": "hi"}]
    cache.save("key", account, "sig", ChatCompletionRequest(messages=base).messages, "conv-a")
    cache.save("key", account, "sig", ChatCompletionRequest(messages=base).messages, "conv-b")
    cache.release("key", invalidate=True, conversation_id="conv-b")
    query = ChatCompletionRequest(messages=base + [
        {"role": "assistant", "content": "A"}, {"role": "user", "content": "next"},
    ])
    entry, _ = cache.reserve("key", account, query, "sig")
    assert entry is not None and entry["conversation_id"] == "conv-a"


async def test_transient_upstream_timeout_does_not_cool_down_account(tmp_path):
    class TimeoutTransport:
        async def stream(self, account, payload):
            raise UpstreamError("上游响应等待超时。", code="upstream_timeout")
            yield  # pragma: no cover

    service, pool = make_service(tmp_path, TimeoutTransport())
    with pytest.raises(UpstreamError) as raised:
        await service.complete(ChatCompletionRequest(messages=[{"role": "user", "content": "hi"}]))
    assert raised.value.code == "upstream_timeout"
    account = pool.find("one")
    assert account.available
    assert account.error_code == "upstream_timeout"


def test_tool_arguments_narrow_repair_accepts_trailing_comma_and_raw_newline():
    envelope = json.dumps({
        "type": "tool_calls",
        "tool_calls": [{
            "name": "terminal",
            "arguments": '{"command":"printf hi",\n"label":"ok",}',
        }],
    }, ensure_ascii=False)
    tools = [{"type": "function", "function": {
        "name": "terminal", "description": "run", "parameters": {"type": "object"},
    }}]
    _, calls = parse_tool_response(envelope, tools)
    assert json.loads(calls[0]["function"]["arguments"]) == {
        "command": "printf hi", "label": "ok",
    }


def test_tool_arguments_repair_does_not_accept_non_json():
    envelope = json.dumps({
        "type": "tool_calls",
        "tool_calls": [{"name": "terminal", "arguments": "{not json}"}],
    })
    tools = [{"type": "function", "function": {
        "name": "terminal", "description": "run", "parameters": {"type": "object"},
    }}]
    with pytest.raises(ToolBridgeResponseError) as raised:
        parse_tool_response(envelope, tools)
    assert raised.value.code == "invalid_tool_arguments"


def test_chat_prompt_cache_key_is_hint_not_forwarded(tmp_path, monkeypatch):
    app = create_app(configured(tmp_path))
    with TestClient(app) as client:
        assert client.post("/admin/login", json={"password": "test-admin-password"}).status_code == 200
        assert client.post("/admin/accounts/import", json={
            "complete_context": False,
            "account": {
                "id": "one", "device_id": "d", "web_id": "w",
                "cookies": {"sessionid": "x"},
            },
        }).status_code == 200
        payloads = []

        class Capture:
            async def stream(self, account, payload):
                payloads.append(copy.deepcopy(payload))
                yield {"ack_client_meta": {"conversation_id": "conv-1", "section_id": "s1"}}
                yield {"_event": "STREAM_CHUNK", "patch_op": [
                    {"patch_object": 111, "patch_value": {"tts_content": "OK"}},
                ]}
                yield {"_event": "SSE_REPLY_END", "end_type": 3}

        app.state.service.transport = Capture()
        response = client.post("/v1/chat/completions", headers={
            "Authorization": "Bearer test-api-key",
        }, json={
            "messages": [{"role": "user", "content": "hi"}],
            "prompt_cache_key": "sess-chat-abc",
        })
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "OK"
    assert "sess-chat-abc" not in json.dumps(payloads[0])
    rows = app.state.request_log.snapshot()
    row = rows[0]
    key_id = (row.get("meta") or {}).get("key_id") or row.get("key_id")
    expected = hashlib.sha256(json.dumps(
        [key_id, "person-deepseek-v4-1-flash-261017", "sess-chat-abc"],
        ensure_ascii=False,
    ).encode()).hexdigest()[:12]
    assert row["meta"]["affinity"] == expected
