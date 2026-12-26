"""Regression tests for credential validation, challenge state, session
serialization, network errors and HTTP compatibility introduced after v1.0.11."""
from __future__ import annotations

import asyncio
import copy
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from doubao_work2api import service as service_module
from doubao_work2api.accounts import Account, AccountPool
from doubao_work2api.app import _complete_import_document, create_app
from doubao_work2api.config import Settings
from doubao_work2api.errors import (
    AccountBusyError,
    UpstreamChallengeError,
    UpstreamError,
)
from doubao_work2api.models import ChatCompletionRequest
from doubao_work2api.service import ChatService
from doubao_work2api.transport import DirectTransport, WEB_USER_AGENT
from doubao_work2api.upstream_admin import metadata_request


@pytest.fixture(autouse=True)
def fast_challenge_retries(monkeypatch):
    monkeypatch.setattr(service_module, "CHALLENGE_RETRY_DELAYS", (0.0, 0.0, 0.0))


def make_service(tmp_path, transport, *, cap=1):
    pool = AccountPool(tmp_path / "accounts", account_max_concurrent=cap)
    pool._accounts = [Account(
        id="one", cookies={"sessionid": "x"}, device_id="d", web_id="w",
    )]
    service = ChatService(
        pool, transport, model_key="unused", app_id="582478",
        workspace_root=tmp_path / "work",
    )
    service.routing.configure({"native_sessions": True})
    return service, pool


def configured(tmp_path):
    return Settings(
        api_key="test-api-key", admin_password="test-admin-password",
        accounts_dir=tmp_path / "accounts", data_dir=tmp_path / "data",
    )


def add_account(client, account_id="one"):
    result = client.post("/admin/accounts/import", json={
        "complete_context": False,
        "account": {
            "id": account_id, "device_id": "d", "web_id": "w",
            "cookies": {"sessionid": "x"},
        },
    })
    assert result.status_code == 200


async def test_invalid_cookie_is_not_accepted_as_offline_fallback(monkeypatch):
    async def not_logged_in(cookies, user_agent):
        raise ValueError("官网返回未登录，请重新导出 Cookie。")

    monkeypatch.setattr("doubao_work2api.identity._fetch_passport_user", not_logged_in)
    with pytest.raises(ValueError, match="未登录"):
        await _complete_import_document({
            "id": "bad", "device_id": "desktop-id", "web_id": "desktop-web",
            "client_profile": "desktop", "app_id": "582478",
            "cookies": {"sessionid": "invalid"},
        })


async def test_cookie_update_always_validates_and_preserves_manual_disable(tmp_path, monkeypatch):
    app = create_app(configured(tmp_path))
    pool = app.state.pool
    await pool.upsert({
        "id": "one", "device_id": "d", "web_id": "w",
        "cookies": {"sessionid": "old"},
    })
    await pool.set_enabled("one", False)
    calls = []

    async def verified(document):
        calls.append(copy.deepcopy(document))
        return {
            **document, "device_id": "new-d", "web_id": "new-d",
            "client_profile": "desktop", "app_id": "582478",
            "client_version": "", "user_agent": "",
        }

    monkeypatch.setattr("doubao_work2api.app._complete_import_document", verified)
    with TestClient(app) as client:
        assert client.post("/admin/login", json={"password": "test-admin-password"}).status_code == 200
        response = client.post("/admin/accounts/one/cookie", json={
            "cookie": "sessionid=new", "device_id": "new-d", "web_id": "new-d",
        })
    assert response.status_code == 200
    assert pool.find("one").enabled is False
    assert len(calls) == 1  # device ids do not bypass login-state validation
    assert calls[0]["cookie"] == "sessionid=new"
    account = pool.find("one")
    assert account.client_profile == "desktop" and account.app_id == "582478"
    assert account.device_id == account.web_id == "new-d"


class ChallengeTransport:
    def __init__(self, code="710022004", failures=99):
        self.code = code
        self.failures = failures
        self.calls = 0
        self.payloads = []

    async def stream(self, account, payload):
        self.calls += 1
        self.payloads.append(copy.deepcopy(payload))
        if self.calls <= self.failures:
            raise UpstreamChallengeError("verification required", code=self.code)
        yield {"_event": "CHUNK_DELTA", "text": "OK"}


async def test_http_403_is_not_retried_as_710022004(tmp_path):
    transport = ChallengeTransport(code="403")
    service, _ = make_service(tmp_path, transport)
    request = ChatCompletionRequest(messages=[{"role": "user", "content": "hi"}])
    with pytest.raises(UpstreamChallengeError) as raised:
        await service.complete(request)
    assert raised.value.code == "403"
    assert transport.calls == 1


