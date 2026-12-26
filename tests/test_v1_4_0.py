"""v1.4.0: canonical desktop work-surface protocol and long-lived streaming."""
from __future__ import annotations

import asyncio
import re
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from doubao_work2api import identity
from doubao_work2api.accounts import Account
from doubao_work2api.app import create_app
from doubao_work2api.config import Settings
from doubao_work2api.models import ChatCompletionRequest
from doubao_work2api.protocol import upstream_payload
from doubao_work2api.transport import (
    DEFAULT_PC_VERSION,
    DirectTransport,
    WEB_USER_AGENT,
    effective_device_id,
    stable_device_id,
)

MODEL_KEY = "person-deepseek-v4-1-flash-261017"
AID_QUERY_KEYS = {
    "aid", "real_aid", "device_platform", "doubao_device_platform", "language",
    "os", "pkg_type", "region", "sys_region", "device_id", "web_id", "tea_uuid",
    "pc_version", "doubao_pc_version", "version_code", "runtime",
    "runtime_version", "samantha_web", "web_platform", "use-olympus-account",
    "client_platform", "chromium_version", "channel", "fp", "web_tab_id",
    "tz_name",
}


def _request(prompt: str = "只回复 OK", **options) -> ChatCompletionRequest:
    return ChatCompletionRequest(
        model=MODEL_KEY,
        messages=[{"role": "user", "content": prompt}],
        reasoning_effort="low",
        max_completion_tokens=64,
        **options,
    )


def _old_web_account() -> Account:
    return Account(
        id="legacy-account",
        cookies={"sessionid": "x", "s_v_web_id": "verify_legacy"},
        device_id="2000000000000000002",
        web_id="2000000000000000002",
        client_profile="web",
        app_id="497858",
        client_version="3.51.3",
        user_agent=WEB_USER_AGENT,
        fingerprint="verify_legacy",
    )


def test_canonical_payload_five_tuple_and_no_sandbox():
    payload = upstream_payload(_request(), model_key=MODEL_KEY)
    option, ext = payload["option"], payload["ext"]
    # Work surface five-tuple, repeated at every place upstream reads it.
    assert option["agent_mode"] == 1
    assert option["conversation_mode"] == 2
    assert option["conversation_init_ext"]["mode_id"] == "3"
    assert option["aggregate_params"]["conversation_mode"] == "2"
    assert option["aggregate_params"]["mode_id"] == "3"
    assert option["aggregate_params"]["agent_mode"] == "1"
    assert option["need_deep_think"] == 10001
    assert ext["agent_mode"] == "1"
    assert ext["use_deep_think"] == "10001"
    assert option["support_lazy_fetch_stream"] is True
    assert option["is_old_user"] is True
    assert option["sse_recv_event_options"] == {"support_chunk_delta": True}
    # Three model_item_key copies and consistent numeric/string effort.
    assert option["conversation_init_ext"]["model_item_key"] == MODEL_KEY
    assert option["model_config"]["model_item_key"] == MODEL_KEY
    assert option["aggregate_params"]["model_item_key"] == MODEL_KEY
    assert option["conversation_init_ext"]["reasoning_effort"] == "3"
    assert option["model_config"]["reasoning_effort"] == 3
    assert option["aggregate_params"]["reasoning_effort"] == "3"
    assert option["conversation_init_ext"].keys() == {"model_item_key", "reasoning_effort", "mode_id"}
    # No Doubao-owned sandbox/task execution.
    assert "general_task_param" not in option and "general_task_param" not in ext
    assert "agent_task_param" not in option["conversation_init_ext"]
    assert "general_task_param" not in payload
    assert "chat_ability" not in payload and "fp" not in ext
    # New-session meta uses 16-digit local id and UUID v1 message ids.
    local_id = payload["client_meta"]["local_conversation_id"]
    assert local_id.startswith("local_")
    assert local_id[6:].isdigit() and len(local_id[6:]) == 16
    message = payload["messages"][0]
    assert message["local_message_id"].split("-")[2].startswith("1")
    assert option["need_create_conversation"] is True
    assert option["conversation_init_option"] == {"project_id": "", "need_ack_conversation": True}
    assert payload["client_meta"]["local_permissions"]


def test_continuation_payload_uses_existing_conversation():
    request = _request(conversation_id="745000000000000123")
    payload = upstream_payload(request, model_key=MODEL_KEY)
    meta, option, ext = payload["client_meta"], payload["option"], payload["ext"]
    assert meta["conversation_id"] == "745000000000000123"
    local_id = meta["local_conversation_id"]
    assert local_id.startswith("local_") and local_id[6:].isdigit()
    assert option["need_create_conversation"] is False
    assert ext["sub_conv_firstmet_type"] == "0"
    assert option["agent_mode"] == 1 and option["conversation_mode"] == 2


