"""v1.0.11 behaviour: 710022004 retry + cooldown, HTTP-visible pre-stream
errors, OpenAI-shaped /v1 errors, re-enabling re-imported accounts, web UA."""
from __future__ import annotations

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from doubao_work2api import service as service_module
from doubao_work2api.accounts import Account, AccountPool
from doubao_work2api.app import _complete_import_document, create_app
from doubao_work2api.config import Settings
from doubao_work2api.errors import AccountBusyError, UpstreamChallengeError
from doubao_work2api.models import ChatCompletionRequest
from doubao_work2api.service import ChatService
from doubao_work2api.transport import (
    WEB_USER_AGENT, DirectTransport, classify_body_error,
)


@pytest.fixture(autouse=True)
def fast_challenge_retries(monkeypatch):
    monkeypatch.setattr(service_module, "CHALLENGE_RETRY_DELAYS", (0.0, 0.0, 0.0))


def configured(tmp_path):
    return Settings(api_key="test-api-key", admin_password="test-admin-password",
                    accounts_dir=tmp_path / "accounts", data_dir=tmp_path / "data")


def login(client):
    assert client.post("/admin/login", json={"password": "test-admin-password"}).status_code == 200


def add_account(client, account_id):
    result = client.post("/admin/accounts/import", json={"complete_context": False, "account": {
        "id": account_id, "device_id": "device-" + account_id, "web_id": "web-" + account_id,
        "cookies": {"sessionid": "credential-" + account_id},
    }})
    assert result.status_code == 200 and result.json()["created"] == 1


class ScriptedTransport:
    """Raises 710022004 for the first ``failures`` calls of each account."""

    def __init__(self, failures=0, text="OK"):
        self.failures = failures
        self.text = text
        self.calls: list[str] = []

    async def stream(self, account, payload):
        self.calls.append(account.id)
        if self.calls.count(account.id) <= self.failures:
            raise UpstreamChallengeError("Doubao requires account verification (710022004).",
                                         code="710022004")
        yield {"_event": "CHUNK_DELTA", "text": self.text}


async def test_challenge_is_retried_on_same_account_and_recovers(tmp_path):
    pool = AccountPool(tmp_path / "accounts")
    pool._accounts = [Account(id="one", cookies={"sessionid": "x"}, device_id="d", web_id="w")]
    transport = ScriptedTransport(failures=1, text="RECOVERED")
    service = ChatService(pool, transport, model_key="unused", app_id="test",
                          workspace_root=tmp_path / "work")
    request = ChatCompletionRequest(messages=[{"role": "user", "content": "hi"}])
    result = await service.complete(request)
    assert result["choices"][0]["message"]["content"] == "RECOVERED"
    assert transport.calls == ["one", "one"]
    account = pool.accounts[0]
    assert account.available and account.error_code == "" and account.cooldown_until == 0.0


async def test_exhausted_challenge_marks_cooldown_without_fanout(tmp_path):
    pool = AccountPool(tmp_path / "accounts", challenge_cooldown_seconds=1800)
    pool._accounts = [
        Account(id="one", cookies={"sessionid": "a"}, device_id="da", web_id="wa"),
        Account(id="two", cookies={"sessionid": "b"}, device_id="db", web_id="wb"),
    ]
    for account in pool.accounts:
        account.source_path = tmp_path / "accounts" / f"{account.id}.json"
    transport = ScriptedTransport(failures=99)
    service = ChatService(pool, transport, model_key="unused", app_id="test",
                          workspace_root=tmp_path / "work")
    request = ChatCompletionRequest(messages=[{"role": "user", "content": "hi"}])
    with pytest.raises(UpstreamChallengeError) as raised:
        await service.complete(request)
    assert raised.value.code == "710022004"
    assert transport.calls == ["one"] * 4  # first attempt + 3 same-account retries
    one, two = pool.accounts
    assert one.failure_type == "needs_verification" and not one.available
    assert 1700 < one.cooldown_until - time.time() <= 1800
    assert two.error_code == "" and two.available and two.cooldown_until == 0.0


