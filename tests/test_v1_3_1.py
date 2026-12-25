"""Regression tests for the v1.3.1 full-audit fixes.

Covers account failover when an affinity-preferred account has a request-level
transient failure, fallback grace/cross-channel reconciliation, reasoning
incremental dedupe, and progressive streaming of ordinary Markdown fences.
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from doubao_work2api.accounts import Account, AccountPool
from doubao_work2api.errors import UpstreamError
from doubao_work2api.models import ChatCompletionRequest
from doubao_work2api.protocol import UpstreamTextParser
from doubao_work2api.service import ChatService
from doubao_work2api.tool_bridge import (
    ToolEnvelopeStreamGate,
    parse_tool_response,
)


def _block(text, block_id="answer"):
    return {
        "block_type": 10000,
        "block_id": block_id,
        "content": {"text_block": {"text": text}},
    }


def _patch_block(text, *, patch_type=1, block_id="answer"):
    return {
        "_event": "STREAM_CHUNK",
        "patch_op": [{
            "patch_type": patch_type,
            "patch_value": {"content_block": [_block(text, block_id)]},
        }],
    }


def _snapshot(text):
    return {
        "_event": "FULL_MSG_NOTIFY",
        "message": {
            "user_type": 2,
            "message_id": "m1",
            "content": json.dumps([_block(text)]),
        },
    }


def _service(tmp_path, transport):
    pool = AccountPool(tmp_path / "accounts")
    pool._accounts = [
        Account(id="a", cookies={"sessionid": "a"}, device_id="d", web_id="w"),
        Account(id="b", cookies={"sessionid": "b"}, device_id="d", web_id="w"),
    ]
    service = ChatService(
        pool, transport, model_key="unused", app_id="582478",
        workspace_root=tmp_path / "work",
    )
    return service, pool


async def test_preferred_account_transient_failure_fails_over_to_next_account(tmp_path):
    class FailoverTransport:
        def __init__(self):
            self.calls = []

        async def stream(self, account, payload):
            self.calls.append(account.id)
            if account.id == "a":
                raise UpstreamError(
                    "Doubao error 710020702: upstream stream error", code="710020702",
                )
            yield {"_event": "STREAM_CHUNK", "patch_op": [
                {"patch_object": 111, "patch_value": {"tts_content": "来自备用账号的回复。"}},
            ]}
            yield {"_event": "SSE_REPLY_END", "end_type": 3}

    transport = FailoverTransport()
    service, pool = _service(tmp_path, transport)
    request = ChatCompletionRequest(messages=[{"role": "user", "content": "hi"}])
    request._affinity_scope = "conversation-1"
    service.affinity.bind(service.affinity.key(request), "a")

    result = await service.complete(request, key_id="conversation-1")

    assert result["choices"][0]["message"]["content"] == "来自备用账号的回复。"
    # The preferred account is tried (including its single fresh retry), then
    # the pool must exclude it and actually try account b instead of stopping.
    assert transport.calls == ["a", "a", "b"]
    assert pool.find("a").in_flight == 0 and pool.find("b").in_flight == 0


def test_fallback_waits_full_grace_even_with_sentence_punctuation():
    parser = UpstreamTextParser(defer_fallback=True)
    started = time.monotonic()
    text = "第一句话。第二句话！"
    assert list(parser.feed({"_event": "CHUNK_DELTA", "text": text})) == []
    assert list(parser.poll_fallback(now=started + 0.5)) == []
    assert list(parser.poll_fallback(now=started + 1.4)) == []
    assert list(parser.poll_fallback(now=started + 2.0)) == [("content", text)]
    assert list(parser.finish()) == []


def test_fallback_commit_continues_across_interleaved_channels_without_duplicates():
    parser = UpstreamTextParser(defer_fallback=True)
    started = time.monotonic()
    assert list(parser.feed({"_event": "CHUNK_DELTA", "text": "第一段内容先到，"})) == []
    assert list(parser.feed({"_event": "CHUNK_DELTA", "text": "第二段继续。"})) == []
    assert list(parser.poll_fallback(now=started + 2.0)) == [
        ("content", "第一段内容先到，第二段继续。")
    ]
    # A different channel now delivers only the next slice; it must stream.
    assert list(parser.feed(_patch_block("第三段来自块通道。"))) == [
        ("content", "第三段来自块通道。")
    ]
    # Duplicate patch slice is ignored.
    assert list(parser.feed(_patch_block("第三段来自块通道。"))) == []
    # Returning to the delta channel with a new slice must not re-emit old text.
    assert list(parser.feed({"_event": "CHUNK_DELTA", "text": "第四段。"})) == [
        ("content", "第四段。")
    ]
    # A delayed full snapshot adds only its new suffix.
    full = "第一段内容先到，第二段继续。第三段来自块通道。第四段。第五段收尾。"
    assert list(parser.feed(_snapshot(full))) == [("content", "第五段收尾。")]
    assert list(parser.feed(_snapshot(full))) == []
    assert list(parser.finish()) == []


def test_fallback_snapshot_first_then_delta_channel_continues():
    parser = UpstreamTextParser(defer_fallback=True)
    started = time.monotonic()
    first = "快照先到的第一段内容。"
    assert list(parser.feed(_snapshot(first))) == []
    assert list(parser.poll_fallback(now=started + 2.0)) == [("content", first)]
    # Delta channel replays the prefix then adds a new slice; only the new
    # slice is emitted.
    assert list(parser.feed({"_event": "CHUNK_DELTA", "text": first})) == []
    assert list(parser.feed({"_event": "CHUNK_DELTA", "text": "后续增量。"})) == [
        ("content", "后续增量。")
    ]
    assert list(parser.finish()) == []


def test_reasoning_incremental_tail_repeated_character_is_not_dropped():
    parser = UpstreamTextParser(defer_fallback=True)
    assert list(parser.feed({"_event": "CHUNK_DELTA", "_thinking": True, "text": "abc"})) == [
        ("reasoning", "abc")
    ]
    # A legitimate repeated tail ("c" after "...c") must not be mistaken for
    # a retransmitted duplicate; only exact repeated pieces are skipped.
    assert list(parser.feed({"_event": "CHUNK_DELTA", "_thinking": True, "text": "c"})) == [
        ("reasoning", "c")
    ]
    assert list(parser.feed({"_event": "CHUNK_DELTA", "_thinking": True, "text": "c"})) == []
    assert list(parser.feed({"_event": "CHUNK_DELTA", "text": "答案"})) == []
    assert list(parser.finish()) == [("content", "答案")]


async def test_service_polls_fallback_deadline_while_upstream_is_silent(tmp_path):
    gate = asyncio.Event()

    class SilentTransport:
        async def stream(self, account, payload):
            yield {"_event": "CHUNK_DELTA", "text": "第一段内容已经到达，"}
            yield {"_event": "CHUNK_DELTA", "text": "第二段内容也到了，但上游不结束。"}
            await gate.wait()
            yield {"_event": "SSE_REPLY_END", "end_type": 3}

    service, _ = _service(tmp_path, SilentTransport())
    request = ChatCompletionRequest(messages=[{"role": "user", "content": "hi"}], stream=True)
    stream = service.stream(request, key_id="k")
    try:
        role = await asyncio.wait_for(anext(stream), timeout=3)
        assert '"role":"assistant"' in role
        content = await asyncio.wait_for(anext(stream), timeout=3)
        assert "第一段内容已经到达" in content
        assert not gate.is_set()
        gate.set()
        rest = [chunk async for chunk in stream]
        combined = "".join([content, *rest])
        assert combined.count("第一段内容已经到达") == 1
        assert combined.count("第二段内容也到了") == 1
    finally:
        gate.set()
        await stream.aclose()


def test_stream_gate_streams_ordinary_code_block_before_end():
    gate = ToolEnvelopeStreamGate()
    text = "```python\nprint('hello')\n```"
    outputs = []
    early = []
    for index, character in enumerate(text):
        chunk = gate.feed(character)
        if chunk:
            outputs.append(chunk)
            early.append(index)
    outputs.append(gate.flush())
    assert "".join(outputs) == text
    # Body text must be released as soon as it proves to be code, not buffered
    # until the closing fence / stream end.
    assert early and early[0] < len(text) // 2


def test_stream_gate_holds_fenced_tool_envelope_and_parser_consumes_it():
    envelope = json.dumps({
        "type": "tool_calls",
        "tool_calls": [{"name": "weather", "arguments": "{\"city\":\"上海\"}"}],
        "content": None,
    }, ensure_ascii=False)
    text = "```json\n" + envelope + "\n```"
    gate = ToolEnvelopeStreamGate()
    emitted = ""
    for index in range(0, len(text), 2):
        emitted += gate.feed(text[index:index + 2])
        assert "tool_calls" not in emitted
    emitted += gate.flush()
    assert emitted == text
    tools = [{"type": "function", "function": {
        "name": "weather", "description": "weather", "parameters": {"type": "object"},
    }}]
    content, calls = parse_tool_response(text, tools)
    assert content is None and len(calls) == 1
    assert calls[0]["function"]["name"] == "weather"


async def test_stream_marks_success_before_finish_chunk_for_clients_that_stop_early(tmp_path):
    from doubao_work2api.logs import RequestLog

    class Transport:
        async def stream(self, account, payload):
            yield {"_event": "STREAM_CHUNK", "patch_op": [
                {"patch_object": 111, "patch_value": {"tts_content": "完整回复。"}},
            ]}
            yield {"_event": "SSE_REPLY_END", "end_type": 3}

    log = RequestLog()
    service, _ = _service(tmp_path, Transport())
    service.request_log = log
    request = ChatCompletionRequest(messages=[{"role": "user", "content": "hi"}], stream=True)
    stream = service.stream(request, key_id="k")
    chunks = []
    async for chunk in stream:
        chunks.append(chunk)
        if '"finish_reason":"stop"' in chunk:
            break
    await stream.aclose()
    assert log.snapshot()[0]["status"] == "success"
    assert log.snapshot()[0]["error"] == ""


async def test_update_context_refuses_busy_account_to_protect_active_stream(tmp_path):
    pool = AccountPool(tmp_path / "accounts")
    account = Account(id="a", cookies={"sessionid": "a"}, device_id="d", web_id="old")
    pool._accounts = [account]
    account.in_flight = 1
    with pytest.raises(ValueError, match="正在处理请求"):
        await pool.update_context("a", {"web_id": "new", "app_id": "497858"})
    assert account.web_id == "old" and account.app_id == ""
    account.in_flight = 0
    await pool.update_context("a", {"web_id": "new", "app_id": "497858"})
    assert account.web_id == "new" and account.app_id == "497858"


async def test_image_upload_enters_account_pacing_lock(monkeypatch):
    from types import SimpleNamespace
    from doubao_work2api import image_upload

    calls = []

    async def unlocked(transport, account, image, *, filename=None):
        calls.append((account.id, time.monotonic()))
        return "uploaded"

    monkeypatch.setattr(image_upload, "_upload_image_unlocked", unlocked)
    transport = SimpleNamespace(
        settings=SimpleNamespace(queue_wait_seconds=2, min_request_interval_seconds=0.05),
        _pace_locks={},
        _next_allowed={"a": time.monotonic() + 0.05},
    )
    account = Account(id="a", cookies={"sessionid": "a"}, device_id="d", web_id="w")
    started = time.monotonic()
    assert await image_upload.upload_image(transport, account, object()) == "uploaded"
    assert calls and calls[0][1] - started >= 0.04
    assert transport._next_allowed["a"] >= calls[0][1]
