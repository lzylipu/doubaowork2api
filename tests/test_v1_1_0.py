"""v1.1.0: canonical account identity, offline-scan normalization, metadata cleanup."""
from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from doubao_work2api import __version__
from doubao_work2api import app as app_module
from doubao_work2api import identity
from doubao_work2api.accounts import AccountPool
from doubao_work2api.app import create_app
from doubao_work2api.config import Settings
from doubao_work2api.offline import default_user_data_dir
from doubao_work2api.transport import WEB_USER_AGENT

ROOT = Path(__file__).resolve().parent.parent


async def test_complete_import_document_builds_canonical_web_identity(monkeypatch):
    async def user(cookies, user_agent):
        assert cookies["sessionid"] == "session-1"
        return {"user_id_str": "10086", "name": "测试账号", "passport_enterprise_user_type": "2"}

    calls = []

    async def context(cookies, user_agent):
        calls.append(user_agent)
        return {
            "web_id": "web-888",
            "app_id": "497858",
            "client_version": "3.51.3",
            "client_profile": "web",
        }

    monkeypatch.setattr(identity, "_fetch_passport_user", user)
    result = await identity.complete_import_document(
        {"cookie": "sessionid=session-1; s_v_web_id=verify_fp"},
        context_fetcher=context,
    )
    assert result["cookies"] == {"sessionid": "session-1", "s_v_web_id": "verify_fp"}
    assert result["client_profile"] == "web"
    assert result["app_id"] == "497858"
    assert result["client_version"] == "3.51.3"
    assert result["web_id"] == "web-888"
    assert result["device_id"] == "web-888"
    assert result["fingerprint"] == "verify_fp"
    assert result["user_agent"] == WEB_USER_AGENT
    assert result["identity_id"] == "10086:2"
    assert result["name"] == "测试账号"
    assert calls == [WEB_USER_AGENT]


async def test_complete_import_document_converts_captured_desktop_identity(monkeypatch):
    async def user(cookies, user_agent):
        return {"user_id_str": "42"}

    async def context(cookies, user_agent):
        assert "Samantha" not in user_agent
        return {"web_id": "web-999", "app_id": "497858", "client_version": "3.52.0", "client_profile": "web"}

    monkeypatch.setattr(identity, "_fetch_passport_user", user)
    result = await identity.complete_import_document(
        {
            "client_profile": "desktop",
            "device_id": "desktop-device",
            "web_id": "old-web",
            "app_id": "582478",
            "user_agent": "Mozilla/5.0 Chrome/147.0.0.0 Safari/537.36 SamanthaDoubaoWork/2.36.11",
            "cookies": {"sessionid": "session-2"},
        },
        context_fetcher=context,
    )
    assert result["client_profile"] == "web"
    assert result["device_id"] == result["web_id"] == "web-999"
    assert result["user_agent"] == WEB_USER_AGENT
    assert result["fingerprint"] == ""


async def test_complete_import_document_rejects_not_logged_in_cookie(monkeypatch):
    async def user(cookies, user_agent):
        return {}

    async def context(cookies, user_agent):  # pragma: no cover - must not be called
        raise AssertionError("context must not be fetched for an unauthenticated cookie")

    monkeypatch.setattr(identity, "_fetch_passport_user", user)
    with pytest.raises(ValueError, match="未登录"):
        await identity.complete_import_document({"cookies": {"sessionid": "bad"}}, context_fetcher=context)


async def test_desktop_scan_normalizes_before_upsert_and_preserves_metadata(tmp_path, monkeypatch):
    from doubao_work2api import desktop

    pool = AccountPool(tmp_path / "accounts")
    existing = await pool.upsert({"id": "old", "name": "保留名称", "cookies": {"sessionid": "same"}})
    raw = {
        "device_id": "desktop-device",
        "web_id": "desktop-web",
        "client_profile": "desktop",
        "client_version": "2.36.11",
        "user_agent": "SamanthaDoubaoWork/2.36.11",
    }

    class FakeIdentity:
        cookies = {"sessionid": "same", "s_v_web_id": "verify_raw"}
        device_id = raw["device_id"]
        web_id = raw["web_id"]

    monkeypatch.setattr(desktop, "scan_offline_account", lambda: FakeIdentity())
    seen = []

    async def normalize(document):
        seen.append(dict(document))
        return {
            **document,
            "cookies": {"sessionid": "same"},
            "client_profile": "web",
            "app_id": "497858",
            "client_version": "3.51.3",
            "web_id": "web-normalized",
            "device_id": "web-normalized",
            "fingerprint": "verify_raw",
            "user_agent": WEB_USER_AGENT,
        }

    result = await desktop.scan_desktop_account(pool, normalize=normalize)
    assert seen and seen[0]["client_profile"] == "desktop"
    assert result.account.id == existing.id
    assert result.account.client_profile == "web"
    assert result.account.app_id == "497858"
    assert result.account.device_id == "web-normalized"
    assert result.account.name == "保留名称"


