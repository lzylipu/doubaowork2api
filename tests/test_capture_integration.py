"""Capture tooling, offline identity parsing and client integration hints."""
from __future__ import annotations

import io
import json

import pytest
import zipfile

from fastapi.testclient import TestClient

from doubao_work2api.app import create_app
from doubao_work2api.config import Settings
from doubao_work2api.offline import _local_storage_identity
from doubao_work2api.responses import responses_to_chat


def test_capture_windows_zip_endpoint_requires_admin_and_bundles_scripts(tmp_path):
    app = create_app(Settings(api_key="k", admin_password="p",
                              accounts_dir=tmp_path / "accounts", data_dir=tmp_path / "data"))
    with TestClient(app) as client:
        assert client.get("/admin/capture/windows.zip").status_code == 401
        assert client.post("/admin/login", json={"password": "p"}).status_code == 200
        response = client.get("/admin/capture/windows.zip")
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            names = set(archive.namelist())
        assert {"capture-windows.cmd", "capture_windows.py"} <= names
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            script = archive.read("capture-windows.cmd")
        # Windows cmd.exe breaks on UTF-8/LF batch files: must stay ASCII + CRLF
        assert all(byte < 128 for byte in script)
        assert b"\r\n" in script and script.count(b"\n") == script.count(b"\r\n")


def _load_capture_script():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "scripts" / "windows" / "capture_windows.py"
    spec = importlib.util.spec_from_file_location("capture_windows_script", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_capture_script_detects_default_profile_with_cookies(tmp_path, monkeypatch):
    module = _load_capture_script()
    user_data = tmp_path / "Doubao" / "User Data"
    (user_data / "Default" / "Network").mkdir(parents=True)
    (user_data / "Local State").write_text("{}", encoding="utf-8")
    (user_data / "Default" / "Network" / "Cookies").write_bytes(b"sqlite")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))

    location = module.probe_location(None)
    assert location["data_dir"] == user_data
    assert module._profile_dir(location["data_dir"]) == user_data / "Default"
    # pasting the profile folder itself also works
    assert module.probe_location(str(user_data / "Default"))["data_dir"] == user_data


def test_capture_script_decrypts_chromium_v10_cookie_without_cryptography():
    """Pure-python AES-256-GCM must decrypt Chromium v10 cookies with no third-party libs."""
    module = _load_capture_script()
    key = bytes(range(32))
    blob = bytes.fromhex(
        "763130101112131415161718191a1b"
        "76cecd6cd60dd3bdf92d75bfc89578658cd0ebc4f4d66eef64512f954968355d"
        "268c256a93df31820706e432e4ea7d4467d93407cee8369dd7775f125af18dd3d"
        "0832d5ace389fb988c235"
    )
    assert module._decrypt_cookie(blob, key) == "verify_my0vcnrn_test-cookie"
    tampered = blob[:-1] + bytes([blob[-1] ^ 1])
    with pytest.raises(Exception):
        module._decrypt_cookie(tampered, key)


def test_responses_prompt_cache_key_is_used_as_conversation_hint_only():
    request = responses_to_chat(
        {"input": "hello", "prompt_cache_key": "sess-abc"},
        "deepseek-v4.1-flash",
    )
    assert request._conversation_hint == "sess-abc"
    # never forwarded upstream as a real option
    assert "prompt_cache_key" not in request.model_dump()


def test_local_storage_identity_reads_device_id_and_version(tmp_path):
    profile = tmp_path
    leveldb = profile / "Local Storage" / "leveldb"
    leveldb.mkdir(parents=True)
    record = (
        b"_https://www.doubao.com\x00\x01client_device_info"
        + json.dumps({"deviceId": "1000000000000000001", "clientVersion": "3.51.3",
                      "chromiumVersion": "147.0.7727.149", "appChannel": "win",
                      "userAgent": "Mozilla/5.0 Chrome/147.0.7727.149 Safari/537.36"})
        .encode("utf-8")
        + b"_https://www.doubao.com\x00\x01samantha_web_web_id"
        + json.dumps({"web_id": "2000000000000000002"}).encode("utf-8")
    )
    (leveldb / "000003.log").write_bytes(record)
    identity = _local_storage_identity(profile)
    assert identity["device_id"] == "1000000000000000001"
    assert identity["web_id"] == "2000000000000000002"
    assert identity["client_version"] == "3.51.3"
    assert identity["chromium_version"] == "147.0.7727.149"
    assert identity["channel"] == "win"


