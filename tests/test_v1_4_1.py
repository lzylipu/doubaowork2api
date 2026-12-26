"""v1.4.1 regression: no replayed retry IDs, decision-based verification,
cookie rotation persistence and identity-source transparency."""
from __future__ import annotations

import copy
import json
import time

import httpx
import pytest

from doubao_work2api import service as service_module
from doubao_work2api.accounts import Account, AccountPool
from doubao_work2api.app import _complete_import_document
from doubao_work2api.config import Settings
from doubao_work2api.errors import UpstreamChallengeError, UpstreamError
from doubao_work2api.models import ChatCompletionRequest
from doubao_work2api.protocol import rotate_payload_ids, upstream_payload
from doubao_work2api.service import ChatService
from doubao_work2api.transport import (
    DirectTransport,
    classify_body_error,
)


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setattr(service_module, "CHALLENGE_RETRY_DELAYS", (0.0, 0.0, 0.0))


class ScriptedTransport:
    def __init__(self, script):
        self.script = list(script)
        self.payloads = []
        self.calls = 0

    async def stream(self, account, payload):
        self.calls += 1
        self.payloads.append(copy.deepcopy(payload))
        item = self.script[min(self.calls - 1, len(self.script) - 1)]
        if isinstance(item, Exception):
            raise item
        for event in item:
            if isinstance(event, Exception):
                raise event
            yield event


def ok_events(text="OK"):
    return [
        {"_event": "SSE_ACK", "ack_client_meta": {"conversation_id": "conv-1", "section_id": "sec-1"}},
        {"_event": "CHUNK_DELTA", "text": text},
        {"_event": "SSE_REPLY_END", "end_type": 3},
    ]


def make_service(tmp_path, transport, *, cap=1):
    pool = AccountPool(tmp_path / "accounts", account_max_concurrent=cap)
    pool._accounts = [Account(
        id="one", cookies={"sessionid": "x"}, device_id="d", web_id="w",
    )]
    service = ChatService(
        pool, transport, model_key="unused", app_id="582478",
        workspace_root=tmp_path / "work",
    )
    service.routing.configure({"native_sessions": False})
    return service, pool


def make_request():
    return ChatCompletionRequest(
        model="person-deepseek-v4-1-flash-261017",
        messages=[{"role": "user", "content": "只回复 OK"}],
        max_completion_tokens=64, reasoning_effort="low",
    )


def classified_error(payload):
    try:
        classify_body_error(payload)
    except Exception as exc:  # noqa: BLE001 - test helper returns the typed error
        return exc
    raise AssertionError("payload was not classified as an error")


def test_rotate_payload_ids_rotates_every_identifier_and_keeps_content():
    request = make_request()
    payload = upstream_payload(request, model_key="person-deepseek-v4-1-flash-261017")
    original_text = payload["messages"][0]["content_block"][0]["content"]["text_block"]["text"]
    before = {
        "local_conversation_id": payload["client_meta"]["local_conversation_id"],
        "local_message_id": payload["messages"][0]["local_message_id"],
        "unique_key": payload["option"]["unique_key"],
        "block_id": payload["messages"][0]["content_block"][0]["block_id"],
    }
    rotate_payload_ids(payload)
    meta, message, option = payload["client_meta"], payload["messages"][0], payload["option"]
    assert meta["local_conversation_id"].startswith("local_")
    assert meta["local_conversation_id"] != before["local_conversation_id"]
    assert message["local_message_id"] != before["local_message_id"]
    assert option["unique_key"] != before["unique_key"]
    assert message["content_block"][0]["block_id"] != before["block_id"]
    assert message["content_block"][0]["content"]["text_block"]["text"] == original_text
    assert option["need_create_conversation"] is True
    rotate_payload_ids(payload, conversation_id="conv-9", section_id="sec-9", continue_conversation=True)
    assert meta["conversation_id"] == "conv-9" and meta["last_section_id"] == "sec-9"
    assert option["need_create_conversation"] is False
    assert meta["local_conversation_id"].startswith("local_")


async def test_710020702_retry_uses_rotated_ids(tmp_path):
    transport = ScriptedTransport([
        UpstreamError("Doubao error 710020702: upstream stream error", code="710020702"),
        ok_events("RECOVERED"),
    ])
    service, pool = make_service(tmp_path, transport)
    result = await service.complete(make_request())
    assert result["choices"][0]["message"]["content"] == "RECOVERED"
    assert transport.calls == 2
    first, second = transport.payloads
    assert first["client_meta"]["local_conversation_id"] != second["client_meta"]["local_conversation_id"]
    assert first["messages"][0]["local_message_id"] != second["messages"][0]["local_message_id"]
    assert first["option"]["unique_key"] != second["option"]["unique_key"]
    assert first["messages"][0]["content_block"][0]["block_id"] != second["messages"][0]["content_block"][0]["block_id"]
    assert second["client_meta"]["local_conversation_id"].startswith("local_")
    assert pool.find("one").available


