"""Risk-control hygiene: stable identity, pacing, cooldown semantics."""
from __future__ import annotations

import asyncio
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from doubao_work2api.accounts import Account, AccountPool
from doubao_work2api.app import create_app
from doubao_work2api.config import Settings
from doubao_work2api.transport import DirectTransport, _chromium_version


def test_chromium_version_follows_user_agent():
    assert _chromium_version("Mozilla/5.0 Chrome/159.0.0.0 Safari/537.36") == "159.0.0.0"
    assert _chromium_version("") == "147.0.0.0"


async def test_streams_are_serialized_with_gap(monkeypatch):
    transport = DirectTransport(Settings(upstream_base="https://upstream.test",
                                         min_request_interval_seconds=0.05))
    active = 0
    peak = 0
    order = []

    async def fake_unlocked(account, payload):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        order.append("start")
        try:
            await asyncio.sleep(0.01)
            yield {"ok": True}
        finally:
            active -= 1

    monkeypatch.setattr(transport, "_stream_unlocked", fake_unlocked)
    account = Account(id="one", cookies={}, device_id="d", web_id="w")

    async def run():
        return [event async for event in transport.stream(account, {})]

    started = time.monotonic()
    await asyncio.gather(run(), run())
    assert peak == 1  # overlapping upstream streams never happen
    assert time.monotonic() - started >= 0.05  # second turn waited the gap


def test_frequency_block_is_recoverable_not_verification():
    account = Account(id="one", cookies={}, device_id="d", web_id="w")
    account.error_code = "710022002"
    assert account.failure_type == ""
    account.error_code = "710022004"
    account.cooldown_until = time.time() + 60
    assert account.failure_type == "needs_verification"
    assert not account.available


def test_challenge_cooldown_expires_and_auto_recovers():
    account = Account(id="one", cookies={}, device_id="d", web_id="w")
    account.error_code = "710022004"
    account.cooldown_until = time.time() - 1
    assert account.failure_type == "" and account.available


async def test_mark_challenge_sets_cooldown(tmp_path):
    pool = AccountPool(tmp_path, challenge_cooldown_seconds=1800)
    account = Account(id="one", cookies={"sessionid": "x"}, device_id="d", web_id="w")
    account.source_path = tmp_path / "one.json"
    pool._accounts = [account]
    pool.mark_challenge(account, "verify", "710022004")
    assert account.error_code == "710022004"
    assert 1700 < account.cooldown_until - time.time() <= 1800
    assert account.failure_type == "needs_verification"


def test_cookie_update_keeps_device_id_and_refreshes_web_context(tmp_path, monkeypatch):
    async def fake_context(cookies, user_agent):
        return {"web_id": "999", "app_id": "497858", "client_version": "3.52.0",
                "client_profile": "web"}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"data": {"user_id_str": "123", "name": "测试账号"}}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            self.cookies = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, *args, **kwargs):
            return FakeResponse()

    monkeypatch.setattr("doubao_work2api.identity.httpx.AsyncClient", FakeClient)
    monkeypatch.setattr("doubao_work2api.app._fetch_web_context", fake_context)
    app = create_app(Settings(api_key="k", admin_password="p",
                              accounts_dir=tmp_path / "accounts", data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        assert client.post("/admin/login", json={"password": "p"}).status_code == 200
        result = client.post("/admin/accounts/import", json={"account": {
            "id": "one", "device_id": "device-real", "web_id": "old-web",
            "cookies": {"sessionid": "first"},
        }})
        assert result.status_code == 200
        response = client.post("/admin/accounts/one/cookie",
                               json={"cookie": "sessionid=second; s_v_web_id=verify_new"})
        assert response.status_code == 200
        account = app.state.pool.find("one")
        assert account.device_id == "device-real"  # never rotated
        assert account.web_id == "999"  # refreshed from the official page
        assert account.client_version == "3.52.0"
        assert account.fingerprint == "verify_new"


async def test_cookie_only_import_keeps_existing_device_id(tmp_path, monkeypatch):
    from doubao_work2api.app import _complete_import_document

    async def fake_context(cookies, user_agent):
        return {"web_id": "555", "app_id": "497858", "client_version": "3.51.3",
                "client_profile": "web"}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"data": {"user_id_str": "123", "name": "测试账号"}}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            self.cookies = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, *args, **kwargs):
            return FakeResponse()

    monkeypatch.setattr("doubao_work2api.identity.httpx.AsyncClient", FakeClient)
    monkeypatch.setattr("doubao_work2api.app._fetch_web_context", fake_context)
    # Existing device id supplied -> preserved; web id comes from the page.
    document = await _complete_import_document({
        "id": "one", "device_id": "device-real",
        "cookie": "sessionid=abc; s_v_web_id=verify_new",
    })
    target = document["account"] if "account" in document else document
    assert target["device_id"] == "device-real"
    assert target["web_id"] == "555"
    assert target["fingerprint"] == "verify_new"