async def test_challenge_partial_output_is_not_retried(tmp_path):
    class PartialTransport:
        def __init__(self):
            self.calls = 0

        async def stream(self, account, payload):
            self.calls += 1
            yield {"_event": "CHUNK_DELTA", "text": "HALF"}
            raise UpstreamChallengeError("verify", code="710022004")

    pool = AccountPool(tmp_path / "accounts")
    pool._accounts = [Account(id="one", cookies={"sessionid": "x"}, device_id="d", web_id="w")]
    transport = PartialTransport()
    service = ChatService(pool, transport, model_key="unused", app_id="test",
                          workspace_root=tmp_path / "work")
    request = ChatCompletionRequest(messages=[{"role": "user", "content": "hi"}], stream=True)
    received = []
    with pytest.raises(UpstreamChallengeError):
        async for chunk in service.stream(request):
            received.append(chunk)
    assert transport.calls == 1
    assert any("HALF" in chunk for chunk in received)


def test_stream_challenge_returns_429_with_retry_after(tmp_path):
    app = create_app(configured(tmp_path))
    app.state.service.transport = ScriptedTransport(failures=99)
    with TestClient(app) as client:
        login(client)
        add_account(client, "one")
        headers = {"Authorization": "Bearer test-api-key"}
        response = client.post("/v1/chat/completions", headers=headers, json={
            "messages": [{"role": "user", "content": "hi"}], "stream": True,
        })
        assert response.status_code == 429
        assert response.headers["retry-after"] == "1800"
        body = response.json()
        assert body["error"]["type"] == "rate_limit_error"
        assert body["error"]["code"] == "710022004"
        account = app.state.pool.find("one")
        assert account.failure_type == "needs_verification"


def test_stream_without_account_returns_503_not_200(tmp_path):
    app = create_app(configured(tmp_path))
    app.state.service.transport = ScriptedTransport()
    with TestClient(app) as client:
        headers = {"Authorization": "Bearer test-api-key"}
        response = client.post("/v1/chat/completions", headers=headers, json={
            "messages": [{"role": "user", "content": "hi"}], "stream": True,
        })
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "no_available_account"


def test_stream_still_returns_200_when_account_works(tmp_path):
    app = create_app(configured(tmp_path))
    app.state.service.transport = ScriptedTransport(failures=0, text="STREAM_OK")
    with TestClient(app) as client:
        login(client)
        add_account(client, "one")
        headers = {"Authorization": "Bearer test-api-key"}
        response = client.post("/v1/chat/completions", headers=headers, json={
            "messages": [{"role": "user", "content": "hi"}], "stream": True,
        })
        assert response.status_code == 200
        assert "STREAM_OK" in response.text
        assert response.text.rstrip().endswith("data: [DONE]")


def test_model_not_allowed_is_openai_shaped_error(tmp_path):
    app = create_app(configured(tmp_path))
    app.state.service.transport = ScriptedTransport()
    with TestClient(app) as client:
        login(client)
        add_account(client, "one")
        created = client.post("/admin/keys", json={"name": "narrow", "models": ["seed-lite-7b"]})
        key = created.json()["key"]
        response = client.post("/v1/chat/completions", headers={"Authorization": "Bearer " + key},
                               json={"model": "person-deepseek-v4-pro-ga-260813",
                                     "messages": [{"role": "user", "content": "hi"}]})
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "model_not_allowed"
        assert response.json()["error"]["type"] == "invalid_request_error"


def test_value_error_handler_uses_openai_envelope_only_on_v1(tmp_path):
    app = create_app(configured(tmp_path))

    async def boom():
        raise ValueError("bad value")

    app.add_api_route("/v1/__boom", boom, methods=["GET"])
    app.add_api_route("/admin/__boom", boom, methods=["GET"])
    with TestClient(app) as client:
        api = client.get("/v1/__boom")
        assert api.status_code == 400
        assert api.json() == {"error": {"message": "bad value", "type": "invalid_request_error",
                                        "param": None, "code": "invalid_request"}}
        admin = client.get("/admin/__boom")
        assert admin.status_code == 400 and admin.json() == {"detail": "bad value"}


async def test_new_cookie_reenables_auth_disabled_account(tmp_path):
    pool = AccountPool(tmp_path / "accounts")
    account = await pool.upsert({"id": "one", "device_id": "d", "web_id": "w",
                                 "cookies": {"sessionid": "old"}})
    await pool.set_enabled("one", False)
    account.error_code = "401"
    pool._persist_update(account, account)
    refreshed = await pool.upsert({"id": "one", "device_id": "d", "web_id": "w",
                                   "cookies": {"sessionid": "new"}})
    assert refreshed.enabled is True
    assert refreshed.error_code == ""