async def test_challenge_cooldown_error_reports_real_remaining_time(tmp_path):
    transport = ChallengeTransport()
    service, pool = make_service(tmp_path, transport)
    request = ChatCompletionRequest(messages=[{"role": "user", "content": "hi"}])
    with pytest.raises(UpstreamChallengeError) as first:
        await service.complete(request)
    assert transport.calls == 2
    assert 1790 <= first.value.retry_after <= 1800
    with pytest.raises(UpstreamChallengeError) as second:
        await service.complete(request)
    assert transport.calls == 2
    assert second.value.code == "710022004"
    assert 1790 <= second.value.retry_after <= 1800
    assert second.value.status_code == 429


async def test_challenge_retry_reuses_payload_and_acknowledged_conversation(tmp_path):
    class AckThenChallenge:
        def __init__(self):
            self.calls = 0
            self.payloads = []

        async def stream(self, account, payload):
            self.calls += 1
            self.payloads.append(copy.deepcopy(payload))
            if self.calls == 1:
                yield {"ack_client_meta": {"conversation_id": "conv-1", "section_id": "section-1"}}
                raise UpstreamChallengeError("verify", code="710022004")
            yield {"_event": "CHUNK_DELTA", "text": "RECOVERED"}

    transport = AckThenChallenge()
    service, _ = make_service(tmp_path, transport)
    result = await service.complete(ChatCompletionRequest(
        messages=[{"role": "user", "content": "hi"}],
    ))
    assert result["choices"][0]["message"]["content"] == "RECOVERED"
    assert transport.calls == 2
    first, second = transport.payloads
    # The retry continues the acknowledged conversation with NEW per-message
    # identifiers; reusing them is classified as replay by upstream.
    assert first["messages"][0]["local_message_id"] != second["messages"][0]["local_message_id"]
    assert first["client_meta"]["local_conversation_id"] != second["client_meta"]["local_conversation_id"]
    assert first["option"]["unique_key"] != second["option"]["unique_key"]
    assert first["option"]["need_create_conversation"] is True
    assert second["option"]["need_create_conversation"] is False
    assert second["client_meta"]["conversation_id"] == "conv-1"
    assert second["client_meta"]["last_section_id"] == "section-1"
    assert second["client_meta"]["local_conversation_id"].startswith("local_")


async def test_same_conversation_is_serialized_then_reuses_native_session(tmp_path):
    class NativeTransport:
        def __init__(self):
            self.started = asyncio.Queue()
            self.release_first = asyncio.Event()
            self.calls = 0
            self.active = 0
            self.max_active = 0
            self.payloads = []

        async def stream(self, account, payload):
            self.calls += 1
            call = self.calls
            self.payloads.append(copy.deepcopy(payload))
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            await self.started.put(call)
            try:
                if call == 1:
                    await self.release_first.wait()
                yield {"ack_client_meta": {"conversation_id": "conv-1", "section_id": f"section-{call}"}}
                yield {"_event": "CHUNK_DELTA", "text": "OK" if call == 1 else "NEXT"}
                yield {"_event": "SSE_REPLY_END", "end_type": 3}
            finally:
                self.active -= 1

    transport = NativeTransport()
    service, _ = make_service(tmp_path, transport, cap=0)
    first_request = ChatCompletionRequest(messages=[{"role": "user", "content": "hi"}])
    second_request = ChatCompletionRequest(messages=[
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "OK"},
        {"role": "user", "content": "next"},
    ])
    first = asyncio.create_task(service.complete(first_request, key_id="key"))
    assert await asyncio.wait_for(transport.started.get(), timeout=2) == 1
    second = asyncio.create_task(service.complete(second_request, key_id="key"))
    await asyncio.sleep(0.05)
    assert transport.calls == 1  # not two concurrent new conversations
    transport.release_first.set()
    assert (await first)["choices"][0]["message"]["content"] == "OK"
    assert await asyncio.wait_for(transport.started.get(), timeout=2) == 2
    second_result = await second
    assert second_result["choices"][0]["message"]["content"] == "NEXT"
    assert transport.max_active == 1
    assert transport.payloads[0]["option"]["need_create_conversation"] is True
    assert transport.payloads[1]["option"]["need_create_conversation"] is False
    assert second_result["gateway_context"]["native_session_reused"] is True