def test_canonical_query_matches_captured_desktop_shape():
    transport = DirectTransport(Settings())
    query = transport._query(_old_web_account())
    # Keys are sorted alphabetically, like the desktop client's URLSearchParams.
    parsed = parse_qs(urlsplit("?" + query).query)
    assert set(parsed) == AID_QUERY_KEYS
    assert list(parsed) == sorted(parsed)
    assert parsed["aid"] == parsed["real_aid"] == ["582478"]
    assert parsed["device_platform"] == ["web"]
    assert parsed["web_platform"] == ["desktop"]
    assert parsed["doubao_device_platform"] == ["desktop"]
    assert parsed["client_platform"] == ["pc_client"]
    assert parsed["channel"] == ["win"]
    assert parsed["pc_version"] == parsed["doubao_pc_version"] == [DEFAULT_PC_VERSION]
    assert parsed["device_id"] == parsed["tea_uuid"]
    assert parsed["device_id"][0] != "2000000000000000002"  # reminted, not web id
    assert parsed["web_id"] == ["2000000000000000002"]
    assert parsed["fp"] == ["verify_legacy"]
    assert parsed["web_tab_id"][0] and parsed["web_tab_id"][0] == parse_qs(
        urlsplit("?" + transport._query(_old_web_account())).query
    )["web_tab_id"][0]


def test_canonical_headers_match_captured_desktop_shape():
    transport = DirectTransport(Settings())
    account = _old_web_account()
    body = b'{"probe":true}'
    headers = transport._headers(account, body)
    assert headers["content-length"] == str(len(body))
    assert headers["accept"] == "*/*"
    assert headers["content-type"] == "application/json"
    assert headers["agw-js-conv"] == "str, str"
    assert headers["last-event-id"] == "undefined"
    assert headers["sec-fetch-site"] == "cross-site"
    assert headers["sec-fetch-mode"] == "cors"
    assert headers["sec-fetch-dest"] == "empty"
    assert headers["referer"].endswith("/")
    assert headers["accept-language"].startswith("zh-CN")
    assert headers["priority"] == "u=1, i"
    assert headers["sec-ch-ua-mobile"] == "?0"
    assert 'Chromium";v="147"' in headers["sec-ch-ua"]
    assert headers["user-agent"].endswith(f"SamanthaDoubaoWork/{DEFAULT_PC_VERSION}")
    assert re.fullmatch(r"04-[0-9a-f]{32}-[0-9a-f]{16}-01", headers["x-flow-trace"])
    assert headers["x-flow-trace"] != transport._headers(account, body)["x-flow-trace"]
    # Headers absent from the real capture and known to raise bot scores.
    assert "origin" not in headers
    assert "cookie" not in headers  # per-account cookie jar injects it
    for removed in ("x-request-id", "x-lgw-req-sdk-type", "x-net-sdk-domain-dispatch",
                    "x-ttnet-bypass-decompression", "x-tt-passport-csrf-token"):
        assert removed not in headers


def test_captured_desktop_account_keeps_version_and_identity():
    transport = DirectTransport(Settings())
    account = Account(
        id="desk",
        cookies={"sessionid": "x"},
        device_id="1000000000000000001",
        web_id="2000000000000000002",
        client_profile="desktop",
        app_id="582478",
        client_version="2.41.16",
        user_agent="Mozilla/5.0 Chrome/147.0.7727.149 Safari/537.36 SamanthaDoubaoWork/2.41.16",
    )
    parsed = parse_qs(urlsplit("?" + transport._query(account)).query)
    assert parsed["device_id"] == ["1000000000000000001"]
    assert parsed["web_id"] == ["2000000000000000002"]
    assert parsed["pc_version"] == ["2.41.16"]
    assert parsed["chromium_version"] == ["147.0.7727.149"]
    assert transport._headers(account, b"{}")["user-agent"].endswith("SamanthaDoubaoWork/2.41.16")
    assert effective_device_id(account) == "1000000000000000001"


async def test_import_repairs_old_web_document_idempotently(monkeypatch):
    async def user(cookies, user_agent):
        return {"user_id_str": "123", "name": "旧账号"}

    monkeypatch.setattr(identity, "_fetch_passport_user", user)
    old = {
        "id": "legacy-account",
        "device_id": "2000000000000000002",
        "web_id": "2000000000000000002",
        "client_profile": "web",
        "app_id": "497858",
        "client_version": "3.51.3",
        "user_agent": WEB_USER_AGENT,
        "cookies": {"sessionid": "x", "s_v_web_id": "verify_legacy"},
    }
    first = await identity.complete_import_document(dict(old))
    assert first["client_profile"] == "desktop" and first["app_id"] == "582478"
    assert first["client_version"] == "" and first["user_agent"] == ""
    assert first["device_id"] == stable_device_id("123:0")
    assert first["device_id"] != old["device_id"]
    assert first["web_id"] == old["web_id"]
    assert first["fingerprint"] == "verify_legacy"
    second = await identity.complete_import_document(dict(old))
    third = await identity.complete_import_document(dict(first))
    assert second["device_id"] == third["device_id"] == first["device_id"]
    assert second["web_id"] == third["web_id"] == first["web_id"]