async def test_same_cookie_does_not_reenable_auth_disabled_account(tmp_path):
    pool = AccountPool(tmp_path / "accounts")
    account = await pool.upsert({"id": "one", "device_id": "d", "web_id": "w",
                                 "cookies": {"sessionid": "old"}})
    account.error_code = "401"
    await pool.set_enabled("one", False)
    again = await pool.upsert({"id": "one", "device_id": "d", "web_id": "w",
                               "cookies": {"sessionid": "old"}})
    assert again.enabled is False


async def test_new_cookie_does_not_reenable_manually_disabled_account(tmp_path):
    pool = AccountPool(tmp_path / "accounts")
    await pool.upsert({"id": "one", "device_id": "d", "web_id": "w",
                       "cookies": {"sessionid": "old"}, "enabled": False})
    again = await pool.upsert({"id": "one", "device_id": "d", "web_id": "w",
                               "cookies": {"sessionid": "new"}})
    assert again.enabled is False


def test_710010702_is_classified_as_challenge():
    with pytest.raises(UpstreamChallengeError) as raised:
        classify_body_error({"error_code": 710010702})
    assert raised.value.code == "710010702"
    account = Account(id="one", cookies={}, device_id="d", web_id="w")
    account.error_code = "710010702"
    account.cooldown_until = time.time() + 60
    assert account.failure_type == "needs_verification"


def test_transport_aid_defaults_by_profile(tmp_path):
    settings = Settings(upstream_base="https://upstream.test")
    transport = DirectTransport(settings)
    web = Account(id="w", cookies={}, device_id="d", web_id="wid", client_profile="web")
    desktop = Account(id="d", cookies={}, device_id="d", web_id="wid", client_profile="desktop")
    explicit = Account(id="e", cookies={}, device_id="d", web_id="wid",
                       client_profile="web", app_id="497858")
    assert "aid=497858" in transport._query(web) and "real_aid=497858" in transport._query(web)
    assert "web_platform=browser" in transport._query(web)
    assert "chromium_version" not in transport._query(web)
    assert "aid=582478" in transport._query(desktop) and "real_aid=582478" in transport._query(desktop)
    assert "aid=497858" in transport._query(explicit)


async def test_queue_timeout_raises_account_busy(tmp_path, monkeypatch):
    transport = DirectTransport(Settings(upstream_base="https://upstream.test",
                                         min_request_interval_seconds=5.0,
                                         queue_wait_seconds=1.0))
    gate = asyncio.Event()

    async def slow_unlocked(account, payload):
        gate.set()
        await asyncio.sleep(2.0)
        yield {"ok": True}

    monkeypatch.setattr(transport, "_stream_unlocked", slow_unlocked)
    account = Account(id="one", cookies={}, device_id="d", web_id="w")

    async def run():
        return [event async for event in transport.stream(account, {})]

    first = asyncio.create_task(run())
    await asyncio.wait_for(gate.wait(), timeout=2)
    with pytest.raises(AccountBusyError) as raised:
        await run()
    assert raised.value.code == "account_queue_timeout"
    assert raised.value.retry_after == 10
    await first


async def test_captured_desktop_import_switches_to_web_identity_and_browser_ua(tmp_path, monkeypatch):
    async def fake_context(cookies, user_agent):
        assert "Samantha" not in user_agent
        return {"web_id": "web-777", "app_id": "497858", "client_version": "3.51.3",
                "client_profile": "web"}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"data": {"user_id_str": "123", "name": "桌面导出"}}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            self.cookies = {}
            self.headers = kwargs.get("headers", {})

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, *args, **kwargs):
            return FakeResponse()

    monkeypatch.setattr("doubao_work2api.identity.httpx.AsyncClient", FakeClient)
    monkeypatch.setattr("doubao_work2api.app._fetch_web_context", fake_context)
    document = {
        "id": "desk", "device_id": "desktop-device", "web_id": "desktop-web",
        "client_profile": "desktop", "app_id": "582478",
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) SamanthaDoubao/2.38.8",
        "cookies": {"sessionid": "captured", "s_v_web_id": "verify_captured"},
    }
    result = await _complete_import_document(document)
    assert result["client_profile"] == "web"
    assert result["app_id"] == "497858"
    assert result["user_agent"] == WEB_USER_AGENT
    assert result["device_id"] == "web-777"
    assert result["web_id"] == "web-777"
    assert result["fingerprint"] == "verify_captured"


def test_qr_login_stores_browser_user_agent():
    import inspect
    from doubao_work2api import qr_login
    source = inspect.getsource(qr_login)
    assert "'user_agent': WEB_USER_AGENT" in source
    assert "Samantha" not in WEB_USER_AGENT