@pytest.mark.parametrize("stream", [False, True])
def test_network_error_is_openai_error_and_marks_account(tmp_path, monkeypatch, stream):
    app = create_app(configured(tmp_path))
    transport = DirectTransport(app.state.settings)

    async def connect_failed(account, payload):
        raise httpx.ConnectError("synthetic connection failure")
        yield  # pragma: no cover

    monkeypatch.setattr(transport, "_stream_unlocked", connect_failed)
    app.state.service.transport = transport
    with TestClient(app) as client:
        assert client.post("/admin/login", json={"password": "test-admin-password"}).status_code == 200
        add_account(client)
        response = client.post("/v1/chat/completions", headers={
            "Authorization": "Bearer test-api-key",
        }, json={"messages": [{"role": "user", "content": "hi"}], "stream": stream})
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "network_error"
    assert response.json()["error"]["type"] == "upstream_error"
    assert app.state.pool.find("one").error_code == "network_error"


def test_v1_validation_error_uses_openai_envelope(tmp_path):
    app = create_app(configured(tmp_path))
    with TestClient(app) as client:
        response = client.post("/v1/chat/completions", headers={
            "Authorization": "Bearer test-api-key",
        }, json={"messages": []})
    assert response.status_code == 422
    body = response.json()["error"]
    assert body["type"] == "invalid_request_error"
    assert body["code"] == "invalid_request_error"
    assert body["param"] == "messages"
    assert "input" not in str(body["details"])


def test_web_normalized_account_query_uses_desktop_work_defaults(tmp_path):
    transport = DirectTransport(Settings(upstream_base="https://upstream.test"))
    account = Account(
        id="web", cookies={}, device_id="d", web_id="w", client_profile="web",
    )
    query = parse_qs(urlsplit("?" + transport._query(account)).query)
    assert query["aid"] == ["582478"]
    assert query["pc_version"] == ["2.38.7"]
    assert query["client_platform"] == ["pc_client"]
    assert query["web_platform"] == ["desktop"]
    assert query["device_id"][0] != "d"  # web-normalized id is re-minted


async def test_web_normalized_account_payload_uses_work_fields(tmp_path):
    class Capture:
        def __init__(self):
            self.payload = None

        async def stream(self, account, payload):
            self.payload = payload
            yield {"_event": "CHUNK_DELTA", "text": "OK"}

    capture = Capture()
    service, pool = make_service(tmp_path, capture)
    pool.accounts[0].client_profile = "web"
    pool.accounts[0].app_id = ""
    await service.complete(ChatCompletionRequest(messages=[{"role": "user", "content": "hi"}]))
    # Even an old web-normalized account gets the work surface, not web fields.
    assert "general_task_param" not in capture.payload["option"]
    assert capture.payload["option"]["agent_mode"] == 1
    assert capture.payload["option"]["conversation_mode"] == 2
    assert capture.payload["option"]["need_deep_think"] == 10001
    assert capture.payload["option"]["conversation_init_ext"]["model_item_key"]


async def test_structured_stream_waits_for_content_before_role(tmp_path):
    class SlowJson:
        def __init__(self):
            self.gate = asyncio.Event()

        async def stream(self, account, payload):
            yield {"_event": "SSE_HEARTBEAT"}
            await self.gate.wait()
            yield {"_event": "CHUNK_DELTA", "text": '{"ok":true}'}

    transport = SlowJson()
    service, _ = make_service(tmp_path, transport)
    request = ChatCompletionRequest(
        messages=[{"role": "user", "content": "json"}], stream=True,
        response_format={"type": "json_object"},
    )
    stream = service.stream(request, key_id="key")
    first_chunk = asyncio.create_task(anext(stream))
    await asyncio.sleep(0.05)
    assert not first_chunk.done(), "heartbeat/ACK must not commit a role chunk before content exists"
    transport.gate.set()
    first = await asyncio.wait_for(first_chunk, timeout=1)
    assert '"role":"assistant"' in first
    remaining = [chunk async for chunk in stream]
    assert any('\\"ok\\":true' in chunk for chunk in remaining)


async def test_metadata_requests_share_account_pacing_lock(tmp_path):
    transport = DirectTransport(Settings(
        upstream_base="https://upstream.test", queue_wait_seconds=1,
    ))
    account = Account(id="one", cookies={}, device_id="d", web_id="w")
    lock = transport._pace_locks.setdefault(account.id, asyncio.Lock())
    await lock.acquire()
    try:
        with pytest.raises(AccountBusyError) as raised:
            await metadata_request(transport, account, "models")
        assert raised.value.code == "account_queue_timeout"
    finally:
        lock.release()