def test_panel_probe_uses_work_identity_without_refreshing_web_context(tmp_path, monkeypatch):
    async def forbidden_context(*args, **kwargs):  # pragma: no cover
        raise AssertionError("面板测试不得再用网页上下文覆盖桌面身份")

    monkeypatch.setattr("doubao_work2api.app._fetch_web_context", forbidden_context)
    app = create_app(Settings(api_key="k", admin_password="p",
                              accounts_dir=tmp_path / "accounts", data_dir=tmp_path / "data"))
    payloads = []

    class Transport:
        async def stream(self, account, payload):
            payloads.append(payload)
            yield {"_event": "CHUNK_DELTA", "text": "OK"}

    app.state.service.transport = Transport()
    with TestClient(app) as client:
        assert client.post("/admin/login", json={"password": "p"}).status_code == 200
        assert client.post("/admin/accounts/import", json={"complete_context": False, "account": {
            "id": "legacy-account",
            "device_id": "2000000000000000002",
            "web_id": "2000000000000000002",
            "client_profile": "web",
            "app_id": "497858",
            "client_version": "3.51.3",
            "user_agent": WEB_USER_AGENT,
            "cookies": {"sessionid": "private", "s_v_web_id": "verify_legacy"},
        }}).status_code == 200
        result = client.post("/admin/accounts/legacy-account/test")
    assert result.status_code == 200 and result.json()["ok"] is True
    assert len(payloads) == 1
    option = payloads[0]["option"]
    assert option["agent_mode"] == 1 and option["conversation_mode"] == 2
    assert option["need_deep_think"] == 10001 and option["aggregate_params"]["agent_mode"] == "1"
    assert "general_task_param" not in option
    assert "private" not in result.text
    # Probe no longer mutates the account identity.
    account = app.state.pool.find("legacy-account")
    assert account.client_profile == "web" and account.device_id == "2000000000000000002"


async def test_upstream_heartbeats_reset_idle_timeout(monkeypatch):
    class HeartbeatOnlyThenAnswer(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(4):
                await asyncio.sleep(0.025)
                yield b'event: SSE_HEARTBEAT\ndata: {}\n\n'
            yield b'event: CHUNK_DELTA\ndata: {"text":"OK"}\n\n'
            yield b'event: SSE_REPLY_END\ndata: {"end_type":3}\n\n'

    async def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              stream=HeartbeatOnlyThenAnswer())

    transport = DirectTransport(Settings(
        upstream_base="https://upstream.test",
        request_timeout_seconds=0.08,  # total runtime > idle cap; heartbeats keep it alive
        min_request_interval_seconds=0,
    ))
    def create(account):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 cookies=account.cookies)
    monkeypatch.setattr(transport, "_create_client", create)
    account = Account(id="one", cookies={"sessionid": "x"},
                      device_id="1000000000000000001", web_id="2000000000000000002")
    try:
        events = [event async for event in transport.stream(account, {"synthetic": True})]
    finally:
        await transport.close()
    assert any(event.get("_event") == "CHUNK_DELTA" and event.get("text") == "OK" for event in events)


def test_chat_stream_sends_preflight_ping_for_slow_first_token(tmp_path, monkeypatch):
    from doubao_work2api import app as app_module

    monkeypatch.setattr(app_module, "PREFLIGHT_GRACE_SECONDS", 0.05)
    app = create_app(Settings(api_key="k", admin_password="p",
                              accounts_dir=tmp_path / "accounts", data_dir=tmp_path / "data"))

    class SlowFirstTokenTransport:
        async def stream(self, account, payload):
            yield {"_event": "SSE_ACK",
                   "ack_client_meta": {"conversation_id": "c", "section_id": "s"}}
            await asyncio.sleep(0.16)
            yield {"_event": "CHUNK_DELTA", "text": "OK"}
            yield {"_event": "SSE_REPLY_END", "end_type": 3}

    app.state.service.transport = SlowFirstTokenTransport()
    with TestClient(app) as client:
        assert client.post("/admin/login", json={"password": "p"}).status_code == 200
        assert client.post("/admin/accounts/import", json={"complete_context": False, "account": {
            "id": "one", "device_id": "1000000000000000001", "web_id": "2000000000000000002",
            "cookies": {"sessionid": "x"},
        }}).status_code == 200
        with client.stream(
            "POST", "/v1/chat/completions",
            headers={"Authorization": "Bearer k"},
            json={"model": MODEL_KEY, "stream": True,
                  "messages": [{"role": "user", "content": "hi"}]},
        ) as response:
            assert response.status_code == 200
            body = "".join(response.iter_text())
    assert body.startswith(": ping\n\n")
    assert '"role":"assistant"' in body.replace(" ", "")
    assert '"content":"OK"' in body.replace(" ", "")
    assert body.rstrip().endswith("data: [DONE]")