async def test_desktop_scan_does_not_store_when_normalization_fails(tmp_path, monkeypatch):
    from doubao_work2api import desktop

    pool = AccountPool(tmp_path / "accounts")

    class FakeIdentity:
        cookies = {"sessionid": "bad"}
        device_id = "d"
        web_id = "w"

    monkeypatch.setattr(desktop, "scan_offline_account", lambda: FakeIdentity())

    async def normalize(document):
        raise ValueError("未登录")

    with pytest.raises(ValueError, match="未登录"):
        await desktop.scan_desktop_account(pool, normalize=normalize)
    assert pool.accounts == []


def test_offline_default_dir_probes_legacy_doubao_location(tmp_path, monkeypatch):
    legacy = tmp_path / "Doubao" / "User Data"
    (legacy / "Default" / "Network").mkdir(parents=True)
    (legacy / "Default" / "Network" / "Cookies").write_bytes(b"x")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert default_user_data_dir() == legacy

    newer = tmp_path / "DoubaoWork" / "User Data"
    (newer / "Default" / "Network").mkdir(parents=True)
    (newer / "Default" / "Network" / "Cookies").write_bytes(b"x")
    assert default_user_data_dir() == newer


def test_scan_offline_route_normalizes_and_hides_cookies(tmp_path, monkeypatch):
    settings = Settings(
        admin_password="admin",
        accounts_dir=tmp_path / "accounts",
        data_dir=tmp_path / "data",
    )

    class FakeIdentity:
        cookies = {"sessionid": "scan-secret", "s_v_web_id": "verify_scan"}
        device_id = "desktop-device"
        web_id = "desktop-web"
        client_version = "2.36.11"
        user_agent = "Mozilla/5.0 Chrome/147.0.0.0 Safari/537.36 SamanthaDoubaoWork/2.36.11"

    monkeypatch.setattr("doubao_work2api.desktop.scan_offline_account", lambda: FakeIdentity())

    async def fake_user(cookies, user_agent):
        return {"user_id_str": "777", "name": "离线账号"}

    async def fake_context(cookies, user_agent):
        return {"web_id": "web-scan", "app_id": "497858", "client_version": "3.51.3", "client_profile": "web"}

    monkeypatch.setattr(identity, "_fetch_passport_user", fake_user)
    monkeypatch.setattr(app_module, "_fetch_web_context", fake_context)
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.post("/admin/login", json={"password": "admin"}).status_code == 200
        response = client.post("/admin/accounts/scan-offline")
    assert response.status_code == 200
    assert "scan-secret" not in response.text
    assert response.json()["account"]["id"].startswith("account-")
    account = app.state.pool.accounts[0]
    assert account.client_profile == "web"
    assert account.app_id == "497858"
    assert account.device_id == account.web_id == "web-scan"
    assert account.user_agent == WEB_USER_AGENT
    assert account.name == "离线账号"


def test_scan_offline_route_returns_409_when_normalization_fails(tmp_path, monkeypatch):
    settings = Settings(
        admin_password="admin",
        accounts_dir=tmp_path / "accounts",
        data_dir=tmp_path / "data",
    )

    class FakeIdentity:
        cookies = {"sessionid": "bad"}
        device_id = "d"
        web_id = "w"

    monkeypatch.setattr("doubao_work2api.desktop.scan_offline_account", lambda: FakeIdentity())

    async def fake_user(cookies, user_agent):
        return {}

    monkeypatch.setattr(identity, "_fetch_passport_user", fake_user)
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.post("/admin/login", json={"password": "admin"}).status_code == 200
        response = client.post("/admin/accounts/scan-offline")
    assert response.status_code == 409
    assert "未登录" in response.json()["detail"]
    assert app.state.pool.accounts == []


def test_project_metadata_and_branding_are_consistent():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    assert project["name"] == "doubaowork2api"
    assert project["dynamic"] == ["version"]
    assert pyproject["tool"]["setuptools"]["dynamic"]["version"] == {"attr": "doubao_work2api.__version__"}
    assert project["authors"] == [{"name": "lzylipu"}]
    assert all("niyouqianma" not in url for url in project["urls"].values())
    assert all("lzylipu/doubaowork2api" in url for url in project["urls"].values())

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    index = (ROOT / "doubao_work2api" / "web" / "index.html").read_text(encoding="utf-8")
    assert "niyouqianma" not in readme and "niyouqianma" not in index
    assert "1.0.0" not in readme and "1.0.0" not in index
    assert "docs/ACCOUNTS.md" in readme
    assert (ROOT / "docs" / "ACCOUNTS.md").is_file()
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"## v{__version__}" in changelog