async def test_verify_decision_inside_710020702_marks_account_without_retry(tmp_path):
    payload = {
        "_event": "STREAM_ERROR",
        "error_code": 710020702,
        "code": 0,
        "error_msg": "system error",
        "extra": json.dumps({
            "decision": {
                "type": "verify",
                "from": "shark_admin",
                "verify_scene": "doubao_message_web",
                "subtype": "semantic_reasoning",
                "log_id": "log-123",
            },
            "is_replay": "false",
        }),
    }
    transport = ScriptedTransport([classified_error(payload)])
    service, pool = make_service(tmp_path, transport)
    with pytest.raises(UpstreamChallengeError) as raised:
        await service.complete(make_request())
    assert transport.calls == 1
    assert raised.value.code == "710020702"
    assert "doubao_message_web" in raised.value.message and "log-123" in raised.value.message
    account = pool.find("one")
    assert account.verification_required is True
    assert account.failure_type == "needs_verification"
    assert account.error_code == "710020702"
    assert "doubao_message_web" in account.last_error
    assert account.public_dict()["state"] == "needs_verification"
    # persisted so a restart still remembers the account is challenged
    reloaded = AccountPool(tmp_path / "accounts")
    assert reloaded.load() == 1
    saved = reloaded.find("one")
    assert saved is not None and saved.verification_required is True
    # panel testing during cooldown must not send another upstream request
    with pytest.raises(UpstreamChallengeError, match="未发送请求"):
        await service.probe(make_request(), account_id="one")
    assert transport.calls == 1


async def test_verify_decision_inside_710022004_does_not_retry(tmp_path):
    # A parsed verify decision is authoritative even under the 710022004
    # wrapper: it must pause the account on the first attempt, not resend the
    # challenge 3 more times and extend the risk-control flag.
    payload = {
        "_event": "STREAM_ERROR",
        "error_code": 710022004,
        "error_msg": "system error",
        "extra": json.dumps({
            "decision": {
                "type": "verify",
                "from": "shark_admin",
                "verify_scene": "doubao_message_web",
                "log_id": "log-9",
            },
        }),
    }
    transport = ScriptedTransport([classified_error(payload)])
    service, pool = make_service(tmp_path, transport)
    with pytest.raises(UpstreamChallengeError) as raised:
        await service.complete(make_request())
    assert transport.calls == 1
    assert raised.value.code == "710022004"
    assert raised.value.from_decision is True
    assert pool.find("one").verification_required is True


async def test_bare_710022004_without_decision_still_retries(tmp_path):
    # A bare 710022004 (no verify decision) remains a same-account short retry.
    bare = UpstreamChallengeError("challenge", code="710022004")
    transport = ScriptedTransport([bare, ok_events("OK")])
    service, pool = make_service(tmp_path, transport)
    result = await service.complete(make_request())
    assert result["choices"][0]["message"]["content"] == "OK"
    assert transport.calls == 2


async def test_replay_error_retries_once_as_fresh_chat_with_new_ids(tmp_path):
    replay = classified_error({
        "_event": "STREAM_ERROR",
        "error_code": 710020702,
        "error_msg": "system error",
        "extra": {"is_replay": "true"},
    })
    assert replay.code == "upstream_replay"
    transport = ScriptedTransport([replay, ok_events("FRESH")])
    service, pool = make_service(tmp_path, transport)
    result = await service.complete(make_request())
    assert result["choices"][0]["message"]["content"] == "FRESH"
    assert transport.calls == 2
    first, second = transport.payloads
    assert first["client_meta"]["local_conversation_id"] != second["client_meta"]["local_conversation_id"]
    assert first["option"]["unique_key"] != second["option"]["unique_key"]
    account = pool.find("one")
    assert account.available and not account.last_error


async def test_cookie_rotation_is_written_back_and_persisted(tmp_path, monkeypatch):
    pool = AccountPool(tmp_path / "accounts")
    account = Account(id="one", cookies={"sessionid": "old"}, device_id="d", web_id="w")
    account.source_path = tmp_path / "accounts" / "one.json"
    pool._accounts = [account]

    async def handler(request):
        return httpx.Response(200, headers={
            "content-type": "text/event-stream",
            "set-cookie": "sessionid=rotated; Path=/",
        }, text='event: CHUNK_DELTA\ndata: {"text":"OK"}\n\ndata: [DONE]\n\n')

    transport = DirectTransport(Settings(upstream_base="https://upstream.test"))
    monkeypatch.setattr(transport, "_create_client", lambda acc: httpx.AsyncClient(
        transport=httpx.MockTransport(handler), cookies=acc.cookies,
        timeout=httpx.Timeout(10, connect=5), follow_redirects=False,
    ))
    transport.on_cookies_rotated = pool.persist_account
    try:
        [event async for event in transport.stream(account, {"x": 1})]
    finally:
        await transport.close()
    assert account.cookies["sessionid"] == "rotated"
    reloaded = AccountPool(tmp_path / "accounts")
    assert reloaded.load() == 1
    assert reloaded.find("one").cookies["sessionid"] == "rotated"


async def test_import_records_captured_vs_derived_identity_source(tmp_path, monkeypatch):
    async def fake_user(cookies, user_agent):
        return {"user_id_str": "123", "name": "测试账号"}
    monkeypatch.setattr("doubao_work2api.identity._fetch_passport_user", fake_user)

    captured = await _complete_import_document({
        "id": "captured", "device_id": "2000000000000001", "web_id": "2000000000000001",
        "client_profile": "desktop", "client_version": "2.38.7",
        "user_agent": "Mozilla/5.0 SamanthaDoubaoWork/2.38.7",
        "cookies": {"sessionid": "abc"},
    })
    target = captured["account"] if "account" in captured else captured
    assert target["identity_source"] == "captured"

    cookie_only = await _complete_import_document({
        "id": "cookie-only", "cookie": "sessionid=def",
    })
    target2 = cookie_only["account"] if "account" in cookie_only else cookie_only
    assert target2["identity_source"] == "derived"
    assert target2["device_id"]


async def test_proxy_setting_builds_client():
    transport = DirectTransport(Settings(proxy="http://127.0.0.1:8888"))
    client = transport._create_client(Account(id="one", cookies={}, device_id="d", web_id="w"))
    try:
        assert not client.is_closed
        assert client._mounts  # proxy transport is mounted
    finally:
        await client.aclose()