def test_responses_streaming_logs_success_not_interrupted(tmp_path):
    app = create_app(Settings(api_key="k", admin_password="p",
                              accounts_dir=tmp_path / "accounts", data_dir=tmp_path / "data"))

    class Transport:
        async def stream(self, account, payload):
            yield {"_event": "CHUNK_DELTA", "text": "OK"}

    app.state.service.transport = Transport()
    with TestClient(app) as client:
        assert client.post("/admin/login", json={"password": "p"}).status_code == 200
        assert client.post("/admin/accounts/import", json={"complete_context": False, "account": {
            "id": "one", "device_id": "d", "web_id": "w",
            "cookies": {"sessionid": "secret"},
        }}).status_code == 200
        with client.stream("POST", "/v1/responses", headers={"Authorization": "Bearer k"},
                           json={"model": "seed-lite-7b", "input": "hi", "stream": True}) as response:
            assert response.status_code == 200
            body = "".join(response.iter_text())
        assert "response.completed" in body
        log = client.get("/admin/logs").json()["data"][0]
        assert log["status"] == "success", log


def test_capture_script_bundle_imports_via_account_import(tmp_path):
    app = create_app(Settings(api_key="k", admin_password="p",
                              accounts_dir=tmp_path / "accounts", data_dir=tmp_path / "data"))
    bundle = {
        "format": "doubaowork-account/export/v1",
        "source": "offline",
        "account": {
            "cookies": {"sessionid": "secret-value", "s_v_web_id": "verify_test"},
            "device_id": "1000000000000000001",
            "web_id": "2000000000000000002",
            "client_profile": "desktop",
            "client_version": "3.51.3",
            "fingerprint": "verify_test",
        },
    }
    with TestClient(app) as client:
        assert client.post("/admin/login", json={"password": "p"}).status_code == 200
        response = client.post("/admin/accounts/import",
                               json={"account": bundle["account"], "complete_context": False})
        assert response.status_code == 200
        imported = response.json()["imported"]
        assert len(imported) == 1
        account = app.state.pool.find(imported[0])
        assert account.device_id == "1000000000000000001"
        assert account.web_id == "2000000000000000002"
        assert account.client_version == "3.51.3"
        assert account.fingerprint == "verify_test"


def test_web_normalized_account_uses_canonical_desktop_work_query():
    """Old v1.3.x accounts stored web markers; chat must still use the work shape."""
    from doubao_work2api.accounts import Account
    from doubao_work2api.config import Settings
    from doubao_work2api.transport import DirectTransport
    from urllib.parse import parse_qs, urlsplit

    transport = DirectTransport(Settings())
    query = parse_qs(urlsplit("?" + transport._query(Account(
        id="one", cookies={"sessionid": "x"}, device_id="2000000000000000002",
        web_id="2000000000000000002", app_id="497858", client_version="3.51.3",
        client_profile="web", fingerprint="verify_test",
        user_agent="Mozilla/5.0 Chrome/159.0.0.0 Safari/537.36",
    ))).query)
    assert query["aid"] == ["582478"] and query["real_aid"] == ["582478"]
    assert query["web_platform"] == ["desktop"]
    assert query["doubao_device_platform"] == ["desktop"]
    assert query["client_platform"] == ["pc_client"]
    assert query["channel"] == ["win"]
    assert query["pc_version"] == ["2.38.7"]  # 3.x web version is rejected
    assert query["device_id"][0] != "2000000000000000002"  # re-minted desktop id
    assert "SamanthaDoubaoWork/2.38.7" in transport._headers(
        Account(id="one", cookies={"sessionid": "x"}, device_id="d", web_id="w"), b"{}"
    )["user-agent"]


async def test_desktop_capture_import_preserves_captured_identity(tmp_path, monkeypatch):
    from doubao_work2api.app import _complete_import_document

    async def fake_context(cookies, user_agent):  # pragma: no cover - must not be called
        raise AssertionError("website launch context must not overwrite desktop identity")

    async def fake_user(cookies, user_agent):
        return {"user_id_str": "1234567890123456", "name": "测试账号"}

    monkeypatch.setattr("doubao_work2api.identity._fetch_passport_user", fake_user)
    monkeypatch.setattr("doubao_work2api.app._fetch_web_context", fake_context)
    document = await _complete_import_document({
        "account": {
            "id": "account-desktop", "device_id": "735997531006855",
            "web_id": "2000000000000000003", "client_profile": "desktop",
            "client_version": "2.41.16",
            "user_agent": "Mozilla/5.0 Chrome/147.0.7727.149 Safari/537.36 SamanthaDoubaoWork/2.41.16",
            "cookies": {"sessionid": "secret", "s_v_web_id": "verify_new"},
        }
    })
    target = document["account"]
    assert target["device_id"] == "735997531006855"
    assert target["web_id"] == "2000000000000000003"
    assert target["client_profile"] == "desktop"
    assert target["app_id"] == "582478"
    assert target["client_version"] == "2.41.16"
    assert "SamanthaDoubaoWork/2.41.16" in target["user_agent"]
    assert target["fingerprint"] == "verify_new"
    assert target["identity_id"] == "1234567890123456:0"
