"""Regression tests for v1.3.0 streaming commit, incremental fallback and pacing."""
from __future__ import annotations

import asyncio
import json
import time

from fastapi.testclient import TestClient

from doubao_work2api.accounts import Account, AccountPool
from doubao_work2api.app import create_app
from doubao_work2api.config import Settings
from doubao_work2api.errors import UpstreamError
from doubao_work2api.models import ChatCompletionRequest
from doubao_work2api.protocol import UpstreamTextParser
from doubao_work2api.service import ChatService


def configured(tmp_path):
    return Settings(
        api_key="test-api-key", admin_password="test-admin-password",
        accounts_dir=tmp_path / "accounts", data_dir=tmp_path / "data",
    )


def make_service(tmp_path, transport):
    pool = AccountPool(tmp_path / "accounts")
    pool._accounts = [Account(
        id="one", cookies={"sessionid": "x"}, device_id="d", web_id="w",
    )]
    service = ChatService(
        pool, transport, model_key="unused", app_id="582478",
        workspace_root=tmp_path / "work",
    )
    return service


async def test_heartbeat_then_upstream_error_returns_real_http_error_not_empty_200(tmp_path):
    app = create_app(configured(tmp_path))

    async def failing_stream(account, payload):
        yield {"_event": "SSE_ACK"}
        yield {"_event": "SSE_HEARTBEAT"}
        raise UpstreamError(
            "Doubao error 710020702: upstream stream error", code="710020702"
        )

    with TestClient(app) as client:
        assert client.post("/admin/login", json={"password": "test-admin-password"}).status_code == 200
        imported = client.post("/admin/accounts/import", json={
            "complete_context": False,
            "account": {
                "id": "one", "device_id": "d", "web_id": "w",
                "cookies": {"sessionid": "x"},
            },
        })
        assert imported.status_code == 200
        app.state.service.transport.stream = failing_stream
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-api-key"},
            json={
                "model": "person-deepseek-v4-1-flash-261017",
                "messages": [{"role": "user", "content": "只回复OK"}],
                "stream": True,
            },
        )
    assert response.status_code == 502
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"]["code"] == "710020702"
    assert ": ping" not in response.text and "[DONE]" not in response.text


def test_fallback_commits_after_grace_and_streams_later_slices_without_duplicates():
    parser = UpstreamTextParser(defer_fallback=True)
    started = time.monotonic()
    assert list(parser.feed({"_event": "CHUNK_DELTA", "text": "第一段内容"})) == []
    # Too short before the grace deadline: keep buffering.
    assert list(parser.poll_fallback(now=started + 0.2)) == []
    assert list(parser.feed({"_event": "CHUNK_DELTA", "text": "继续补充，" })) == []
    assert list(parser.poll_fallback(now=started + 2.0)) == [
        ("content", "第一段内容继续补充，")
    ]
    assert list(parser.feed({"_event": "CHUNK_DELTA", "text": "第二段内容"})) == [
        ("content", "第二段内容")
    ]
    assert list(parser.feed({"_event": "CHUNK_DELTA", "text": "第二段内容"})) == []
    assert list(parser.finish()) == []


def test_fallback_waits_for_grace_even_when_large_enough():
    parser = UpstreamTextParser(defer_fallback=True)
    started = time.monotonic()
    text = "A" * 24
    assert list(parser.feed({"_event": "CHUNK_DELTA", "text": text})) == []
    # Size and sentence boundaries never bypass the grace window: an early
    # slice may still be superseded by the authoritative tts_content channel.
    assert list(parser.poll_fallback(now=started + 0.5)) == []
    assert list(parser.poll_fallback(now=started + 2.0)) == [("content", text)]
    assert list(parser.finish()) == []


def _snapshot(text):
    return {
        "_event": "FULL_MSG_NOTIFY",
        "message": {
            "user_type": 2,
            "message_id": "m1",
            "content": json.dumps([{
                "block_type": 10000,
                "block_id": "answer",
                "content": {"text_block": {"text": text}},
            }]),
        },
    }


def test_fallback_snapshot_streams_only_new_suffix_after_commit():
    parser = UpstreamTextParser(defer_fallback=True)
    started = time.monotonic()
    first = "这是第一句话。后面还有。"
    assert list(parser.feed(_snapshot(first))) == []
    assert list(parser.poll_fallback(now=started + 2.0)) == [("content", first)]
    # Another full snapshot carries only extra text: emit just the suffix.
    full = first + "第三句话。"
    assert list(parser.feed(_snapshot(full))) == [
        ("content", "第三句话。")
    ]
    assert list(parser.feed(_snapshot(full))) == []
    assert list(parser.finish()) == []


def test_fallback_commit_ignores_late_tts_to_prevent_duplicate_answer():
    parser = UpstreamTextParser(defer_fallback=True)
    started = time.monotonic()
    assert list(parser.feed({"_event": "CHUNK_DELTA", "text": "回退通道先到的内容。"})) == []
    assert list(parser.poll_fallback(now=started + 2.0)) == [
        ("content", "回退通道先到的内容。")
    ]
    assert list(parser.feed({"_event": "STREAM_CHUNK", "patch_op": [
        {"patch_object": 111, "patch_value": {"tts_content": "回退通道先到的内容。"}},
    ]})) == []
    assert list(parser.feed({"_event": "STREAM_CHUNK", "patch_op": [
        {"patch_object": 111, "patch_value": {"tts_content": "重复正文。"}},
    ]})) == []
    assert list(parser.finish()) == []


async def test_service_streams_fallback_before_upstream_finishes(tmp_path):
    gate = asyncio.Event()

    class Transport:
        async def stream(self, account, payload):
            yield {"_event": "SSE_ACK"}
            yield {"_event": "CHUNK_DELTA", "text": "第一段内容先到，"}
            yield {"_event": "CHUNK_DELTA", "text": "第二段内容继续补齐到足够长度，让网关立即开始分段输出。"}
            await gate.wait()
            yield {"_event": "SSE_REPLY_END", "end_type": 3}

    service = make_service(tmp_path, Transport())
    request = ChatCompletionRequest(
        messages=[{"role": "user", "content": "hi"}], stream=True,
    )
    stream = service.stream(request, key_id="key")
    first = await asyncio.wait_for(anext(stream), timeout=3)
    assert '"role":"assistant"' in first
    content = await asyncio.wait_for(anext(stream), timeout=3)
    assert "第一段内容先到" in content
    # Upstream is still blocked at the gate; content arrived before completion.
    assert not gate.is_set()
    gate.set()
    rest = [chunk async for chunk in stream]
    combined = "".join([content, *rest])
    assert combined.count("第一段内容先到") == 1
    assert any('"finish_reason":"stop"' in chunk for chunk in rest)
